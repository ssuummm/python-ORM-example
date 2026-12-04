"""국가핵심기술(HBM) 제품을 담은 테이블 탐지.

STEP 0에서 '국가핵심기술 탐지 O'를 고른 경우에만 app.run()이 호출한다.
참고: feature/national-core-tech 브랜치의 national_core_tech/check_secu_prod_tables.py

[동작 순서]
1. HBM 제품 ID 목록을 Data Lake에서 한 번만 조회해 Python에 보관한다 (HBM_PROD_QUERY)
2. 테이블마다 크롤링 결과의 컬럼명 중 'prod_id'가 들어간 컬럼을 찾는다
3. 그 컬럼 값에 HBM 제품 ID가 하나라도 있는지 조회한다 (LIMIT 1 → 1건 찾으면 바로 멈춤)
   - 제품 ID 목록은 1에서 받은 값을 IN ('a', 'b', ...)으로 넣는다.
     테이블마다 서브쿼리로 조인하면 StarRocks 메모리 초과가 나기 쉬워서다 (참고 스크립트와 같은 이유)
   - 조회가 실패하면(파티션 조건 필수 테이블 등) $partitions로 연도별 구간을 만들어 최근 구간부터 다시 조회한다
4. 테이블별 탐지 결과(DetectResult)를 돌려준다. found=True인 테이블만 민감 판정으로 넘어간다
"""
from __future__ import annotations

import json
import logging
import os
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field

import pandas as pd

from .models import TableMeta

log = logging.getLogger(__name__)

# ── 설정 (필요하면 여기 값만 바꾼다) ──────────────────
CATALOG = "lake_catalog"
DETECT_WORKERS = 2               # 동시에 조회할 테이블 수. StarRocks 부하가 크면 1로 낮춘다
PLANNER_TIMEOUT_MS = 30_000     # 실행 계획 제한 시간 (StarRocks 기본 3000ms). 파티션 메타정보가 많으면 계획 단계가 오래 걸린다
PROD_ID_TEXT = "prod_id"         # 컬럼명에 이 글자가 들어가면 제품 ID 컬럼으로 본다 (대소문자 무시)

# 국가핵심기술(HBM) 제품 ID 목록 (처음에 한 번만 조회)
HBM_PROD_QUERY = """
    SELECT DISTINCT prod_id
    FROM mdm.mdm_gif_prod_m
    WHERE 1=1
      AND UPPER(prod_mode_val) LIKE '%HBM%'
"""

# 탐지 상태 (엑셀 '국가핵심기술_탐지' 시트에 그대로 쓰인다)
FOUND = "포함"
NOT_FOUND = "미포함"
NO_COLUMN = "제품 ID 컬럼 없음"
LOCKED = "잠금 테이블 (조회 권한 없음)"
FAILED = "조회 실패"


@dataclass
class DetectResult:
    table_id: str
    prod_id_columns: list[str] = field(default_factory=list)
    status: str = NOT_FOUND
    found_prod_id: str = ""          # 처음 발견한 HBM 제품 ID 1개 (근거 확인용)
    note: str = ""                   # 적용한 파티션 구간, 에러 메시지 등

    @property
    def found(self) -> bool:
        return self.status == FOUND

    def to_row(self) -> dict:
        return {"table_id": self.table_id, "prod_id_columns": ", ".join(self.prod_id_columns),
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


def build_exists_query(table_id: str, columns: list[str], in_list: str, partition_condition: str = "") -> str:
    """제품 ID 컬럼 중 하나라도 HBM 제품 ID인 행을 1건만 찾는 SQL."""
    col_list = ", ".join(f"`{c}`" for c in columns)
    match = " OR ".join(f"`{c}` IN ({in_list})" for c in columns)
    where = f"({match})" + (f" AND {partition_condition}" if partition_condition else "")
    hint = f"/*+ SET_VAR(new_planner_optimize_timeout={PLANNER_TIMEOUT_MS}) */ "   # 이 쿼리만 제한 시간 연장
    return f"SELECT {hint}{col_list} FROM {table_id} WHERE {where} LIMIT 1"


def partition_conditions(table_id: str) -> list[str]:
    """{테이블}$partitions의 파티션 값을 연도(앞 4자리)별로 묶어 조건을 만든다. 최근 연도부터.

    예) `mt` BETWEEN '202601' AND '202611', `mt` BETWEEN '202501' AND '202512', ...
    """
    df = run_query(f"SELECT partition_value FROM {table_id}$partitions")
    values: dict[str, list[str]] = {}
    for raw in df["partition_value"]:
        if raw is None:
            continue
        info = json.loads(raw) if isinstance(raw, str) else raw     # '{"mt":"202108"}' → dict
        for col, v in info.items():
            if v is not None:
                values.setdefault(col, []).append(str(v))
    if not values:
        raise ValueError("$partitions에서 파티션 값을 찾지 못함")
    col = next(iter(values))                                         # 파티션 컬럼이 여러 개면 첫 번째 기준
    by_year: dict[str, list[str]] = {}
    for v in values[col]:
        by_year.setdefault(v[:4], []).append(v)
    return [f"`{col}` BETWEEN '{min(vs)}' AND '{max(vs)}'" for _, vs in sorted(by_year.items(), reverse=True)]


def first_hbm_id(df: pd.DataFrame, prod_ids: set[str]) -> str:
    """조회된 1행에서 HBM 제품 ID 값을 꺼낸다."""
    for v in df.iloc[0]:
        if v is not None and str(v).strip() in prod_ids:
            return str(v).strip()
    return str(df.iloc[0, 0])


def detect_table(table: TableMeta, prod_ids: set[str], in_list: str) -> DetectResult:
    r = DetectResult(table_id=table.table_id, prod_id_columns=find_prod_id_columns(table))
    if not r.prod_id_columns:
        r.status = NO_COLUMN
        return r
    if table.locked:                                 # 권한이 없어 조회해도 실패하므로 건너뜀
        r.status = LOCKED
        return r
    try:
        df = run_query(build_exists_query(table.table_id, r.prod_id_columns, in_list))
    except Exception as first_error:                 # 파티션 조건 필수 테이블 등 → 연도별 구간으로 다시 조회
        try:
            conditions = partition_conditions(table.table_id)
        except Exception:
            r.status, r.note = FAILED, f"{type(first_error).__name__}: {first_error}"[:300]
            return r
        r.note = f"파티션 {len(conditions)}개 구간(연도별)으로 조회"
        failed_ranges = []
        df = pd.DataFrame()
        for cond in conditions:
            try:
                df = run_query(build_exists_query(table.table_id, r.prod_id_columns, in_list, cond))
            except Exception as e:                   # 이 구간만 실패로 기록하고 다음 구간으로
                failed_ranges.append(f"{cond} ({type(e).__name__})")
                continue
            if len(df):
                r.note += f" · 발견 구간: {cond}"
                break
        if not len(df) and failed_ranges:            # 못 찾았는데 실패한 구간이 있으면 '조회 실패' (그 구간에 있었을 수 있음)
            r.status = FAILED
            r.note = (r.note + " · 실패 구간: " + ", ".join(failed_ranges))[:300]
            return r
    if len(df):
        r.status, r.found_prod_id = FOUND, first_hbm_id(df, prod_ids)
    return r


# ============================================================
# 전체 탐지
# ============================================================
def detect_core_tech_tables(tables: list[TableMeta], on_progress=None, stop_event=None) -> list[DetectResult]:
    """모든 테이블의 국가핵심기술(HBM) 포함 여부를 탐지한다. 결과는 입력 테이블 순서대로.

    on_progress: 테이블 1건이 끝날 때마다 on_progress(DetectResult)를 호출 (UI 진행 표시용)
    stop_event : threading.Event. 설정되면 아직 시작하지 않은 테이블은 취소한다
    """
    prod_ids = load_hbm_prod_ids()
    if not prod_ids:
        raise ValueError("HBM 제품 ID를 찾지 못했습니다. core_tech.py의 HBM_PROD_QUERY를 확인해 주세요.")
    in_list = sql_in_list(prod_ids)
    log.info("HBM 제품 ID %d개 · 탐지 대상 테이블 %d개 (동시 %d건)", len(prod_ids), len(tables), DETECT_WORKERS)

    results: dict[str, DetectResult] = {}
    with ThreadPoolExecutor(max_workers=DETECT_WORKERS) as ex:
        futs = {ex.submit(detect_table, t, prod_ids, in_list): t for t in tables}
        for i, f in enumerate(as_completed(futs), 1):
            r = f.result()
            results[r.table_id] = r
            log.info("[탐지 %d/%d] %-32s %s%s", i, len(tables), r.table_id, r.status,
                     f" ({r.found_prod_id})" if r.found_prod_id else "")
            if on_progress:
                on_progress(r)
            if stop_event is not None and stop_event.is_set():
                for pending in futs:
                    pending.cancel()
                log.warning("사용자가 실행을 중지함: 탐지 %d/%d 후 중단", i, len(tables))
                break
    return [results[t.table_id] for t in tables if t.table_id in results]
