"""입력 txt 파일을 읽는 모듈.

입력 파일은 모두 Excel에서 복사해 붙여넣은 txt(탭으로 구분)라고 가정한다.

- 키워드 파일(keywords.txt) 열: sys_cd, keyword, description, equivalent_terms, high_risk_tag,
                              source, source_detail, history
- 국가핵심기술 키워드 파일(keywords_core_tech.txt) 열: L1, L2, L3, L4, L5_keyword, equivalent_terms,
                              source, source_detail, history
- 크롤링 결과 파일 열(한글): 시스템코드, 스키마, 테이블명(물리), 테이블한글명, 원천테이블, 잠금여부, 설명, 컬럼,
                      컬럼설명, 동치컬럼, 표준용어, 표준용어내용, 데이터타입, 샘플값, 샘플산출방법
  (테이블명, 추가설명, 속성 열은 쓰지 않는다)
"""
import csv
import logging
from dataclasses import dataclass
from pathlib import Path

import pandas as pd
from .models import ColumnMeta, Keyword, TableMeta

log = logging.getLogger(__name__)

# 크롤링 결과 파일의 한글 열 이름 → 코드에서 쓰는 이름 (열 이름의 공백은 무시하고 비교)
CRAWL_COLUMNS = {
    "시스템코드": "sys_cd",
    "스키마": "schema_name",
    "테이블명(물리)": "table_name",
    "테이블한글명": "table_kor_name",
    "원천테이블": "source_table",
    "잠금여부": "locked",
    "설명": "table_desc",
    "컬럼": "column_name",
    "컬럼설명": "column_desc",
    "동치컬럼": "equivalent_columns",
    "표준용어": "std_term",
    "표준용어내용": "std_term_desc",
    "데이터타입": "data_type",
    "샘플값": "sample_values",
    "샘플산출방법": "sample_source",
}
REQUIRED_COLUMNS = ["sys_cd", "schema_name", "table_name", "column_name"]   # 없으면 실행할 수 없는 열

def read_txt(path: str) -> pd.DataFrame:
    """탭으로 구분된 txt 파일을 DataFrame으로 읽는다."""
    # keep_default_na=False: 빈 칸을 NaN이 아닌 빈 문자열("")로 읽는다.
    try:
        df = pd.read_csv(path, sep="\t", dtype=str, keep_default_na=False, encoding="utf-8-sig")
    except UnicodeDecodeError:
        df = pd.read_csv(path, sep="\t", dtype=str, keep_default_na=False, encoding="cp949")

    df.columns = [col.strip().lower() for col in df.columns]

    # 모든 칸의 앞뒤 공백 제거
    for col in df.columns:
        df[col] = df[col].str.strip()
    return df


def load_keywords(path: str) -> list[Keyword]:
    """keywords.txt를 읽는다.

    열: sys_cd, keyword, description, equivalent_terms, high_risk_tag, source, source_detail, history
    - sys_cd가 "*"이면 모든 시스템, 아니면 해당 시스템 테이블에만 적용
    - equivalent_terms는 "|"로 구분 (예: Yield|YLD)
    - high_risk_tag, source, source_detail은 기록용이라 읽지 않는다. (고위험 유형은 tagger.py가 LLM으로 매핑)
    - history가 "삭제"인 키워드는 제외한다.
    """
    df = read_txt(path)
    df = df[df["keyword"] != ""]                             # 키워드가 빈 행 제거
    df = df[df["history"] != "삭제"]                         # history가 '삭제'인 키워드 제외
    df = df.drop_duplicates(subset=["sys_cd", "keyword"])    # 같은 시스템의 같은 키워드 중복 제거

    keywords = []
    for number, row in enumerate(df.to_dict("records"), start=1):
        sys_cd = row["sys_cd"] or "*"                        # 빈 칸은 전체 적용(*)으로 간주
        equivalent_terms = [t.strip() for t in row["equivalent_terms"].split("|") if t.strip()]
        keywords.append(Keyword(
            keyword_id=f"K-{number:03d}",                    # 예: K-001
            keyword=row["keyword"],
            description=row["description"],
            equivalent_terms=equivalent_terms,
            sys_cd=sys_cd,
        ))
    return keywords


CORE_TECH_LEVELS = ["l1", "l2", "l3", "l4"]   # 국가핵심기술 분류 열 (read_txt가 열 이름을 소문자로 바꾼다)


def load_core_tech_keywords(path: str) -> list[Keyword]:
    """keywords_core_tech.txt를 읽는다. (국가핵심기술 탐지 O 분기에서만 사용)

    열: L1, L2, L3, L4, L5_keyword, equivalent_terms, source, source_detail, history
    - 키워드 = L5_keyword, 분류 = [L1, L2, L3, L4] → LLM에는 키워드 · 분류 · 동치 표현을 보낸다
    - 문자열 매칭(사전 매칭)은 L5_keyword와 equivalent_terms로만 한다 (L1~L4는 분류명이라 매칭하지 않음)
    - 모든 시스템에 적용(sys_cd="*")하고, keyword_id는 T-001 형태로 매긴다 (일반 키워드 K-001과 구분)
    - source, source_detail은 기록용이라 읽지 않는다. history가 "삭제"인 키워드는 제외한다.
    """
    df = read_txt(path)
    missing = [c for c in [*CORE_TECH_LEVELS, "l5_keyword"] if c not in df.columns]
    if missing:
        raise ValueError(f"{Path(path).name}에 필요한 열이 없습니다: {', '.join(c.upper() for c in missing)}")
    for col in ("equivalent_terms", "history"):          # 선택 열이 없으면 빈 값으로 채운다
        if col not in df.columns:
            df[col] = ""
    df = df[df["l5_keyword"] != ""]                          # 키워드가 빈 행 제거
    df = df[df["history"] != "삭제"]                         # history가 '삭제'인 키워드 제외
    df = df.drop_duplicates(subset=[*CORE_TECH_LEVELS, "l5_keyword"])   # 같은 분류의 같은 키워드 중복 제거

    keywords = []
    for number, row in enumerate(df.to_dict("records"), start=1):
        equivalent_terms = [t.strip() for t in row["equivalent_terms"].split("|") if t.strip()]
        keywords.append(Keyword(
            keyword_id=f"T-{number:03d}",                    # 예: T-001
            keyword=row["l5_keyword"],
            equivalent_terms=equivalent_terms,
            sys_cd="*",
            levels=[row[c] for c in CORE_TECH_LEVELS],
        ))
    return keywords


def count_tables(path: str) -> int:
    """크롤링 결과 파일의 테이블 수만 빠르게 센다. (UI 표시용)

    load_tables()는 모든 열을 읽고 컬럼마다 객체를 만들어 큰 파일에서 느리다.
    여기서는 스키마 · 테이블명 · 컬럼 열만 읽고, load_tables()와 같은 기준(테이블명·컬럼이 빈 행 제외)으로 센다.
    """
    wanted = {k: v for k, v in CRAWL_COLUMNS.items() if v in ("schema_name", "table_name", "column_name")}
    usecols = lambda c: c.replace(" ", "").strip() in wanted              # noqa: E731
    try:
        df = pd.read_csv(path, sep="\t", dtype=str, keep_default_na=False, encoding="utf-8-sig", usecols=usecols)
    except UnicodeDecodeError:
        df = pd.read_csv(path, sep="\t", dtype=str, keep_default_na=False, encoding="cp949", usecols=usecols)
    df = df.rename(columns=lambda c: wanted[c.replace(" ", "").strip()]).apply(lambda col: col.str.strip())
    if not {"table_name", "column_name"} <= set(df.columns):
        return 0
    if "schema_name" not in df.columns:
        df["schema_name"] = ""
    df = df[(df["table_name"] != "") & (df["column_name"] != "")]
    return int(df[["schema_name", "table_name"]].drop_duplicates().shape[0])


def _new_table(row: dict) -> TableMeta:
    return TableMeta(
        sys_cd=row["sys_cd"],
        schema_name=row["schema_name"],
        table_name=row["table_name"],
        table_kor_name=row["table_kor_name"],
        source_table=row["source_table"],
        locked=row["locked"].upper() == "Y",
        table_desc=row["table_desc"],
    )


def _new_column(row: dict) -> ColumnMeta:
    return ColumnMeta(
        column_name=row["column_name"],
        column_desc=row["column_desc"],
        equivalent_columns=row["equivalent_columns"],
        std_term=row["std_term"],
        std_term_desc=row["std_term_desc"],
        data_type=row["data_type"],
        sample_values=[v.strip() for v in row["sample_values"].split("|") if v.strip()],
        sample_source=row["sample_source"],
    )


def load_tables(path: str) -> list[TableMeta]:
    """크롤링 결과 파일 전체를 한 번에 읽는다. 파일은 컬럼 1개당 1행이므로 테이블 단위로 묶는다.

    파일 전체를 메모리에 올리므로 큰 파일에는 iter_tables()를 쓴다.
    """
    df = read_txt(path)
    df = df.rename(columns=lambda c: CRAWL_COLUMNS.get(c.replace(" ", ""), c))   # 한글 열 이름 → 영문
    korean = {v: k for k, v in CRAWL_COLUMNS.items()}                          # 오류 메시지용
    missing = [korean[c] for c in REQUIRED_COLUMNS if c not in df.columns]
    if missing:
        raise ValueError(f"{Path(path).name}에 필요한 열이 없습니다: {', '.join(missing)}")
    for col in CRAWL_COLUMNS.values():           # 선택 열이 없으면 빈 값으로 채운다
        if col not in df.columns:
            df[col] = ""
    tables = {}  # key: "스키마.테이블명", value: TableMeta

    for row in df.to_dict("records"):
        if row["table_name"] == "" or row["column_name"] == "":
            continue  # 빈 행 건너뜀

        table_key = f"{row['schema_name']}.{row['table_name']}"
        if table_key not in tables:
            tables[table_key] = _new_table(row)
        tables[table_key].columns.append(_new_column(row))
    return list(tables.values())


# ---------------------------------------------------------------------------
# 큰 크롤링 파일용: 한 줄씩 읽기 (메모리에는 테이블 1개 분량만)
# ---------------------------------------------------------------------------
def _crawl_rows(path):
    """크롤링 결과 파일을 한 줄씩 읽어 {영문 열 이름: 값} 행을 돌려준다. (빈 행 제외)"""
    encoding = file_encoding(path)
    with open(path, encoding=encoding, newline="") as f:
        reader = csv.reader(f, delimiter="\t")
        header = [CRAWL_COLUMNS.get(h.strip().lower().replace(" ", ""), h.strip().lower()) for h in next(reader, [])]
        korean = {v: k for k, v in CRAWL_COLUMNS.items()}
        missing = [korean[c] for c in REQUIRED_COLUMNS if c not in header]
        if missing:
            raise ValueError(f"{Path(path).name}에 필요한 열이 없습니다: {', '.join(missing)}")
        for values in reader:
            row = dict.fromkeys(CRAWL_COLUMNS.values(), "")          # 선택 열이 없으면 빈 값
            row.update((h, v.strip()) for h, v in zip(header, values))
            if row["table_name"] and row["column_name"]:
                yield row


def file_encoding(path) -> str:
    """utf-8(BOM 포함)로 끝까지 읽히면 utf-8-sig, 아니면 cp949. (파일을 메모리에 올리지 않고 확인)"""
    try:
        with open(path, encoding="utf-8-sig") as f:
            for _ in f:
                pass
        return "utf-8-sig"
    except UnicodeDecodeError:
        return "cp949"


def tables_contiguous(path) -> bool:
    """같은 테이블의 행이 파일 안에서 붙어 있는지 (크롤러가 테이블 단위로 쓰므로 보통 True)."""
    seen, current = set(), None
    for row in _crawl_rows(path):
        key = f"{row['schema_name']}.{row['table_name']}"
        if key != current:
            if key in seen:
                return False
            seen.add(key)
            current = key
    return True


def iter_tables(path):
    """크롤링 결과 파일의 테이블을 하나씩 돌려준다. 메모리에는 지금 만드는 테이블 1개 분량만 둔다.

    같은 테이블의 행이 파일 여기저기 흩어져 있으면 한 줄씩 묶을 수 없으므로 load_tables()로 전체를 읽는다.
    """
    if not tables_contiguous(path):
        log.warning("%s: 같은 테이블의 행이 떨어져 있어 파일 전체를 한 번에 읽습니다 (메모리 사용 증가)", Path(path).name)
        yield from load_tables(path)
        return
    table = None
    for row in _crawl_rows(path):
        key = f"{row['schema_name']}.{row['table_name']}"
        if table is None or table.table_id != key:
            if table is not None:
                yield table
            table = _new_table(row)
        table.columns.append(_new_column(row))
    if table is not None:
        yield table


@dataclass(frozen=True)
class TableInfo:
    """화면 표시용 테이블 정보 (컬럼·샘플값 없이 가볍게)."""
    locked: bool
    table_kor_name: str
    source_table: str


def load_table_info(path) -> dict[str, TableInfo]:
    """table_id → 잠금 여부 · 한글명 · 원천. 화면(잠금 아이콘, 상세 패널)에서만 쓴다."""
    info: dict[str, TableInfo] = {}
    for row in _crawl_rows(path):
        key = f"{row['schema_name']}.{row['table_name']}"
        if key not in info:
            info[key] = TableInfo(locked=row["locked"].upper() == "Y",
                                  table_kor_name=row["table_kor_name"], source_table=row["source_table"])
    return info
