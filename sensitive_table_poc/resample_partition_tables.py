"""파티션 테이블만 sample_values를 다시 수집한다.

파티션 테이블은 WHERE 절에 파티션 컬럼 조건이 없으면 StarRocks가 조회를 막는다.
그래서 테이블마다 파티션 범위(처음 값 ~ 마지막 값)를 먼저 찾아 WHERE 조건으로 붙이고,
나머지는 crawling.py의 Step 2와 똑같이 수집한다. (같은 SQL · 같은 키워드 우선 선택 · 같은 기본값)

[테이블 1개 처리 순서]
1. SELECT * FROM lake_catalog.{스키마}.{테이블}$PARTITIONS ORDER BY partition_value
   → partition_value(예: {"mt":"202108"})의 처음 값과 마지막 값을 찾는다
2. WHERE 조건 생성: `mt` BETWEEN '202108' AND '202611'   (파티션 컬럼이 여러 개면 컬럼마다 AND)
3. DESCRIBE로 컬럼 목록 조회 (메타정보라 파티션 조건 불필요)
4. crawling.py와 같은 SQL에 2의 조건을 붙여 컬럼별 고유값·빈도 조회 → 키워드 우선 + 빈도순으로 sample_values 선택

[실행] sensitive_table_poc 폴더에서
    python resample_partition_tables.py                       # partition_tables.txt, 스키마 mes
    python resample_partition_tables.py --tables 목록.txt --schema mes --keywords data/keywords.txt

[입력] partition_tables.txt: 한 줄에 테이블 1개. "테이블명" 또는 "스키마.테이블명". 빈 줄과 #으로 시작하는 줄은 무시
[출력] out/partition_samples_YYYYMMDD_HHMMSS.xlsx  (테이블·컬럼별 1행, crawling.py의 sample_* 열과 같은 형식)
"""
from __future__ import annotations

import argparse
import json
import time
from datetime import datetime
from pathlib import Path

import pandas as pd

from crawling import (DEFAULT_SAMPLE_SIZE, DEFAULT_SCAN_LIMIT, DEFAULT_TOP_N, SampleValueCollector,
                      _clean_cell, _log, _quote_identifier, find_keywords_file, format_elapsed, load_keywords)

HERE = Path(__file__).resolve().parent
OUTPUT_COLUMNS = ["schema_name", "table_name", "column_name", "partition_condition",
                  "sample_values", "sample_source", "sample_matched", "sample_distinct", "sample_error"]


def read_table_list(path: Path, default_schema: str) -> list[tuple[str, str]]:
    """partition_tables.txt → [(스키마, 테이블명), ...] (순서 유지, 중복 제거)"""
    tables = []
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        name = line.strip()
        if not name or name.startswith("#"):
            continue
        schema, _, table = name.rpartition(".")
        tables.append((schema or default_schema, table))
    return list(dict.fromkeys(tables))


def partition_condition(collector: SampleValueCollector, full_name: str) -> str:
    """$PARTITIONS에서 파티션의 처음 값과 마지막 값을 찾아 WHERE 조건을 만든다."""
    df = collector.lakehouse.execute_pd(
        query=f"SELECT * FROM {full_name}$PARTITIONS ORDER BY partition_value", catalog=collector.catalog)
    if df is None or len(df) == 0 or "partition_value" not in df.columns:
        raise ValueError("$PARTITIONS에서 partition_value를 찾지 못함")

    values: dict[str, list[str]] = {}            # 파티션 컬럼 → 파티션 값 목록
    for raw in df["partition_value"].dropna():
        info = json.loads(raw) if isinstance(raw, str) else raw    # '{"mt":"202108"}' → {"mt": "202108"}
        for column, value in info.items():
            if value is not None:
                values.setdefault(column, []).append(str(value))
    if not values:
        raise ValueError("partition_value가 모두 비어 있음")

    conditions = []
    for column, vals in values.items():          # 처음 값 = 가장 작은 값, 마지막 값 = 가장 큰 값
        order = (lambda v: int(v)) if all(v.isdigit() for v in vals) else str   # 숫자면 숫자 크기 순서로
        first, last = min(vals, key=order), max(vals, key=order)
        first, last = first.replace("'", "''"), last.replace("'", "''")
        conditions.append(f"{_quote_identifier(column)} BETWEEN '{first}' AND '{last}'")
    return " AND ".join(conditions)


def table_columns(collector: SampleValueCollector, full_name: str) -> list[str]:
    """DESCRIBE 결과의 첫 번째 열(Field) = 컬럼명."""
    df = collector.lakehouse.execute_pd(query=f"DESCRIBE {full_name}", catalog=collector.catalog)
    if df is None or len(df) == 0:
        raise ValueError("DESCRIBE 결과가 비어 있음")
    return list(dict.fromkeys(df.iloc[:, 0].dropna().astype(str).str.strip()))


def resample_table(collector: SampleValueCollector, schema: str, table: str) -> list[dict]:
    """테이블 1개의 컬럼별 결과 행. 실패하면 sample_error에 사유를 남긴 1행."""
    full_name = f"{collector.catalog}.{schema}.{table}"
    base = {"schema_name": schema, "table_name": table}
    try:
        condition = partition_condition(collector, full_name)
        columns = table_columns(collector, full_name)
    except Exception as e:                                              # noqa: BLE001
        return [{**base, "column_name": "", "partition_condition": "",
                 "sample_error": f"{type(e).__name__}: {str(e)[:200]}"}]

    samples = collector.collect(f"{schema}.{table}", columns, where=condition)
    return [{**base, "column_name": col, "partition_condition": condition,
             "sample_values": " | ".join(s.values), "sample_source": s.source,
             "sample_matched": s.matched, "sample_distinct": s.distinct, "sample_error": s.error}
            for col, s in samples.items()]


def default_keywords_file() -> Path:
    """data/keywords.txt가 있으면 그것을, 없으면 crawling.py와 같은 방식으로 찾는다."""
    path = HERE / "data" / "keywords.txt"
    return path if path.is_file() else find_keywords_file()


def main() -> None:
    parser = argparse.ArgumentParser(description="파티션 테이블 sample_values 재수집")
    parser.add_argument("--tables", default=str(HERE / "partition_tables.txt"), help="테이블 목록 파일")
    parser.add_argument("--schema", default="mes", help="목록에 스키마가 없을 때 쓸 스키마 (기본 mes)")
    parser.add_argument("--keywords", default=None, help="keywords 파일 (기본 data/keywords.txt)")
    parser.add_argument("--catalog", default="lake_catalog")
    parser.add_argument("--env-file", default=None, help="LAKEHOUSE_* 키가 있는 .env (기본 자동 탐색)")
    parser.add_argument("--out", default=None, help="출력 엑셀 경로 (기본 out/partition_samples_<시각>.xlsx)")
    args = parser.parse_args()

    tables = read_table_list(Path(args.tables), args.schema)
    keywords = Path(args.keywords) if args.keywords else default_keywords_file()
    collector = SampleValueCollector(catalog=args.catalog, terms=load_keywords(str(keywords)),
                                     target=DEFAULT_SAMPLE_SIZE, top_n=DEFAULT_TOP_N,
                                     scan_limit=DEFAULT_SCAN_LIMIT, env_file=args.env_file)
    collector.lakehouse                          # 접속 정보 확인을 먼저 한다
    _log(f"파티션 테이블 {len(tables)}개 재수집 시작 (keywords={keywords})")

    rows, failed = [], 0
    for i, (schema, table) in enumerate(tables, 1):
        table_rows = resample_table(collector, schema, table)
        rows.extend(table_rows)
        error = table_rows[0]["sample_error"] if not table_rows[0]["column_name"] else ""
        filled = sum(1 for r in table_rows if r.get("sample_values"))
        if error:
            failed += 1
            _log(f"  [{i}/{len(tables)}] ✗ {schema}.{table}: {error}")
        else:
            _log(f"  [{i}/{len(tables)}] {schema}.{table}: 컬럼 {len(table_rows)}개 중 {filled}개 값 수집 "
                 f"({table_rows[0]['partition_condition']})")

    out = Path(args.out) if args.out else HERE / "out" / f"partition_samples_{datetime.now():%Y%m%d_%H%M%S}.xlsx"
    out.parent.mkdir(parents=True, exist_ok=True)
    df = pd.DataFrame(rows, columns=OUTPUT_COLUMNS).fillna("")
    df = df.apply(lambda col: col.map(_clean_cell))          # 엑셀에 못 쓰는 제어문자 제거 (crawling.py와 동일)
    df.to_excel(out, index=False, sheet_name="sample_values")
    _log(f"완료: 테이블 {len(tables)}개 (실패 {failed}) → {out}")


if __name__ == "__main__":
    start = time.perf_counter()
    main()
    print(f"총 소요 시간: {format_elapsed(time.perf_counter() - start)}")
