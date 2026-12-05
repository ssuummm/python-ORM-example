"""결과 저장: results.jsonl(상세) + result_MMDDHHMM.xlsx(검토용 엑셀)."""
from __future__ import annotations

import json
import threading
from datetime import datetime
from pathlib import Path

import pandas as pd

from .core_tech import FAILED
from .models import TableResult


class ResultWriter:
    def __init__(self, out_dir: Path, append: bool):
        out_dir.mkdir(parents=True, exist_ok=True)
        self.path = out_dir / "results.jsonl"
        self._f = open(self.path, "a" if append else "w", encoding="utf-8")
        self._lock = threading.Lock()

    def write(self, r: TableResult):
        with self._lock:
            self._f.write(r.model_dump_json() + "\n")
            self._f.flush()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._f.close()


def format_tags(result: dict) -> tuple[str, str]:
    """high_risk_tags를 엑셀용 (유형명 "|" 결합, "유형: 근거" 결합) 두 문자열로 바꾼다."""
    tags = result.get("high_risk_tags", [])
    names = "|".join(t["tag"] for t in tags)
    reasons = " | ".join(f'{t["tag"]}: {t["reason"]}' for t in tags)
    return names, reasons


# 결과 엑셀의 열 순서 (A열부터)
SUMMARY_COLUMNS = ["table_id", "sys_cd", "decision", "decision_reason",
                   "sensitive_columns", "row_conditions", "matched_keywords",
                   "high_risk_tag", "high_risk_tag_reason",                    # tagger 결과
                   "confidence", "needs_review", "review_reason", "error"]


# 국가핵심기술 탐지 O 분기의 결과 엑셀 열 순서: 매칭 키워드 1개 = 1행, 키워드마다 L1~L4를 붙인다
CORE_TECH_COLUMNS = ["table_id", "sys_cd", "decision", "decision_reason",
                     "matched_keyword", "L1", "L2", "L3", "L4",
                     "high_risk_tag", "high_risk_tag_reason",   # 국가핵심기술 키워드: 국가핵심기술_{L1} / 일반 키워드로만 민감: LLM 태그·이유
                     "sensitive_columns", "row_conditions",                    # 이 키워드로 민감 판정된 컬럼·행 조건
                     "confidence", "needs_review", "review_reason", "error"]
CORE_TECH_TAG_REASON = "국가핵심기술 키워드 L1 매핑"     # 국가핵심기술 키워드 행의 high_risk_tag_reason (규칙 기반이라 고정 문구)
DETECT_SHEET = "국가핵심기술_탐지"
DETECT_COLUMNS = ["table_id", "prod_id_columns", "status", "found_prod_id", "note"]
ERROR_SHEET = "에러_로그"
ERROR_COLUMNS = ["stage", "table_id", "error"]


def read_results(out_dir: Path) -> list[dict]:
    """results.jsonl을 읽는다. 같은 테이블이 여러 번 있으면 마지막 결과를 쓴다."""
    latest: dict[str, dict] = {}
    for line in (out_dir / "results.jsonl").read_text(encoding="utf-8").splitlines():
        if line.strip():
            r = json.loads(line)
            latest[r["table_id"]] = r          # 재처리 시 마지막 결과 우선
    return list(latest.values())


def finding_columns(findings: list[dict]) -> list[str]:
    """민감 컬럼 + 행 조건의 기준 컬럼 + 행 조건 안에 쓰인 다른 컬럼 (중복 없이, 나온 순서대로)."""
    names = []
    for s in findings:
        names.append(s.get("column_name"))
        names.extend(s.get("condition_columns") or [])
    return list(dict.fromkeys(n for n in names if n))


def summary_row(r: dict) -> dict:
    """테이블 1건 = 1행 (기본 분기)."""
    sd = r.get("sensitive_data", [])
    tag_names, tag_reasons = format_tags(r)
    sensitive_columns = finding_columns(sd)
    return {
        "table_id": r["table_id"],
        "sys_cd": r["sys_cd"],
        "decision": r["decision"],
        "decision_reason": r.get("decision_reason", ""),
        "sensitive_columns": " | ".join(sensitive_columns),
        "row_conditions": " | ".join(s["row_condition"] or "" for s in sd if s["type"] == "row_condition"),
        "matched_keywords": " | ".join(sorted({f'{m["keyword_id"]}:{m["keyword"]}' for s in sd for m in s["matched_keywords"]})),
        "high_risk_tag": tag_names,                                         # tagger 결과
        "high_risk_tag_reason": tag_reasons,
        "confidence": r.get("confidence"),
        "needs_review": r.get("needs_review"),
        "review_reason": " | ".join(r.get("review_reason", [])),
        "error": r.get("error") or "",
    }


def core_tech_rows(r: dict) -> list[dict]:
    """매칭 키워드 1개 = 1행 (국가핵심기술 분기). 매칭 키워드가 없는 테이블은 키워드 칸이 빈 1행.

    고위험 태그: 국가핵심기술 키워드 행은 국가핵심기술_{L1}.
    국가핵심기술 키워드 없이 민감인 테이블은 LLM이 고른 태그(테이블 단위)를 일반 키워드 행에 적는다.
    """
    llm_tags, llm_reasons = "", ""
    if not any(m.get("levels") for s in r.get("sensitive_data", []) for m in s["matched_keywords"]):
        llm_tags, llm_reasons = format_tags(r)
    base = {"table_id": r["table_id"], "sys_cd": r["sys_cd"], "decision": r["decision"],
            "decision_reason": r.get("decision_reason", ""), "confidence": r.get("confidence"),
            "needs_review": r.get("needs_review"), "review_reason": " | ".join(r.get("review_reason", [])),
            "error": r.get("error") or ""}
    per_keyword: dict[str, dict] = {}          # keyword_id → 키워드 정보 + 이 키워드가 걸린 컬럼·행 조건
    for s in r.get("sensitive_data", []):
        for m in s["matched_keywords"]:
            k = per_keyword.setdefault(m["keyword_id"], {"info": m, "columns": [], "conditions": []})
            for name in finding_columns([s]):
                if name not in k["columns"]:
                    k["columns"].append(name)
            if s["type"] == "row_condition" and s["row_condition"]:
                k["conditions"].append(s["row_condition"])
    if not per_keyword:
        return [{**base, "high_risk_tag": llm_tags, "high_risk_tag_reason": llm_reasons}]
    rows = []
    for _, k in sorted(per_keyword.items()):           # keyword_id 순서 (id는 엑셀에 쓰지 않음)
        levels = (k["info"].get("levels") or []) + [""] * 4
        rows.append({**base,
                     "matched_keyword": k["info"]["keyword"],
                     "L1": levels[0], "L2": levels[1], "L3": levels[2], "L4": levels[3],
                     # 국가핵심기술 키워드 → 국가핵심기술_{L1} + 고정 문구, 일반 키워드 → LLM 태그 + LLM 이유
                     "high_risk_tag": f"국가핵심기술_{levels[0]}" if levels[0] else llm_tags,
                     "high_risk_tag_reason": CORE_TECH_TAG_REASON if levels[0] else llm_reasons,
                     "sensitive_columns": " | ".join(k["columns"]),
                     "row_conditions": " | ".join(k["conditions"])})
    return rows


def split_table_id(df: pd.DataFrame) -> pd.DataFrame:
    """table_id(스키마.테이블명)를 첫 번째 '.' 기준으로 schema, table_name 두 열로 나눈다.

    두 열은 table_id가 있던 자리에 들어가고, table_id 열은 엑셀에 남기지 않는다.
    """
    parts = df["table_id"].astype(str).str.split(".", n=1, expand=True).reindex(columns=[0, 1])
    position = df.columns.get_loc("table_id")
    df = df.drop(columns="table_id")
    df.insert(position, "schema", parts[0].fillna(""))
    df.insert(position + 1, "table_name", parts[1].fillna(""))
    return df


def write_summary(out_dir: Path, core_tech: bool = False, detections: list[dict] | None = None) -> Path:
    """results.jsonl을 검토용 엑셀 파일(result_MMDDHHMM.xlsx)로 저장한다.

    core_tech : 국가핵심기술 탐지 O 분기면 True → 매칭 키워드 1개 = 1행, L1~L4 열 추가
    detections: 국가핵심기술 탐지 결과(테이블별). 있으면 '국가핵심기술_탐지' 시트와
                '에러_로그' 시트(탐지 조회 실패 + 민감 판정 에러)를 함께 저장
    """
    results = read_results(out_dir) if (out_dir / "results.jsonl").exists() else []
    if core_tech:
        df = pd.DataFrame([row for r in results for row in core_tech_rows(r)], columns=CORE_TECH_COLUMNS)
    else:
        df = pd.DataFrame([summary_row(r) for r in results], columns=SUMMARY_COLUMNS)

    timestamp = datetime.now().strftime("%m%d%H%M")   # 월·일·시·분, 예: 11181647
    path = out_dir / f"result_{timestamp}.xlsx"
    with pd.ExcelWriter(path, engine="openpyxl") as xw:               # 모든 시트에서 table_id → schema, table_name
        split_table_id(df).to_excel(xw, index=False, sheet_name="result")
        if detections is not None:
            detect_df = pd.DataFrame(detections, columns=DETECT_COLUMNS)
            split_table_id(detect_df).to_excel(xw, index=False, sheet_name=DETECT_SHEET)
            errors = [{"stage": "국가핵심기술 탐지", "table_id": d["table_id"], "error": d["note"]}
                      for d in detections if d["status"] == FAILED]
            errors += [{"stage": "민감 판정", "table_id": r["table_id"], "error": r.get("error") or ""}
                       for r in results if r["decision"] == "error"]
            split_table_id(pd.DataFrame(errors, columns=ERROR_COLUMNS)).to_excel(xw, index=False, sheet_name=ERROR_SHEET)
    return path
