"""국가핵심기술 탐지 쿼리가 왜 None(SDK 오류)을 돌려주는지 단계별로 확인한다.

[실행] sensitive_table_poc 폴더에서
    python detect_query_test.py 스키마.테이블명 PROD_ID컬럼명

[결과 읽는 법]
    1부터 None              → 테이블·컬럼 문제 (권한, 컬럼명 불일치)
    1·2는 되는데 3이 None   → 긴 IN 목록이 원인 → 제품 ID를 나눠 조회하도록 수정
    2는 되는데 4가 None     → SET_VAR 힌트가 원인 → 힌트 제거
    1~4는 되는데 5만 None   → 실제 쿼리 조합 문제 → 5번 SQL과 SDK 콘솔 메시지 확인
"""
import sys
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent / ".env")             # LAKEHOUSE_USER_ID / LAKEHOUSE_TOKEN
from lakes.client import LakeHouse                                   # noqa: E402
from src.core_tech import (CATALOG, HBM_PROD_QUERY, PLANNER_TIMEOUT_MS,  # noqa: E402
                           build_exists_query, sql_in_list)


def run(lh, label: str, sql: str) -> None:
    print(f"\n[{label}] SQL {len(sql):,}자: {sql[:150]}{' …' if len(sql) > 150 else ''}")
    try:
        df = lh.execute_pd(query=sql, catalog=CATALOG)
    except Exception as e:                                           # noqa: BLE001
        print(f" → 예외: {type(e).__name__}: {e}")
        return
    print(" → 결과:", "None (오류)" if df is None else f"DataFrame {len(df)}행")


def main() -> None:
    if len(sys.argv) < 3:
        raise SystemExit("사용법: python detect_query_test.py 스키마.테이블명 PROD_ID컬럼명")
    table, column = sys.argv[1], sys.argv[2]
    lh = LakeHouse()

    ids_df = lh.execute_pd(query=HBM_PROD_QUERY, catalog=CATALOG)
    ids = sorted({str(v).strip() for v in ids_df.iloc[:, 0].dropna()}) if ids_df is not None else []
    print("HBM 제품 ID:", len(ids), "개")
    if not ids:
        raise SystemExit("HBM 제품 ID 조회 결과가 없습니다 (HBM_PROD_QUERY 확인)")

    col = f"`{column}`"
    one, every = sql_in_list(set(ids[:1])), sql_in_list(set(ids))
    hint = f"/*+ SET_VAR(new_planner_optimize_timeout={PLANNER_TIMEOUT_MS}) */ "
    run(lh, "1 기본 조회", f"SELECT {col} FROM {table} LIMIT 1")
    run(lh, "2 IN 1개", f"SELECT {col} FROM {table} WHERE {col} IN ({one}) LIMIT 1")
    run(lh, "3 IN 전체", f"SELECT {col} FROM {table} WHERE {col} IN ({every}) LIMIT 1")
    run(lh, "4 힌트 + IN 1개", f"SELECT {hint}{col} FROM {table} WHERE {col} IN ({one}) LIMIT 1")
    run(lh, "5 실제 탐지 쿼리", build_exists_query(table, [column], every))


if __name__ == "__main__":
    main()
