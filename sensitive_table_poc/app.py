#!/usr/bin/env python3
"""Data Lake 민감 테이블 식별 PoC — 실행 진입점.

실행: python app.py
- 입력: data/datalake_crawling_result_{스키마}.txt, data/keywords.txt
        (국가핵심기술 탐지 O이면 data/keywords_core_tech.txt도 필요)
- 출력: output/results.jsonl, output/result_MMDDHHMM.xlsx
- 실행하면 브라우저에 로컬 UI(ui.py)가 열린다
- LLM 연결 정보는 환경변수(LLM_PROVIDER, LLM_BASE_URL, LLM_MODEL, LLM_API_KEY)로 지정
"""
from __future__ import annotations

import logging
import threading
from collections import Counter
from pathlib import Path

from src.classifier import SensitiveTableClassifier
from src.tagger import HighRiskTagger, tag_core_tech
from src.config import load_settings
from src.core_tech import detect_core_tech_tables
from src.llm_client import RunGuard, RunStopped, create_client
from src.runner import bounded_map, log_memory
from src.loader import count_tables, iter_tables, load_core_tech_keywords, load_keywords
from src.writer import ResultWriter, write_summary

# ── 실행 설정 (필요하면 여기 값만 바꾼다) ──────────────────
ROOT = Path(__file__).parent
SCHEMAS = ["scm", "mes", "cim", "erp", "mmd", "pis", "test"]   # 선택 가능한 스키마 (화면에 이 순서로 표시)
KEYWORDS_FILE = ROOT / "data" / "keywords.txt"
CORE_TECH_KEYWORDS_FILE = ROOT / "data" / "keywords_core_tech.txt"
MAX_CONSECUTIVE_TIMEOUTS = 7        # 테이블 이만큼이 연속으로 LLM 시간 초과로 끝나면 실행을 멈추고 지금까지의 결과를 저장   # 국가핵심기술 탐지 O일 때만 사용
OUT_DIR = ROOT / "output"
WORKERS = 4                     # 동시에 처리할 테이블 수


def tables_file(schema: str) -> Path:
    """스키마별 크롤링 결과 파일 경로: data/datalake_crawling_result_{schema}.txt"""
    return ROOT / "data" / f"datalake_crawling_result_{schema}.txt"


def as_schema_list(schemas) -> list[str]:
    """'cim' 또는 ['cim', 'erp'] → ['cim', 'erp'] (중복 제거, 순서 유지)."""
    return list(dict.fromkeys([schemas] if isinstance(schemas, str) else schemas))


def input_files(schemas, core_tech: bool) -> list[Path]:
    """실행에 필요한 입력 파일 목록 (스키마는 1개 또는 여러 개)."""
    files = [tables_file(s) for s in as_schema_list(schemas)] + [KEYWORDS_FILE]
    if core_tech:
        files.append(CORE_TECH_KEYWORDS_FILE)
    return files


def load_run_keywords(core_tech: bool):
    """민감 판정에 쓸 키워드.

    - 국가핵심기술 탐지 X: keywords.txt 전체
    - 국가핵심기술 탐지 O: keywords.txt 전체 + keywords_core_tech.txt 전체
    두 경우 모두 테이블마다 classifier가 다시 거른다: keywords.txt는 sys_cd가 "*"(전사 공통)이거나
    그 테이블의 시스템코드(크롤링 결과의 시스템코드)와 같은 키워드만 쓰고, 국가핵심기술 키워드는 항상 쓴다(sys_cd="*").
    """
    keywords = load_keywords(KEYWORDS_FILE)
    if not core_tech:
        return keywords
    return keywords + load_core_tech_keywords(CORE_TECH_KEYWORDS_FILE)


def ended_by_timeout(r) -> bool:
    """테이블 처리가 LLM 시간 초과 오류로 끝났는지 (민감 판정 오류, 또는 고위험 태깅 실패 사유)."""
    texts = [r.error or ""] + list(r.review_reason)
    return any("LLM 호출 시간 초과" in t for t in texts)      # llm_client.LLMTimeout의 메시지


def run(schema=SCHEMAS[0], model: str | None = None, reasoning_effort: str | None = None,
        core_tech: bool = False, on_stage=None, on_detect=None, on_result=None, stop_event=None) -> Path | None:
    """파이프라인 전체 실행. 결과 엑셀 경로를 돌려준다.

    schema: 읽어 올 크롤링 결과 파일의 스키마명. 1개('scm') 또는 여러 개(['cim', 'erp'])
            여러 개면 각 datalake_crawling_result_{스키마}.txt의 테이블을 합쳐 한 번에 돌리고 엑셀 1개로 저장한다
    model, reasoning_effort: UI에서 고른 값. None이면 환경변수(LLM_MODEL 등) 값을 쓴다
    core_tech: 국가핵심기술 탐지 여부 (STEP 0의 O/X)
      - False(X): 모든 테이블 → 민감 판정 → 고위험 태깅(LLM)
      - True(O) : 모든 테이블 → 국가핵심기술(HBM) 탐지 → 포함된 테이블만 민감 판정 → 고위험 태깅(규칙: L1)
                  (국가핵심기술 키워드 없이 일반 키워드로만 민감이면 고위험 태깅은 X와 같이 LLM으로)

    on_stage  : 단계가 바뀔 때 on_stage(단계명, 대상 테이블 수)를 호출 (UI 진행 표시용)
    on_detect : 국가핵심기술 탐지가 테이블 1건 끝날 때마다 호출
    on_result : 민감 판정이 테이블 1건 끝날 때마다 호출
    stop_event: threading.Event. 설정되면(중지 버튼) 새 LLM 요청을 보내지 않고, 지금까지 끝난 결과만 바로 엑셀로 저장한다
    테이블 MAX_CONSECUTIVE_TIMEOUTS개가 연속으로 LLM 시간 초과로 끝나면 stop_event를 스스로 설정해 같은 방식으로 멈춘다
    """
    schemas = as_schema_list(schema)
    missing = [str(p) for p in input_files(schemas, core_tech) if not p.exists()]
    if missing:
        logging.error("입력 파일이 없습니다: %s", ", ".join(missing))
        return None
    s = load_settings(model=model, reasoning_effort=reasoning_effort)
    keywords = load_run_keywords(core_tech)
    total = sum(count_tables(tables_file(name)) for name in schemas)
    logging.info("스키마 %s · 키워드 %d개, 대상 테이블 %d개 · 모델 %s · reasoning_effort %s · 국가핵심기술 %s",
                 ", ".join(schemas), len(keywords), total, s.model, getattr(s, "reasoning_effort", "-"),
                 "O" if core_tech else "X")
    log_memory("시작")

    def run_tables(only: set[str] | None = None):
        """고른 스키마의 테이블을 하나씩 (스키마는 순서대로). 테이블 전체를 메모리에 올리지 않는다."""
        for name in schemas:
            for t in iter_tables(tables_file(name)):
                if only is None or t.table_id in only:
                    yield t

    detections, only = None, None
    if core_tech:                                                # 0단계: 국가핵심기술(HBM) 포함 테이블 탐지
        if on_stage:
            on_stage("국가핵심기술 탐지", total)
        found = detect_core_tech_tables(run_tables(), total=total, on_progress=on_detect, stop_event=stop_event)
        detections = [d.to_row() for d in found]
        only = {d.table_id for d in found if d.found}            # 포함된 테이블만 민감 판정
        total = len(only)
        logging.info("국가핵심기술 포함 테이블 %d개 → 민감 판정 대상", total)
        log_memory("탐지 끝")
        if stop_event is not None and stop_event.is_set():
            only, total = set(), 0                               # 탐지 중에 중지했으면 판정은 건너뜀

    stop_event = stop_event or threading.Event()
    guard = RunGuard(stop_event, MAX_CONSECUTIVE_TIMEOUTS)       # 중지·시간 초과 테이블 연속 → 새 LLM 요청 차단
    client = create_client(s)
    client.guard = guard
    classifier = SensitiveTableClassifier(keywords, s, client)   # 1단계: 민감 여부 판정
    tagger = HighRiskTagger(keywords, s, client)                 # 2단계: 고위험 유형 태깅 (LLM)

    def process_table(table):
        """테이블 1건: 민감 여부를 판정하고, 민감이면 고위험 유형 태그를 붙인다."""
        result = classifier.classify(table)
        if result.decision == "sensitive":
            if core_tech:
                tag_core_tech(result)            # 국가핵심기술 키워드의 L1 → 국가핵심기술_{L1}
            if not result.high_risk_tags:        # X 분기, 또는 O 분기에서 일반 키워드로만 민감인 테이블
                tagger.tag_result(table, result)
        return result

    if on_stage:
        on_stage("판정", total)
    counts: Counter = Counter()
    done_count = 0
    with ResultWriter(OUT_DIR, append=False) as w:
        tables = run_tables(only) if total else iter(())
        # 테이블을 하나씩 꺼내 WORKERS개씩 처리 (메모리에는 처리 중·대기 중인 몇 개만).
        # 중지되면 새 테이블을 넣지 않고, 진행 중인 테이블은 기다리지 않는다
        # (이미 보낸 요청의 응답만 받고 끝나며, 그 뒤 새 LLM 요청은 guard가 막는다)
        for f in bounded_map(process_table, tables, WORKERS, stop_event):
            try:
                r = f.result()
            except RunStopped:                 # 중단 신호로 끝난 테이블은 결과에서 뺀다
                continue
            done_count += 1
            guard.record_table(timed_out=ended_by_timeout(r))   # 시간 초과로 끝난 테이블이 연속 N개면 중단
            w.write(r)
            counts[r.decision] += 1
            counts["needs_review"] += r.needs_review
            logging.info("[%d/%d] %-32s %-13s conf=%.2f review=%s", done_count, total,
                         r.table_id, r.decision, r.confidence, r.needs_review)
            if on_result:
                on_result(r)
            if done_count % 200 == 0:
                log_memory(f"판정 {done_count}/{total}")
        if stop_event.is_set():
            logging.warning("실행 중단(%s): %d/%d 테이블까지의 결과를 저장합니다. 진행 중이던 테이블은 결과에서 빠집니다.",
                            guard.reason or "사용자 중지", done_count, total)
    if on_stage:
        on_stage("엑셀 저장", total)
    summary = write_summary(OUT_DIR, core_tech=core_tech, detections=detections)
    log_memory("엑셀 저장 끝")
    logging.info("완료: %s", dict(counts))
    logging.info("결과 파일: %s", summary)
    return summary


def format_elapsed(seconds: float) -> str:
    """초를 '1시간 2분 3.4초' 형태로 바꾼다."""
    minutes, sec = divmod(seconds, 60)
    hours, minutes = divmod(int(minutes), 60)
    if hours:
        return f"{hours}시간 {minutes}분 {sec:.1f}초"
    if minutes:
        return f"{minutes}분 {sec:.1f}초"
    return f"{sec:.1f}초"


if __name__ == "__main__":
    from ui import launch      # python app.py → 로컬 UI 실행
    launch()
