"""Data Lake SDK(execute_pd)가 0행 결과와 SQL 오류를 각각 무엇으로 돌려주는지 확인한다.

core_tech.py·crawling.py는 "조회가 실패하면 예외가 난다"고 가정한다.
SDK가 오류를 예외 대신 None으로 돌려주면 파티션 재조회·실패 기록이 동작하지 않으므로,
아래 두 쿼리의 결과 형태를 보고 어떻게 고칠지 정한다.

[실행] sensitive_table_poc 폴더에서
    python error_test.py mes.파티션테이블명

[결과 읽는 법]
    0행: DataFrame · 오류: NoneType   → None = 오류. None을 예외로 바꾸면 된다
    0행: NoneType  · 오류: NoneType   → None만으로는 오류와 0행을 구분할 수 없다. SDK 옵션 확인 필요
    오류 쪽이 "예외 발생"             → SDK가 예외를 던진다. 지금 코드 그대로 동작한다
"""
import inspect
import sys
import traceback
from pathlib import Path

from dotenv import load_dotenv

CATALOG = "lake_catalog"
ZERO_ROW_QUERY = "SELECT prod_id FROM mdm.mdm_gif_prod_m WHERE 1=0"   # 정상 쿼리, 결과 0행


def describe(result) -> str:
    """결과 형태를 한 줄로: 'DataFrame (0행)', 'NoneType' 등."""
    name = type(result).__name__
    return f"{name} ({len(result)}행)" if hasattr(result, "__len__") else name


def run(lakehouse, label: str, query: str) -> str:
    print(f"\n[{label}] {query}")
    try:
        result = lakehouse.execute_pd(query=query, catalog=CATALOG)
    except Exception:                                    # noqa: BLE001
        traceback.print_exc()
        return "예외 발생"
    print(" → 결과:", describe(result))
    return type(result).__name__


def main() -> None:
    if len(sys.argv) < 2:
        raise SystemExit("사용법: python error_test.py 스키마.파티션테이블명")
    partition_table = sys.argv[1]

    load_dotenv(Path(__file__).resolve().parent / ".env")      # LAKEHOUSE_USER_ID / LAKEHOUSE_TOKEN
    from lakes.client import LakeHouse
    lakehouse = LakeHouse()
    print("execute_pd 인자:", inspect.signature(lakehouse.execute_pd))   # 오류를 예외로 던지는 옵션이 있는지 확인

    zero = run(lakehouse, "0행 쿼리", ZERO_ROW_QUERY)
    error = run(lakehouse, "오류 쿼리 (파티션 조건 없음)", f"SELECT * FROM {partition_table} LIMIT 1")
    print(f"\n요약 → 0행: {zero} · 오류: {error}")


if __name__ == "__main__":
    main()
