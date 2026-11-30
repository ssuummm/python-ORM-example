"""
국가핵심기술(DRAM / HBM) 제품 적재 현황 조사 스크립트 - 파티션 조건 필요 테이블 전용

"파티션 조건이 WHERE 절에 꼭 있어야 해서" 에러가 난 테이블(error_table.txt)만 조회한다.

[메모리를 적게 쓰도록 바꾼 방식]
- 예전: 테이블마다 `prod_id IN (EHUB 서브쿼리)` 로 조인해서 COUNT
        -> StarRocks가 큰 테이블 쪽으로 해시 테이블을 만들면 메모리 초과
- 지금: 1) 보안 제품 ID 목록(DRAM / HBM)은 처음에 딱 한 번만 조회해서 Python에 보관
        2) 각 테이블은 조인 없이 "제품 ID별 행 수"만 GROUP BY 로 받아옴
        3) 보안 제품인지 판별, 합산, 제품 수(distinct) 계산은 전부 Python에서 처리
  GROUP BY 메모리는 "행 수"가 아니라 "제품 ID 종류 수"에 비례해서 훨씬 가볍고,
  한 구간을 한 번만 읽기 때문에 속도도 빨라진다.

[동작 순서]
1. error_table.txt 에서 조회할 테이블 목록을 읽는다.
2. EHUB 에서 DRAM / HBM 보안 제품 ID 목록을 한 번만 조회한다.
3. 테이블마다
   - DESCRIBE 로 컬럼 목록을 조회해서 'prod_id'가 들어간 컬럼을 찾는다.
   - {테이블}$partitions 에서 파티션 값을 읽어 1년(또는 1개월) 단위 구간으로 나눈다.
   - 구간마다 "제품 ID별 행 수"를 받아서 Python에서 합산한다.
4. 결과를 엑셀 파일로 저장한다.

[실행 방법]
    python check_secu_prod_tables.py

[필요 패키지]
    pip install pandas openpyxl python-dotenv
"""

import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import dotenv
import pandas as pd
from lakes.client import LakeHouse

dotenv.load_dotenv()


# ============================================================
# 설정값 (필요하면 여기만 바꾸면 됩니다)
# ============================================================
# 조회할 테이블 목록 (한 줄에 테이블명 1개)
PARTITION_TABLE_FILE = "error_table.txt"

OUTPUT_FILE = "국가핵심기술_적재현황_파티션테이블.xlsx"
CATALOG = "lake_catalog"

# 동시에 조회할 테이블 개수. StarRocks 부하가 크면 1~2로 낮추세요
MAX_WORKERS = 1

# 파티션을 나누는 단위: "year"(1년 단위) 또는 "month"(1개월 단위)
# 1년 단위로도 메모리 에러가 나면 "month"로 바꾸세요
SPLIT_UNIT = "year"

# 국가핵심기술(DRAM) 제품 ID 목록 (처음에 한 번만 조회)
DRAM_PROD_LIST_QUERY = """
    SELECT DISTINCT prod_id
    FROM EHUB.ehub_hub_gif_prod_m
    WHERE prod_family_val = 'DRAM'
      AND secu_prod_yn = 'Y'
"""

# 국가핵심기술(HBM) 제품 ID 목록 (처음에 한 번만 조회)
HBM_PROD_LIST_QUERY = """
    SELECT DISTINCT prod_id
    FROM EHUB.ehub_hub_gif_prod_m
    WHERE prod_family_val = 'DRAM'
      AND secu_prod_yn = 'Y'
      AND UPPER(prod_mode_val) LIKE '%HBM%'
"""


# ============================================================
# LakeHouse 연결 (스레드마다 1개씩 만들어서 사용)
# ============================================================
# 여러 스레드가 연결 1개를 같이 쓰면 충돌할 수 있어서, 스레드별로 따로 만들어 둡니다.
thread_storage = threading.local()


def get_lakehouse():
    if not hasattr(thread_storage, "lakehouse"):
        thread_storage.lakehouse = LakeHouse()
    return thread_storage.lakehouse


def run_query(query):
    return get_lakehouse().execute_pd(query=query, catalog=CATALOG)


# ============================================================
# 테이블명 다루기
# ============================================================
def get_query_table_name(table_name):
    """쿼리에 쓸 테이블명. mes 테이블은 앞에 'mes.' 스키마를 붙인다."""
    if "." in table_name:
        # 이미 '스키마.테이블' 형태면 그대로 사용
        return table_name
    if table_name.lower().startswith("mes_"):
        return f"mes.{table_name}"
    return table_name


# ============================================================
# Step 1. 조회할 테이블 목록 읽기
# ============================================================
def load_partition_table_names(partition_table_file):
    """
    error_table.txt 를 읽어서 테이블명 리스트로 만든다. (파일에 적힌 순서 유지)
    - 한 줄에 테이블명 1개 (탭으로 다른 값이 붙어 있으면 첫 번째 값만 사용)
    - 빈 줄, 'table_name' 헤더 줄, 중복은 무시
    """
    table_names = []
    with open(partition_table_file, encoding="utf-8") as file:
        for line in file:
            table_name = line.strip().split("\t")[0].strip()
            if table_name == "" or table_name.lower() == "table_name":
                continue
            if table_name not in table_names:
                table_names.append(table_name)
    return table_names


# ============================================================
# Step 2. 보안 제품 ID 목록 가져오기 (한 번만 실행)
# ============================================================
def load_secu_prod_ids(query):
    """보안 제품 ID 목록을 조회해서 set(집합)으로 돌려준다. (빠르게 포함 여부 확인용)"""
    prod_df = run_query(query)
    prod_ids = set()
    for prod_id in prod_df.iloc[:, 0].dropna():
        prod_ids.add(str(prod_id).strip())
    return prod_ids


# ============================================================
# Step 3-1. 제품 ID 컬럼 찾기 (DESCRIBE 로 컬럼 목록 조회)
# ============================================================
def find_prod_id_columns(query_table_name):
    """
    DESCRIBE 결과에서 컬럼명에 'prod_id'가 들어간 컬럼을 모두 찾는다.
    (DESCRIBE 는 데이터를 읽지 않는 메타정보 조회라 파티션 조건이 필요 없음)
    """
    describe_df = run_query(f"DESCRIBE {query_table_name}")

    # DESCRIBE 결과의 첫 번째 컬럼(Field)이 컬럼명
    column_names = describe_df.iloc[:, 0].dropna().astype(str)

    prod_id_columns = []
    for column_name in column_names:
        # '%prod_id%' 조건: 대소문자 구분 없이 'prod_id'가 포함된 컬럼
        if "prod_id" in column_name.lower() and column_name not in prod_id_columns:
            prod_id_columns.append(column_name)

    return prod_id_columns


# ============================================================
# Step 3-2. 파티션 구간 나누기 ($partitions 메타데이터 테이블 활용)
# ============================================================
def get_split_partition_conditions(query_table_name):
    """
    {테이블}$partitions 의 partition_value(예: {"mt":"202108"})를 모두 읽어서
    파티션 값을 연도(앞 4자리) 또는 연월(앞 6자리)별로 묶고, 묶음마다 조건을 1개씩 만든다.
    묶음 안에서는 실제 있는 파티션의 최솟값~최댓값을 쓰므로 구간끼리 겹치지 않는다.

    예) SPLIT_UNIT = "year", 파티션이 202108 ~ 202611 이면
        `mt` BETWEEN '202108' AND '202112'
        `mt` BETWEEN '202201' AND '202212'
        ...
    """
    partition_df = run_query(f"SELECT partition_value FROM {query_table_name}$partitions")

    values_by_column = {}
    for raw_value in partition_df["partition_value"]:
        if raw_value is None:
            continue
        # 문자열로 오면 dict로 변환 ('{"mt":"202108"}' -> {'mt': '202108'})
        if isinstance(raw_value, str):
            partition_info = json.loads(raw_value)
        else:
            partition_info = raw_value

        for column_name, value in partition_info.items():
            if value is not None:
                values_by_column.setdefault(column_name, []).append(str(value))

    if len(values_by_column) == 0:
        raise ValueError("$partitions 에서 파티션 값을 찾지 못함")

    # 파티션 컬럼이 여러 개면 첫 번째 컬럼 기준으로 나눈다
    partition_column = list(values_by_column.keys())[0]

    # 묶는 기준 길이: 연도면 앞 4자리, 연월이면 앞 6자리
    group_key_length = 6 if SPLIT_UNIT == "month" else 4

    values_by_group = {}
    for value in values_by_column[partition_column]:
        group_key = value[:group_key_length]
        values_by_group.setdefault(group_key, []).append(value)

    split_conditions = []
    for group_key in sorted(values_by_group.keys()):
        min_value = min(values_by_group[group_key])
        max_value = max(values_by_group[group_key])
        split_conditions.append(
            f"`{partition_column}` BETWEEN '{min_value}' AND '{max_value}'"
        )

    return split_conditions


# ============================================================
# Step 3-3. 구간별 "제품 ID별 행 수" 받아서 Python에서 집계
# ============================================================
def build_group_count_query(table_name, prod_id_columns, partition_condition):
    """
    조인 없이 제품 ID(조합)별 행 수만 센다.
    예) SELECT `prod_id`, COUNT(*) AS row_count
        FROM mes.테이블
        WHERE `mt` BETWEEN '202201' AND '202212'
        GROUP BY `prod_id`
    제품 ID 컬럼이 여러 개면 GROUP BY 에 모두 넣어서
    "어느 컬럼이든 하나라도 보안 제품인 행"을 Python에서 정확히 셀 수 있게 한다.
    """
    column_list = ", ".join(f"`{column_name}`" for column_name in prod_id_columns)

    query = f"""
    SELECT {column_list}, COUNT(*) AS row_count
    FROM {table_name}
    WHERE {partition_condition}
    GROUP BY {column_list}
    """
    return query


def build_total_row_query(table_name, partition_condition):
    return f"SELECT COUNT(*) FROM {table_name} WHERE {partition_condition}"


def is_secu_row(prod_id_values, secu_prod_ids):
    """한 행의 제품 ID 값들 중 하나라도 보안 제품이면 True"""
    for prod_id in prod_id_values:
        if prod_id in secu_prod_ids:
            return True
    return False


def summarize_group_counts(group_df, prod_id_columns, secu_prod_ids):
    """
    "제품 ID별 행 수" 결과에서
    - 보안 제품에 해당하는 행 수 합계
    - 발견된 보안 제품 ID 목록(set)
    을 구한다.
    """
    secu_row_count = 0
    found_secu_prod_ids = set()

    for _, row in group_df.iterrows():
        # 제품 ID 값들을 문자열로 맞춘다 (NULL 은 빈 문자열)
        prod_id_values = []
        for column_name in prod_id_columns:
            value = row[column_name]
            prod_id_values.append("" if pd.isna(value) else str(value).strip())

        if is_secu_row(prod_id_values, secu_prod_ids):
            secu_row_count += int(row["row_count"])
            for prod_id in prod_id_values:
                if prod_id in secu_prod_ids:
                    found_secu_prod_ids.add(prod_id)

    return secu_row_count, found_secu_prod_ids


# ============================================================
# 테이블 1개 조사하기 (이 함수가 병렬로 여러 번 동시에 실행될 수 있음)
# ============================================================
def calculate_ratio(part_count, total_count):
    if total_count == 0:
        return 0.0
    return round(part_count / total_count * 100, 4)


def investigate_table(table_name, dram_prod_ids, hbm_prod_ids):
    # 쿼리에서 쓸 테이블명 (mes 테이블은 'mes.' 스키마를 붙임)
    query_table_name = get_query_table_name(table_name)

    # 기본값 (조회 실패하거나 제품 ID 컬럼이 없을 때 이 값으로 남음)
    table_result = {
        "테이블명": table_name,
        "제품 ID 컬럼명": None,
        "적용 파티션 조건": None,
        "국가핵심기술(DRAM) 보유 여부": "N",
        "국가핵심기술(DRAM) Row Count": 0,
        "국가핵심기술(DRAM) 제품 수": 0,
        "국가핵심기술(HBM) 보유 여부": "N",
        "국가핵심기술(HBM) Row Count": 0,
        "국가핵심기술(HBM) 제품 수": 0,
        "총 Row 수": None,
        "DRAM Row 비율": 0.0,
        "HBM Row 비율": 0.0,
    }
    error_message = None

    try:
        # 제품 ID 컬럼 찾기
        prod_id_columns = find_prod_id_columns(query_table_name)
        table_result["제품 ID 컬럼명"] = ", ".join(prod_id_columns)

        # 파티션 구간 나누기
        split_conditions = get_split_partition_conditions(query_table_name)
        unit_name = "1개월" if SPLIT_UNIT == "month" else "1년"
        table_result["적용 파티션 조건"] = (
            f"{unit_name} 단위 {len(split_conditions)}개 구간: "
            + " / ".join(split_conditions)
        )

        # 제품 ID 컬럼이 없으면 총 Row 수만 구한다
        if len(prod_id_columns) == 0:
            total_row_count = 0
            for partition_condition in split_conditions:
                count_df = run_query(build_total_row_query(query_table_name, partition_condition))
                total_row_count += int(count_df.iloc[0, 0] or 0)
            table_result["총 Row 수"] = total_row_count
            error_message = "제품 ID 컬럼 없음 (DRAM/HBM 조회 생략)"
            return table_result, error_message

        total_row_count = 0
        dram_row_count = 0
        hbm_row_count = 0
        found_dram_prod_ids = set()
        found_hbm_prod_ids = set()

        # 구간마다 "제품 ID별 행 수"를 받아서 합산
        for partition_condition in split_conditions:
            group_df = run_query(
                build_group_count_query(query_table_name, prod_id_columns, partition_condition)
            )
            if len(group_df) == 0:
                continue

            # 총 Row 수 = 모든 제품 ID(조합)의 행 수 합계 (제품 ID가 NULL 인 행도 포함)
            total_row_count += int(group_df["row_count"].sum())

            # DRAM
            secu_rows, secu_ids = summarize_group_counts(group_df, prod_id_columns, dram_prod_ids)
            dram_row_count += secu_rows
            found_dram_prod_ids |= secu_ids

            # HBM
            secu_rows, secu_ids = summarize_group_counts(group_df, prod_id_columns, hbm_prod_ids)
            hbm_row_count += secu_rows
            found_hbm_prod_ids |= secu_ids

        # 결과 채우기
        table_result["총 Row 수"] = total_row_count

        table_result["국가핵심기술(DRAM) Row Count"] = dram_row_count
        table_result["국가핵심기술(DRAM) 제품 수"] = len(found_dram_prod_ids)
        table_result["국가핵심기술(DRAM) 보유 여부"] = "Y" if dram_row_count >= 1 else "N"

        table_result["국가핵심기술(HBM) Row Count"] = hbm_row_count
        table_result["국가핵심기술(HBM) 제품 수"] = len(found_hbm_prod_ids)
        table_result["국가핵심기술(HBM) 보유 여부"] = "Y" if hbm_row_count >= 1 else "N"

        table_result["DRAM Row 비율"] = calculate_ratio(dram_row_count, total_row_count)
        table_result["HBM Row 비율"] = calculate_ratio(hbm_row_count, total_row_count)

    except Exception as error:
        error_message = f"조회 실패: {error}"

    return table_result, error_message


# ============================================================
# 메인 실행
# ============================================================
def main():
    start_time = time.time()

    if not os.path.exists(PARTITION_TABLE_FILE):
        print(f"[에러] {PARTITION_TABLE_FILE} 파일이 없습니다.")
        return

    table_names = load_partition_table_names(PARTITION_TABLE_FILE)

    # 보안 제품 ID 목록은 처음에 한 번만 조회
    dram_prod_ids = load_secu_prod_ids(DRAM_PROD_LIST_QUERY)
    hbm_prod_ids = load_secu_prod_ids(HBM_PROD_LIST_QUERY)
    print(f"보안 제품 ID: DRAM {len(dram_prod_ids)}개 / HBM {len(hbm_prod_ids)}개")

    total_table_count = len(table_names)
    print(f"조사 대상 테이블: {total_table_count}개 (동시 조회 {MAX_WORKERS}개, 구간 단위 {SPLIT_UNIT})")

    results_by_table = {}
    errors = []
    finished_count = 0

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        # 모든 테이블 조사를 작업으로 등록
        future_to_table = {}
        for table_name in table_names:
            future = executor.submit(investigate_table, table_name, dram_prod_ids, hbm_prod_ids)
            future_to_table[future] = table_name

        # 끝나는 순서대로 결과 받기
        for future in as_completed(future_to_table):
            table_name = future_to_table[future]
            table_result, error_message = future.result()

            results_by_table[table_name] = table_result
            if error_message:
                errors.append({"테이블명": table_name, "내용": error_message})

            finished_count += 1
            print(
                f"[{finished_count}/{total_table_count}] {table_name} "
                f"- DRAM {table_result['국가핵심기술(DRAM) Row Count']}건, "
                f"HBM {table_result['국가핵심기술(HBM) Row Count']}건"
                + (f"  ※ {error_message}" if error_message else "")
            )

    # error_table.txt 에 있던 테이블 순서대로 정렬해서 저장
    result_rows = [results_by_table[table_name] for table_name in table_names]
    result_df = pd.DataFrame(result_rows)
    error_df = pd.DataFrame(errors, columns=["테이블명", "내용"])

    with pd.ExcelWriter(OUTPUT_FILE, engine="openpyxl") as writer:
        result_df.to_excel(writer, sheet_name="적재현황", index=False)
        error_df.to_excel(writer, sheet_name="확인필요", index=False)

    elapsed_minutes = (time.time() - start_time) / 60
    dram_table_count = (result_df["국가핵심기술(DRAM) 보유 여부"] == "Y").sum()
    hbm_table_count = (result_df["국가핵심기술(HBM) 보유 여부"] == "Y").sum()

    print("=" * 60)
    print(f"완료: {OUTPUT_FILE} (소요 {elapsed_minutes:.1f}분)")
    print(f"DRAM 보유 테이블: {dram_table_count}개 / HBM 보유 테이블: {hbm_table_count}개")
    print(f"확인 필요(제품 ID 컬럼 없음, 조회 실패): {len(error_df)}개")


if __name__ == "__main__":
    main()
