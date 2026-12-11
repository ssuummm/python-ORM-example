"""LLM 클라이언트.

- openai    : OpenAI 호환 /chat/completions (사내 LLM Gateway, vLLM, Azure 프록시 등)
- anthropic : Anthropic Messages API
- mock      : 규칙 기반 가짜 응답. LLM 없이 파이프라인을 점검하기 위한 용도이며 판단 품질과 무관
"""
from __future__ import annotations

import json
import threading
import time
from abc import ABC, abstractmethod
from collections import defaultdict
from typing import Any

import requests

from .config import Settings
from .models import TABLE_TARGET


class LLMError(RuntimeError):
    pass


class LLMTimeout(LLMError):
    """재시도 후에도 응답 시간 초과(또는 게이트웨이 504)로 끝난 LLM 호출."""


class RunStopped(Exception):
    """실행 중단 신호: 사용자가 중지를 눌렀거나 LLM 시간 초과가 연속으로 일어났다.

    분류기·태거는 이 예외를 일반 오류처럼 삼키지 않고 그대로 올려 보낸다(그 테이블은 결과에서 빠진다).
    """


TIMEOUT_STATUS = (504,)              # 이 HTTP 응답도 시간 초과로 본다 (504 Gateway Timeout)


class RunGuard:
    """LLM 호출 직전에 중단 여부를 확인하고, 시간 초과로 끝난 테이블이 연속으로 나오면 실행을 멈춘다.

    - stop_event가 설정되면(중지 버튼 또는 시간 초과 연속) 새 LLM 요청을 보내지 않는다.
    - 테이블 max_timeouts개가 연속으로 시간 초과 오류로 끝나면 stop_event를 설정해 실행 전체를 멈춘다.
      (테이블 1개 = 1회. 시간 초과가 아닌 결과로 끝난 테이블이 나오면 0으로 돌아간다. → app.run()이 record_table 호출)
    """

    def __init__(self, stop_event: threading.Event | None = None, max_timeouts: int = 7):
        self.stop_event = stop_event or threading.Event()
        self.max_timeouts = max_timeouts
        self.consecutive_timeouts = 0
        self.reason = ""                              # 멈춘 이유 (로그·화면 표시용)
        self._lock = threading.Lock()

    def check(self) -> None:
        if self.stop_event.is_set():
            raise RunStopped(self.reason or "사용자 중지")

    def sleep(self, seconds: float) -> None:
        """재시도 대기. 기다리는 중에 중단되면 바로 RunStopped."""
        if self.stop_event.wait(seconds):
            raise RunStopped(self.reason or "사용자 중지")

    def record_table(self, timed_out: bool) -> None:
        """테이블 1개가 끝날 때마다 호출: 시간 초과로 끝났으면 +1, 아니면 0으로."""
        with self._lock:
            self.consecutive_timeouts = self.consecutive_timeouts + 1 if timed_out else 0
            if self.consecutive_timeouts >= self.max_timeouts and not self.stop_event.is_set():
                self.reason = f"LLM 시간 초과로 끝난 테이블 {self.consecutive_timeouts}개 연속"
                self.stop_event.set()


class LLMClient(ABC):
    name = "base"

    def __init__(self, settings: Settings):
        self.s = settings
        self.guard: RunGuard | None = None           # app.run()이 연결한다. 없으면 중단·시간 초과 확인을 하지 않음

    @abstractmethod
    def complete(self, system: str, user: str, context: dict[str, Any] | None = None) -> str: ...

    def _post(self, url: str, headers: dict, body: dict) -> dict:
        last, timed_out = None, False
        guard = self.guard
        for attempt in range(3):  # 네트워크/5xx/429 재시도
            if guard:
                guard.check()                         # 중지됐으면 새 요청을 보내지 않는다
            try:
                r = requests.post(url, headers=headers, json=body, timeout=self.s.timeout_sec)
            except requests.Timeout as e:             # 응답 시간 초과
                last, timed_out = f"시간 초과: {e}", True
            except requests.RequestException as e:    # 연결 오류 등
                last, timed_out = str(e), False
            else:
                if r.status_code in (429, 500, 502, 503, 504):
                    last, timed_out = f"HTTP {r.status_code}: {r.text[:200]}", r.status_code in TIMEOUT_STATUS
                elif r.status_code >= 400:
                    raise LLMError(f"HTTP {r.status_code}: {r.text[:500]}")
                else:
                    return r.json()
            if guard:
                guard.sleep(2 ** attempt)             # 기다리는 중에 중지되면 바로 멈춘다
            else:
                time.sleep(2 ** attempt)
        if timed_out:                                 # 마지막 시도가 시간 초과(또는 504)로 끝남
            raise LLMTimeout(f"LLM 호출 시간 초과: {last}")
        raise LLMError(f"LLM 호출 실패: {last}")


class OpenAICompatibleClient(LLMClient):
    name = "openai"

    def complete(self, system, user, context=None):
        if not (self.s.base_url and self.s.model):
            raise LLMError("LLM_BASE_URL, LLM_MODEL 환경변수를 설정하세요.")
        body = {
            "model": self.s.model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "temperature": self.s.temperature,
            "max_tokens": self.s.max_tokens,
        }
        if self.s.json_mode:
            body["response_format"] = {"type": "json_object"}
        if self.s.reasoning_effort:
            body["reasoning_effort"] = self.s.reasoning_effort   # UI에서 고른 추론 정도 (low/high/xhigh)
        headers = {"Content-Type": "application/json"}
        if self.s.api_key:
            headers["Authorization"] = f"Bearer {self.s.api_key}"
        data = self._post(self.s.base_url.rstrip("/") + "/chat/completions", headers, body)
        try:
            return data["choices"][0]["message"]["content"]
        except (KeyError, IndexError) as e:
            raise LLMError(f"예상치 못한 응답 형식: {json.dumps(data)[:300]}") from e


class AnthropicClient(LLMClient):
    name = "anthropic"

    def complete(self, system, user, context=None):
        if not (self.s.api_key and self.s.model):
            raise LLMError("LLM_API_KEY, LLM_MODEL 환경변수를 설정하세요.")
        base = (self.s.base_url or "https://api.anthropic.com").rstrip("/")
        body = {
            "model": self.s.model,
            "max_tokens": self.s.max_tokens,
            "temperature": self.s.temperature,
            # 전사 키워드가 들어간 시스템 프롬프트는 모든 테이블에서 동일 → 캐싱
            "system": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            "messages": [{"role": "user", "content": user}],
        }
        headers = {"x-api-key": self.s.api_key, "anthropic-version": "2023-06-01",
                   "content-type": "application/json"}
        data = self._post(base + "/v1/messages", headers, body)
        try:
            return "".join(b.get("text", "") for b in data["content"] if b.get("type") == "text")
        except (KeyError, TypeError) as e:
            raise LLMError(f"예상치 못한 응답 형식: {json.dumps(data)[:300]}") from e


class MockClient(LLMClient):
    """사전 매칭 결과를 그대로 민감 판정으로 돌려주는 가짜 LLM (오프라인 테스트용)."""
    name = "mock"

    def complete(self, system, user, context=None):
        if self.guard:
            self.guard.check()
        ctx = context or {}
        if ctx.get("task") == "tag":    # 태그 LLM 자리: 오프라인 테스트용 고정 응답
            return json.dumps({"high_risk_tags": []}, ensure_ascii=False)
        groups = defaultdict(list)
        for h in ctx.get("hits", []):
            if h.target != TABLE_TARGET:
                groups[h.target].append(h)
        items = []
        for col, hs in groups.items():
            fields = sorted({h.field for h in hs})
            strong = any(f in ("column_desc", "std_term") for f in fields)
            items.append({
                "type": "column", "column_name": col,
                "matched_keyword_ids": sorted({h.keyword_id for h in hs}),
                "evidence": fields,
                "reason": "[MOCK] 규칙 기반 키워드 매칭 결과",
                "confidence": 0.85 if strong else 0.6,
            })
        return json.dumps({
            "decision": "sensitive" if items else "non-sensitive",
            "sensitive_data": items,
            "non_sensitive_candidates": [],
            "decision_reason": "[MOCK] 실제 LLM 판단이 아닌 사전 매칭 결과입니다.",
            "confidence": 0.75 if items else 0.6,
            "needs_review": False,
            "review_reason": "",
        }, ensure_ascii=False)


def create_client(settings: Settings) -> LLMClient:
    clients = {"openai": OpenAICompatibleClient, "anthropic": AnthropicClient, "mock": MockClient}
    if settings.provider not in clients:
        raise ValueError(f"알 수 없는 provider: {settings.provider} ({', '.join(clients)})")
    return clients[settings.provider](settings)
