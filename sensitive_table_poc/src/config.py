"""실행 설정.

값이 정해지는 순서 (뒤로 갈수록 우선):
  1) class Settings의 기본값
  2) .env 파일 (LLM_BASE_URL, LLM_API_KEY 등 연결 정보. 같은 이름의 PC 환경변수보다 .env가 우선)
  3) UI에서 고른 값 (모델, 추론 정도)
"""
from __future__ import annotations

import os
from dataclasses import dataclass, fields
from pathlib import Path

from dotenv import load_dotenv

ENV_FILE = Path(__file__).resolve().parent.parent / ".env"   # sensitive_table_poc/.env


@dataclass
class Settings:
    # --- LLM 연결 ---
    provider: str = "openai"        # openai (사내 OpenAI 호환 Gateway)
    base_url: str = ""              # openai: 사내 LLM Gateway(OpenAI 호환) 주소. 예: https://llm-gw.internal/v1
    api_key: str = ""
    model: str = ""
    temperature: float = 0.0        # 분류 작업은 재현성을 위해 0 고정 권장
    max_tokens: int = 4096
    timeout_sec: int = 120
    json_mode: bool = True          # OpenAI 호환 response_format=json_object 사용 여부 (게이트웨이 미지원 시 false)
    reasoning_effort: str = "high"
    max_retries: int = 2            # 파싱/검증 실패 시 재요청 횟수

    # --- 입력 구성 ---
    max_columns_per_call: int = 60  # 컬럼이 많은 테이블은 분할 호출

    # --- 후처리 ---
    review_confidence_threshold: float = 0.7  # 이 값 미만이면 needs_review=true

    prompt_version: str = "v0.1"


# .env(또는 환경변수)에 반드시 있어야 하는 값. 하나라도 없으면 실행하지 않는다.
REQUIRED_ENV = ("LLM_BASE_URL", "LLM_API_KEY")

# 환경변수(.env) 이름 → Settings 항목. 설정된 항목만 덮어쓴다.
ENV_VARS = {
    "LLM_PROVIDER": "provider",
    "LLM_BASE_URL": "base_url",
    "LLM_API_KEY": "api_key",
    "LLM_MODEL": "model",
    "LLM_TEMPERATURE": "temperature",
    "LLM_MAX_TOKENS": "max_tokens",
    "LLM_TIMEOUT_SEC": "timeout_sec",
    "LLM_JSON_MODE": "json_mode",
}


def load_settings(**overrides) -> Settings:
    """기본값(Settings) → .env·환경변수 → UI 선택값(overrides) 순서로 덮어쓴 설정을 돌려준다."""
    load_dotenv(ENV_FILE, override=True)               # .env 값이 PC 환경변수보다 우선 (빈 환경변수가 .env를 가리지 않도록)
    missing = [name for name in REQUIRED_ENV if not (os.getenv(name) or "").strip()]
    if missing:
        raise ValueError(f"{ENV_FILE.name} 파일에 {', '.join(missing)} 값이 없습니다. "
                         f".env.example을 참고해 {ENV_FILE} 파일을 작성해 주세요.")
    s = Settings()
    for env_name, field_name in ENV_VARS.items():
        raw = os.getenv(env_name)
        if raw is None or raw.strip() == "":
            continue                                   # 값이 없으면 클래스 기본값 유지
        default = getattr(s, field_name)
        if isinstance(default, bool):
            value = raw.strip().lower() in ("1", "true", "yes", "y")
        else:
            value = type(default)(raw.strip())         # int·float·str 기본값의 타입으로 변환
        setattr(s, field_name, value)

    valid = {f.name for f in fields(Settings)}
    for k, v in overrides.items():                     # UI에서 고른 값이 마지막으로 우선
        if v is not None and k in valid:
            setattr(s, k, v)
    return s
