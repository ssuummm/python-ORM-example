"""2단계 고위험 유형 태깅: 민감 테이블의 고위험 유형(태그) 매핑.

- 국가핵심기술 탐지 X (기본): 판정 근거(민감 컬럼·행 조건·매칭 키워드·판정 이유)를 LLM에 한 번 더 보내
  어떤 고위험 유형에 해당하는지 고른다. 유형은 여러 개 고를 수 있다. → HighRiskTagger
- 국가핵심기술 탐지 O: LLM 없이, 매칭된 국가핵심기술 키워드의 L1을 그대로 태그로 쓴다. → tag_core_tech()
  (국가핵심기술 키워드 없이 일반 키워드로만 민감이 된 테이블은 X와 같이 HighRiskTagger로 태깅 → app.py)
"""
from __future__ import annotations

import json
import logging
from itertools import chain

from pydantic import BaseModel, Field, ValidationError

from .config import Settings
from .llm_client import LLMClient, RunStopped
from .models import HighRiskTag, Keyword, TableMeta, TableResult
from .parser import extract_json
from .prompt import PROMPT_DIR

log = logging.getLogger(__name__)

TAG_PROMPT_FILE = PROMPT_DIR / "tag_prompt.md"

# 고위험 유형은 아래 5개로 고정한다. LLM 응답의 tag가 이 중 하나가 아니면 버린다.
# (유형을 바꿀 때는 이 목록과 tag_prompt.md의 '고위험 유형 정의'를 함께 고친다.)
TAG_NAMES = ("재무성과", "영업기밀", "사업계획", "기술노하우", "전략제품")
CORE_TECH_TAG_PREFIX = "국가핵심기술_"     # 국가핵심기술 분기의 태그 = 국가핵심기술_{L1}


class TagAnswer(BaseModel):
    """태그 LLM의 응답 형식."""
    high_risk_tags: list[HighRiskTag] = Field(default_factory=list)


def build_tag_input(table: TableMeta, result: TableResult, kw_index: dict[str, Keyword]) -> dict:
    """태그 LLM에 보낼 입력: 테이블 정보 + 민감 판정 근거."""
    column_desc = {c.column_name: c.column_desc for c in table.columns}
    findings = result.sensitive_data
    keyword_ids = {m.keyword_id for m in chain.from_iterable(f.matched_keywords for f in findings)}
    return {
        "table_name": table.table_name,
        "table_kor_name": table.table_kor_name,
        "table_desc": table.table_desc,
        "sensitive_columns": [
            {"name": f.column_name, "desc": column_desc.get(f.column_name, ""), "reason": f.reason}
            for f in findings if f.type == "column"
        ],
        "sensitive_row_conditions": [
            {"condition": f.row_condition, "column_desc": column_desc.get(f.column_name, ""), "reason": f.reason}
            for f in findings if f.type == "row_condition"
        ],
        "matched_keywords": [
            {"keyword": kw_index[k].keyword, "description": kw_index[k].description}
            for k in sorted(keyword_ids) if k in kw_index
        ],
        "decision_reason": result.decision_reason,
    }


class HighRiskTagger:
    def __init__(self, keywords: list[Keyword], settings: Settings, client: LLMClient):
        self.kw_index = {k.keyword_id: k for k in keywords}   # 매칭 키워드의 설명을 찾을 때 사용
        self.s = settings
        self.client = client
        self.system_prompt = TAG_PROMPT_FILE.read_text(encoding="utf-8")

    def tag_result(self, table: TableMeta, result: TableResult) -> TableResult:
        """민감 테이블의 결과에 고위험 유형 태그를 붙인다.

        태그가 없거나 LLM 호출이 실패해도 error로 만들지 않고 검토 필요(needs_review)로 둔다.
        """
        try:
            result.high_risk_tags = self.tag(table, result, self.kw_index)
            if not result.high_risk_tags:
                result.review_reason.append("고위험 유형 미매핑")
        except RunStopped:       # 실행 중단은 그대로 올린다
            raise
        except Exception as e:
            log.warning("태그 매핑 실패: %s (%s)", table.table_id, e)
            result.review_reason.append(f"고위험 유형 태그 매핑 실패: {e}")
        result.needs_review = bool(result.review_reason)
        return result

    def tag(self, table: TableMeta, result: TableResult, kw_index: dict[str, Keyword]) -> list[HighRiskTag]:
        """LLM으로 고위험 유형을 고르고, 정해진 유형명만 남겨 돌려준다. 실패하면 ValueError."""
        user = json.dumps(build_tag_input(table, result, kw_index), ensure_ascii=False, indent=1)
        answer, last_err = None, ""
        for attempt in range(self.s.max_retries + 1):          # 형식 오류 시 재요청
            raw = self.client.complete(self.system_prompt, user, {"task": "tag", "table": table})
            try:
                answer = TagAnswer.model_validate(extract_json(raw))
                break                                           # 성공하면 반복 종료
            except (ValueError, ValidationError) as e:
                last_err = str(e).replace("\n", " ")[:300]
                log.warning("태그 응답 파싱 실패(%d회차) %s: %s", attempt + 1, table.table_id, last_err)
        if answer is None:
            raise ValueError(f"태그 응답 파싱 실패: {last_err}")

        tags = {}
        for t in answer.high_risk_tags:
            if t.tag in TAG_NAMES and t.tag not in tags:   # 정해진 5개 유형만, 중복은 처음 것만
                tags[t.tag] = t
        return list(tags.values())


def tag_core_tech(result: TableResult) -> TableResult:
    """국가핵심기술 분기의 고위험 태그 (규칙 기반, LLM 호출 없음).

    민감 판정에서 매칭된 키워드 중 국가핵심기술 키워드(keywords_core_tech.txt)의 L1을 태그로 붙인다.
    예) 매칭 키워드 HBM3E (L1=반도체) → 국가핵심기술_반도체
    일반 키워드(keywords.txt의 sys_cd="*")는 L1이 없어 태그를 만들지 않는다.
    태그가 하나도 안 붙으면(일반 키워드로만 민감) high_risk_tags가 빈 목록으로 남는다 → app.py가 LLM 태깅을 이어서 한다.
    """
    keywords_by_tag: dict[str, list[str]] = {}
    for finding in result.sensitive_data:
        for m in finding.matched_keywords:
            if m.levels and m.levels[0]:
                kws = keywords_by_tag.setdefault(CORE_TECH_TAG_PREFIX + m.levels[0], [])
                if m.keyword not in kws:
                    kws.append(m.keyword)
    result.high_risk_tags = [HighRiskTag(tag=tag, reason="매칭 키워드: " + ", ".join(kws))
                             for tag, kws in keywords_by_tag.items()]
    return result
