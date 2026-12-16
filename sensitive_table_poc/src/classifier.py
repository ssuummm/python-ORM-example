"""1단계 민감 여부 판정: 테이블 1건을 사전매칭 → 프롬프트 → LLM → 파싱/재시도 → 병합/검증.

고위험 유형 태깅(2단계)은 tagger.py가 따로 맡는다. 두 단계를 잇는 것은 app.py의 process_table().
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timezone

from pydantic import ValidationError

from .config import Settings
from .llm_client import LLMClient, RunStopped
from .models import TABLE_TARGET, Keyword, KeywordHit, LLMDecision, TableMeta, TableResult
from .parser import parse_decision
from .postprocess import finalize, merge_decisions
from .preprocess import KeywordMatcher, build_table_payload, chunk_table, drop_unloaded_columns, format_hints
from .prompt import RETRY_SUFFIX, build_system_prompt, build_user_prompt

log = logging.getLogger(__name__)


class SensitiveTableClassifier:
    def __init__(self, keywords: list[Keyword], settings: Settings, client: LLMClient | None):
        self.keywords = keywords
        self.s = settings
        self.client = client
        self.system_prompt = build_system_prompt()  # 전 테이블 공통

    # ------------------------------------------------------------------
    def _prepare(self, table: TableMeta):
        # sys_cd가 "*"(전체 적용)이거나 이 테이블의 시스템과 같은 키워드만 사용
        kws = [k for k in self.keywords if k.sys_cd in ("*", table.sys_cd)]
        kw_index = {k.keyword_id: k for k in kws}
        hits = KeywordMatcher(kws).find_hits(table)
        prompts = []
        chunks = chunk_table(table, self.s.max_columns_per_call)
        for n, ch in enumerate(chunks, 1):
            names = {c.column_name for c in ch.columns}
            ch_hits = [h for h in hits if h.target == TABLE_TARGET or h.target in names]
            payload = build_table_payload(ch)
            user = build_user_prompt(table.sys_cd, kws, payload,
                                     format_hints(ch_hits, kw_index), n, len(chunks))
            prompts.append((ch, ch_hits, user))
        return kw_index, hits, prompts

    # ------------------------------------------------------------------
    def _call(self, user: str, context: dict) -> tuple[LLMDecision, int]:
        prompt, last_err = user, None
        for attempt in range(self.s.max_retries + 1):
            raw = self.client.complete(self.system_prompt, prompt, context)
            try:
                return parse_decision(raw), attempt
            except (ValueError, ValidationError) as e:
                last_err = str(e).replace("\n", " ")[:400]
                log.warning("파싱 실패(%d회차): %s", attempt + 1, last_err)
                prompt = user + RETRY_SUFFIX.format(error=last_err)
        raise ValueError(f"재시도 후에도 응답 파싱 실패: {last_err}")

    def classify(self, table: TableMeta) -> TableResult:
        """민감 여부만 판정한다. 고위험 유형 태그는 붙이지 않는다(tagger.py)."""
        t0 = time.time()
        meta = {"provider": self.s.provider, "model": self.s.model,
                "prompt_version": self.s.prompt_version,
                "processed_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        hits: list[KeywordHit] = []
        table, dropped = drop_unloaded_columns(table)       # 잠금 N + 대표 값 없는 컬럼은 판단 대상에서 뺀다
        if dropped:
            meta["dropped_columns"] = dropped
        if not table.columns:                                # 판단할 컬럼이 하나도 없으면 LLM을 부르지 않는다
            return TableResult(table_id=table.table_id, sys_cd=table.sys_cd,
                               schema_name=table.schema_name, table_name=table.table_name, table_kor_name=table.table_kor_name,
                               decision="non-sensitive",
                               decision_reason="모든 컬럼에 대표 값이 없어(데이터 미적재) 판단할 컬럼이 없습니다.",
                               confidence=1.0, meta=meta)
        try:
            kw_index, hits, prompts = self._prepare(table)
            decisions, retries = [], 0
            for ch, ch_hits, user in prompts:
                d, r = self._call(user, {"table": ch, "hits": ch_hits, "kw_index": kw_index})
                decisions.append(d)
                retries += r
            meta.update(chunks=len(prompts), retries=retries,
                        latency_ms=int((time.time() - t0) * 1000))
            return finalize(table, merge_decisions(decisions), kw_index, hits, self.s, meta)
        except RunStopped:      # 실행 중단: 오류 결과로 만들지 않고 그대로 올린다 (이 테이블은 결과에서 빠짐)
            raise
        except Exception as e:  # 한 테이블 실패가 전체 배치를 멈추지 않도록
            log.exception("판단 실패: %s", table.table_id)
            meta["latency_ms"] = int((time.time() - t0) * 1000)
            return TableResult(table_id=table.table_id, sys_cd=table.sys_cd,
                               schema_name=table.schema_name, table_name=table.table_name, table_kor_name=table.table_kor_name,
                               decision="error", needs_review=True,
                               review_reason=["처리 오류"], prefilter_hit_count=len(hits),
                               meta=meta, error=f"{type(e).__name__}: {e}")