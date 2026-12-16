"""국가핵심기술(HBM) 제품을 담은 테이블 탐지.

STEP 0에서 '국가핵심기술 탐지 O'를 고른 경우에만 app.run()이 호출한다.
참고: feature/national-core-tech 브랜치의 national_core_tech/check_secu_prod_tables.py

[동작 순서]
1. HBM 제품 ID 목록을 Data Lake에서 한 번만 조회해 Python에 보관한다 (HBM_PROD_QUERY)
2. 테이블마다 크롤링 결과의 컬럼명 중 'prod_id'가 들어간 컬럼을 찾는다
3. 그 컬럼 값에 HBM 제품 ID가 하나라도 있는지 조회한다 (LIMIT 1 → 1건 찾으면 바로 멈춤)
   - 제품 ID 목록은 1에서 받은 값을 IN ('a', 'b', ...)으로 넣는다.
     테이블마다 서브쿼리로 조인하면 StarRocks 메모리 초과가 나기 쉬워서다 (참고 스크립트와 같은 이유)
4. 테이블별 탐지 결과(DetectResult)를 돌려준다. found=True인 테이블만 민감 판정으로 넘어간다
"""
from __future__ import annotations

import logging
import os
import threading
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field

import pandas as pd

from .models import TableMeta

log = logging.getLogger(__name__)

# ── 설정 (필요하면 여기 값만 바꾼다) ──────────────────
CATALOG = "lake_catalog"
DETECT_WORKERS = 2               # 동시에 조회할 테이블 수. StarRocks 부하가 크면 1로 낮춘다
PROD_ID_TEXT = "prod_id"
# StarRocks는 식 하나에 들어가는 항목 수를 10,000개로 제한한다(max_scalar_operator_flat_children).
# 제품 ID 7천여 개를 컬럼 여러 개에 OR로 붙이면 이 한도를 넘어 "Expression too complex" 오류가 나므로,
# 쿼리 1개에는 컬럼 1개 + 제품 ID 최대 IN_CHUNK개만 넣는다.
IN_CHUNK = 9000         # 컬럼명에 이 글자가 들어가면 제품 ID 컬럼으로 본다 (대소문자 무시)

# 국가핵심기술(HBM) 제품 ID 목록 (처음에 한 번만 조회)
HBM_PROD_QUERY = """
    SELECT DISTINCT prod_id
    FROM mdm.mdm_gif_prod_m
    WHERE 1=1
      AND UPPER(prod_mode_val) LIKE '%HBM%'
"""

# 탐지 상태 (엑셀 '국가핵심기술_탐지' 시트에 그대로 쓰인다)
FOUND = "국가핵심기술(HBM) 포함"
NOT_FOUND = "국가핵심기술(HBM) 미포함"
NO_COLUMN = "제품 ID 컬럼 없음"
LOCKED = "잠금 테이블 (조회 권한 없음)"
FAILED = "조회 실패"


@dataclass
class DetectResult:
    table_id: str
    schema_name: str = ""            # 크롤링 결과의 스키마 (엑셀 schema 열)
    table_name: str = ""             # 크롤링 결과의 테이블명(물리) (엑셀 table_name 열)
    table_kor_name: str = ""         # 크롤링 결과의 테이블한글명 (엑셀 table_korean_name 열)
    prod_id_columns: list[str] = field(default_factory=list)
    status: str = NOT_FOUND
    found_prod_id: str = ""          # 처음 발견한 HBM 제품 ID 1개 (근거 확인용)
    note: str = ""                   # 에러 메시지 등

    @property
    def found(self) -> bool:
        return self.status == FOUND

    def to_row(self) -> dict:
        return {"table_id": self.table_id, "schema": self.schema_name, "table_name": self.table_name,
                "table_korean_name": self.table_kor_name,
                "prod_id_columns": ", ".join(self.prod_id_columns),
                "status": self.status, "found_prod_id": self.found_prod_id, "note": self.note}


# ============================================================
# Data Lake 조회 (사내 SDK, 스레드마다 연결 1개)
# ============================================================
_thread_storage = threading.local()


def run_query(query: str) -> pd.DataFrame:
    if not hasattr(_thread_storage, "lakehouse"):
        from lakes.client import LakeHouse          # 사내 Data Lake SDK (O 분기에서만 필요)
        missing = [k for k in ("LAKEHOUSE_USER_ID", "LAKEHOUSE_TOKEN") if not os.getenv(k)]
        if missing:                                 # 접속 직전에 확인해 원인을 바로 알 수 있게 한다
            log.warning("LakeHouse 접속 정보가 비어 있음: %s (sensitive_table_poc/.env 확인)", ", ".join(missing))
        _thread_storage.lakehouse = LakeHouse()
    df = _thread_storage.lakehouse.execute_pd(query=query, catalog=CATALOG)
    if df is None:      # SDK는 0행이면 빈 DataFrame, SQL 오류면 예외 대신 None을 돌려준다
        raise RuntimeError("Data Lake 조회 실패 (SDK가 None 반환, 콘솔의 SDK 메시지 확인)")
    return df


def load_hbm_prod_ids() -> set[str]:
    """HBM 제품 ID 목록을 조회해서 set으로 돌려준다."""
    df = run_query(HBM_PROD_QUERY)
    return {str(v).strip() for v in df.iloc[:, 0].dropna() if str(v).strip()}


# ============================================================
# 테이블 1개 탐지
# ============================================================
def find_prod_id_columns(table: TableMeta) -> list[str]:
    """크롤링 결과의 컬럼명 중 'prod_id'가 들어간 컬럼 (중복 없이, 나온 순서대로)."""
    names = [c.column_name for c in table.columns if PROD_ID_TEXT in c.column_name.lower()]
    return list(dict.fromkeys(names))


def sql_in_list(values: set[str]) -> str:
    """{'A', "B'C"} → 'A', 'B''C'  (작은따옴표는 두 번 써서 이스케이프)"""
    return ", ".join("'" + v.replace("'", "''") + "'" for v in sorted(values))


def sql_in_lists(values: set[str], size: int = IN_CHUNK) -> list[str]:
    """제품 ID를 size개씩 나눈 IN 목록들 (식 복잡도 한도를 넘지 않도록)."""
    ordered = sorted(values)
    return [sql_in_list(set(ordered[i:i + size])) for i in range(0, len(ordered), size)]


def build_exists_query(table_id: str, columns: list[str], in_list: str) -> str:
    """제품 ID 컬럼 중 하나라도 HBM 제품 ID인 행을 1건만 찾는 SQL."""
    col_list = ", ".join(f"`{c}`" for c in columns)
    match = " OR ".join(f"`{c}` IN ({in_list})" for c in columns)
    return f"SELECT {col_list} FROM {table_id} WHERE ({match}) LIMIT 1"


def first_hbm_id(df: pd.DataFrame, prod_ids: set[str]) -> str:
    """조회된 1행에서 HBM 제품 ID 값을 꺼낸다."""
    for v in df.iloc[0]:
        if v is not None and str(v).strip() in prod_ids:
            return str(v).strip()
    return str(df.iloc[0, 0])


def detect_table(table: TableMeta, prod_ids: set[str], in_lists: list[str]) -> DetectResult:
    r = DetectResult(table_id=table.table_id, schema_name=table.schema_name, table_name=table.table_name,
                     table_kor_name=table.table_kor_name,
                     prod_id_columns=find_prod_id_columns(table))
    if not r.prod_id_columns:
        r.status = NO_COLUMN
        return r
    if table.locked:                                 # 권한이 없어 조회해도 실패하므로 건너뜀
        r.status = LOCKED
        return r
    # 컬럼 1개 × 제품 ID 묶음 1개씩 조회하고, 하나라도 찾으면 바로 멈춘다
    for column in r.prod_id_columns:
        for in_list in in_lists:
            try:
                df = run_query(build_exists_query(table.table_id, [column], in_list))
            except Exception as e:                   # 조회 실패 → 에러_로그 시트에 남는다
                r.status, r.note = FAILED, f"{column}: {type(e).__name__}: {e}"[:300]
                return r
            if len(df):
                r.status, r.found_prod_id = FOUND, first_hbm_id(df, prod_ids)
                return r
    return r


# ============================================================
# 전체 탐지
# ============================================================
def detect_core_tech_tables(tables: list[TableMeta], on_progress=None, stop_event=None) -> list[DetectResult]:
    """모든 테이블의 국가핵심기술(HBM) 포함 여부를 탐지한다. 결과는 입력 테이블 순서대로.

    on_progress: 테이블 1건이 끝날 때마다 on_progress(DetectResult)를 호출 (UI 진행 표시용)
    stop_event : threading.Event. 설정되면 시작 안 한 테이블은 취소하고, 진행 중인 조회는 기다리지 않고 바로 돌아간다
    """
    prod_ids = load_hbm_prod_ids()
    if not prod_ids:
        raise ValueError("HBM 제품 ID를 찾지 못했습니다. core_tech.py의 HBM_PROD_QUERY를 확인해 주세요.")
    in_lists = sql_in_lists(prod_ids)
    log.info("HBM 제품 ID %d개(%d묶음) · 탐지 대상 테이블 %d개 (동시 %d건)",
             len(prod_ids), len(in_lists), len(tables), DETECT_WORKERS)

    results: dict[str, DetectResult] = {}
    ex = ThreadPoolExecutor(max_workers=DETECT_WORKERS)
    try:
        pending = {ex.submit(detect_table, t, prod_ids, in_lists) for t in tables}
        while pending and not (stop_event is not None and stop_event.is_set()):
            finished, pending = wait(pending, timeout=1, return_when=FIRST_COMPLETED)   # 1초마다 중지 여부 확인
            for f in finished:
                r = f.result()
                results[r.table_id] = r
                log.info("[탐지 %d/%d] %-32s %s%s", len(results), len(tables), r.table_id, r.status,
                         f" ({r.found_prod_id})" if r.found_prod_id else "")
                if on_progress:
                    on_progress(r)
        if pending:
            log.warning("사용자가 실행을 중지함: 탐지 %d/%d 후 중단", len(results), len(tables))
    finally:
        ex.shutdown(wait=False, cancel_futures=True)   # 진행 중인 조회는 기다리지 않는다
    return [results[t.table_id] for t in tables if t.table_id in results]
