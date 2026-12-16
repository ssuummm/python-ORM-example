"""보고 시연용 화면(show/index.html) 만들기.

로컬에 있는 키워드 · 프롬프트 · 수행 결과 파일을 읽어서, show/template.html 안에 그대로 고정(하드코딩)한
show/index.html 한 개를 만든다. 만든 index.html은 서버 없이 브라우저로 바로 열면 된다.

사용법 (sensitive_table_poc 폴더에서):
    python build_show.py                  # data/ 폴더의 파일로 show/index.html 생성
    python build_show.py --data sample    # 저장소에 들어 있는 가짜 샘플로 생성 (화면 확인용)

읽는 파일 (아래 INPUTS에서 이름을 바꿀 수 있다):
    {data}/keywords.txt              일반 키워드 (탭 구분)
    {data}/keywords_core_tech.txt    국가핵심기술 키워드 (탭 구분)
    {data}/scm_test_result.txt       scm 수행 결과 (탭 구분, 결과 엑셀 result 시트와 같은 열)
    {data}/mes_test_result.txt       mes 수행 결과
    prompts/system_prompt.md         민감 판정 프롬프트
    prompts/tag_prompt.md            고위험 태그 프롬프트
    prompts/backup/*.md              (있으면) 프롬프트 이전 버전

※ 만든 index.html에는 실제 키워드·결과가 들어 있으므로 git에 올리지 않는다 (.gitignore에 등록되어 있음).
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent
TEMPLATE = ROOT / "show" / "template.html"
PROMPT_DIR = ROOT / "prompts"

# 키워드 파일 (화면 탭 이름은 template.html에 있다)
KEYWORD_FILES = {"general": "keywords.txt", "core": "keywords_core_tech.txt"}
KEYWORD_COLS = {
    "general": ["sys_cd", "keyword", "description", "equivalent_terms", "high_risk_tag", "source", "source_detail", "history"],
    "core": ["L1", "L2", "L3", "L4", "L5_keyword", "equivalent_terms", "source", "source_detail", "history"],
}
# 수행 결과 파일: (스키마, 화면 탭 이름, 파일 이름). 순서대로 STEP 3에 탭이 생긴다
RESULT_FILES = [
    ("scm", "scm 수행 결과", "scm_test_result.txt"),
    ("mes", "mes 수행 결과", "mes_test_result.txt"),
]
PROMPT_FILES = {"system": "system_prompt.md", "tag": "tag_prompt.md"}

# 결과 화면에서 쓰는 열. 파일에 없으면 빈 값으로 채운다
RESULT_COLS = ["table_id", "schema", "table_name", "table_korean_name", "decision", "decision_reason",
               "sensitive_columns", "row_conditions", "matched_keywords", "high_risk_tag", "high_risk_tag_reason",
               "confidence", "needs_review", "review_reason", "error", "locked", "source_table"]
# 다른 이름으로 들어 있을 수 있는 열 → 화면에서 쓰는 이름
ALIASES = {"schema_name": "schema", "스키마": "schema", "table_kor_name": "table_korean_name", "테이블한글명": "table_korean_name",
           "테이블명(물리)": "table_name", "잠금여부": "locked", "원천테이블": "source_table"}


def read_tsv(path: Path) -> pd.DataFrame:
    """탭 구분 txt를 문자열 표로 읽는다 (utf-8 → 안 되면 cp949). 앞뒤 공백은 지운다."""
    try:
        df = pd.read_csv(path, sep="\t", dtype=str, keep_default_na=False, encoding="utf-8-sig")
    except UnicodeDecodeError:
        df = pd.read_csv(path, sep="\t", dtype=str, keep_default_na=False, encoding="cp949")
    df.columns = [str(c).strip() for c in df.columns]
    return df.apply(lambda col: col.str.strip())


def load_keywords(data_dir: Path) -> dict:
    out = {}
    for key, name in KEYWORD_FILES.items():
        path = data_dir / name
        if not path.exists():
            print(f"  [경고] {path} 없음 → 키워드 표가 비어 보입니다")
            out[key] = {"rows": []}
            continue
        df = read_tsv(path)
        lower = {c.lower(): c for c in df.columns}            # 열 이름 대소문자 차이 허용 (l1 → L1)
        cols = KEYWORD_COLS[key]
        df = df.rename(columns={lower[c.lower()]: c for c in cols if c.lower() in lower})
        for c in cols:
            if c not in df.columns:
                df[c] = ""
        out[key] = {"rows": df[cols].to_dict("records")}
        print(f"  키워드 {name}: {len(df)}행")
    return out


def load_prompts(prompt_dir: Path) -> dict:
    out = {}
    for key, name in PROMPT_FILES.items():
        path = prompt_dir / name
        text = path.read_text(encoding="utf-8") if path.exists() else ""
        if not path.exists():
            print(f"  [경고] {path} 없음 → 프롬프트가 비어 보입니다")
        versions = []
        for f in sorted((prompt_dir / "backup").glob(f"{path.stem}_*{path.suffix}"), reverse=True):   # 최신순
            stamp = f.stem.rsplit("_", 2)[-2:]                  # ['1118', '164701']
            label = f"{stamp[0][:2]}/{stamp[0][2:]} {stamp[1][:2]}:{stamp[1][2:4]}:{stamp[1][4:]}" if len(stamp) == 2 else f.stem
            versions.append({"label": label, "text": f.read_text(encoding="utf-8")})
        out[key] = {"name": name, "text": text, "versions": versions}
        print(f"  프롬프트 {name}: {len(text):,}자 · 이전 버전 {len(versions)}개")
    return out


def join_unique(values) -> str:
    """' | '로 이어진 값들을 중복 없이 합친다."""
    return " | ".join(dict.fromkeys(v.strip() for x in values for v in str(x).split(" | ") if v.strip()))


def merge_keyword_rows(df: pd.DataFrame) -> pd.DataFrame:
    """국가핵심기술 분기 결과(매칭 키워드 1개 = 1행)를 테이블 1건 = 1행으로 합친다."""
    rows = []
    for _, g in df.groupby("table_id", sort=False):
        tags = dict.fromkeys(t.strip() for x in g["high_risk_tag"] for t in str(x).split("|") if t.strip())
        rows.append({**g.iloc[0].to_dict(),
                     "sensitive_columns": join_unique(g["sensitive_columns"]),
                     "row_conditions": join_unique(g["row_conditions"]),
                     "matched_keywords": join_unique(g.loc[g["matched_keyword"] != "", "matched_keyword"]),
                     "high_risk_tag": "|".join(tags),
                     "high_risk_tag_reason": join_unique(g["high_risk_tag_reason"])})
    return pd.DataFrame(rows)


def is_true(value: str) -> bool:
    return str(value).strip().lower() in ("true", "1", "y", "yes", "o")


def load_result(schema: str, label: str, path: Path) -> dict | None:
    """수행 결과 txt → 화면용 행 목록 (테이블 1건 = 1행)."""
    if not path.exists():
        print(f"  [경고] {path} 없음 → '{label}' 탭을 만들지 않습니다")
        return None
    df = read_tsv(path)
    n_lines = len(df)
    df = df.rename(columns={c: ALIASES[c] for c in df.columns if c in ALIASES and ALIASES[c] not in df.columns})
    optional = ("table_id", "locked", "source_table") + (("matched_keywords",) if "matched_keyword" in df.columns else ())
    missing = [c for c in RESULT_COLS if c not in df.columns and c not in optional]
    for c in RESULT_COLS + ["matched_keyword"]:
        if c not in df.columns:
            df[c] = ""
    if not (df["schema"] != "").any():
        df["schema"] = schema
    df["table_id"] = df["table_id"].where(df["table_id"] != "", df["schema"] + "." + df["table_name"])
    if (df["matched_keyword"] != "").any():                   # 국가핵심기술 분기 결과 (매칭 키워드 1개 = 1행)
        df = merge_keyword_rows(df)
    df["needs_review"] = df["needs_review"].map(lambda v: "True" if is_true(v) else "False")
    df["locked"] = df["locked"].map(lambda v: "True" if is_true(v) else "False")
    df["decision"] = df["decision"].str.lower()
    print(f"  결과 {path.name}: {n_lines}행 → 테이블 {len(df)}개"
          + (f" · 파일에 없는 열(빈 값으로 표시): {', '.join(missing)}" if missing else ""))
    return {"schema": schema, "label": label, "columns": RESULT_COLS[1:], "rows": df[RESULT_COLS].to_dict("records")}


def build(data_dir: Path, out: Path) -> None:
    print(f"입력 폴더: {data_dir}")
    data = {"keywords": load_keywords(data_dir), "prompts": load_prompts(PROMPT_DIR),
            "results": [r for s, label, name in RESULT_FILES if (r := load_result(s, label, data_dir / name))]}
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    text = text.replace("</", "<\\/")                          # HTML 안에 넣어도 <script>가 끊기지 않게
    html = TEMPLATE.read_text(encoding="utf-8")
    if "__DEMO_DATA__" not in html:
        raise SystemExit(f"{TEMPLATE}에 __DEMO_DATA__ 자리가 없습니다.")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html.replace("__DEMO_DATA__", text, 1), encoding="utf-8")
    print(f"완료: {out} ({out.stat().st_size / 1024:,.0f} KB) → 브라우저로 열면 됩니다.")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="보고 시연용 show/index.html 만들기")
    ap.add_argument("--data", default="data", help="txt 파일이 있는 폴더 (기본: data)")
    ap.add_argument("--out", default="show/index.html", help="만들 html 파일 (기본: show/index.html)")
    args = ap.parse_args()
    build((ROOT / args.data).resolve(), (ROOT / args.out).resolve())
