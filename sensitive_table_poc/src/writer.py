"""결과 저장: results.jsonl(상세) + result_MMDDHHMM.xlsx(검토용 엑셀)."""
from __future__ import annotations

import json
import threading
from datetime import datetime
from pathlib import Path

import pandas as pd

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


def write_summary(out_dir: Path) -> Path:
    """results.jsonl을 검토용 엑셀 파일(result_MMDDHHMM.xlsx)로 저장한다."""
    latest: dict[str, dict] = {}
    for line in (out_dir / "results.jsonl").read_text(encoding="utf-8").splitlines():
        if line.strip():
            r = json.loads(line)
            latest[r["table_id"]] = r          # 재처리 시 마지막 결과 우선

    rows = []
    for r in latest.values():
        sd = r.get("sensitive_data", [])
        tag_names, tag_reasons = format_tags(r)
        # 민감 컬럼 + 행 조건의 기준 컬럼 (중복 없이, 나온 순서대로)
        sensitive_columns = list(dict.fromkeys(s["column_name"] for s in sd if s.get("column_name")))
        rows.append({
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
        })

    timestamp = datetime.now().strftime("%m%d%H%M")   # 월·일·시·분, 예: 11181647
    path = out_dir / f"result_{timestamp}.xlsx"
    pd.DataFrame(rows, columns=SUMMARY_COLUMNS).to_excel(path, index=False, sheet_name="result")
    return path
