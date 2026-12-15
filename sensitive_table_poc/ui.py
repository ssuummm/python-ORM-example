"""로컬 실행용 Gradio UI: 0 분석 설정 → 1 키워드 관리 → 2 프롬프트 편집 → 3 실행 · 결과.

python app.py 를 실행하면 브라우저에 http://127.0.0.1:7860 이 열린다.
파이프라인 자체는 app.run()을 그대로 호출하고, 이 파일은 화면과 파일 저장만 맡는다.
"""
from __future__ import annotations

import difflib
import html
import importlib.util
import logging
import shutil
import threading
import time
import warnings
from collections import Counter, deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import gradio as gr
import pandas as pd

import app
from src.config import load_settings
from src.loader import count_tables, load_table_info, read_txt
from src.prompt import PROMPT_DIR

# 키워드 표는 편집 가능한 표에 행 색(Styler)을 넘긴다. Gradio가 경고를 띄우지만 색은 정상 표시되므로 이 경고만 숨긴다.
warnings.filterwarnings("ignore", message="Cannot display Styler object in interactive mode")

KEYWORDS_FILE = app.KEYWORDS_FILE
PROMPT_FILES = {"system": PROMPT_DIR / "system_prompt.md", "tag": PROMPT_DIR / "tag_prompt.md"}
PROMPT_TITLES = {"system": "민감 판정 프롬프트", "tag": "고위험 태그 프롬프트"}
MODELS = ["HCP-Big-Latest", "HCP-LLM-Latest", "HCP-Medium-Latest", "HCP-Small-Latest"]   # 첫 번째가 기본값
REASONING_EFFORTS = ["low", "high", "xhigh", "max"]
DEFAULT_EFFORT = "high"
TAG_COLORS = {"재무성과": "#d8434b", "영업기밀": "#e98b3a", "사업계획": "#2f5bea",
              "기술노하우": "#7a5af0", "전략제품": "#1f9d6b"}
EXTRA_TAG_COLORS = ["#0e7490", "#b45309", "#9d174d", "#4d7c0f", "#6d28d9", "#be123c", "#0369a1", "#a16207"]   # 국가핵심기술_{L1} 태그용
# STEP 0 국가핵심기술 탐지 선택지: (화면 글자, 값). 글자의 첫 줄은 굵게, 둘째 줄은 설명으로 보인다
CORE_TECH_CHOICES = [("O  탐지함\n국가핵심기술에 해당하는 제품 정보가 포함된 테이블을 선별하여 민감 판정 및 고위험 유형 태깅을 진행합니다", "O"),
                     ("X  탐지 안 함\n모든 테이블에 대해 민감 판정 및 고위험 유형 태깅을 진행합니다", "X")]

# 화면 전체에서 쓰는 글꼴 하나 (표·로그·편집기 포함). 앞에서부터 설치된 글꼴을 쓴다.
FONTS = ["Noto Sans KR", "Malgun Gothic", "Apple SD Gothic Neo", "sans-serif"]
FONT_CSS = ", ".join(f'"{f}"' if " " in f else f for f in FONTS)

CSS = """
.gradio-container{max-width:none!important;padding-left:32px!important;padding-right:32px!important}   /* 화면 너비에 맞춰 늘어남 */
/* 글꼴 통일: Gradio 기본 글꼴(IBM Plex 등)·고정폭 글꼴 대신 FONTS 하나만 쓴다 */
.gradio-container, .gradio-container *:not(svg):not(path), .cm-editor, .cm-content{font-family:__FONT__!important}
/* 상단 탭 = 진행 단계 */
/* 상단 단계 표시: 화면 너비를 4등분한 STEP 0 → 1 → 2 → 3 */
#steps > .tab-wrapper{border-bottom:none!important;height:auto!important;margin:4px 0 18px;padding:0}
#steps > .tab-wrapper > [role=tablist]{display:flex;gap:14px;width:100%;height:auto}
#steps > .tab-wrapper [role=tab]{flex:1;display:flex;flex-direction:column;align-items:flex-start;gap:2px;height:auto!important;
  padding:10px 4px 18px!important;margin:0!important;border:none!important;border-top:3px solid #dfe3ea!important;
  border-radius:0!important;background:transparent!important;color:#8a93a5!important;font-size:15px;font-weight:700;text-align:left}
#steps > .tab-wrapper [role=tab]::before{font-size:11px;font-weight:700;letter-spacing:.06em;color:#a3abb9}
#steps > .tab-wrapper [role=tab]::after{display:none!important}
#steps > .tab-wrapper [role=tab][data-tab-id=setup]::before{content:"STEP 0"}
#steps > .tab-wrapper [role=tab][data-tab-id=keyword]::before{content:"STEP 1"}
#steps > .tab-wrapper [role=tab][data-tab-id=prompt]::before{content:"STEP 2"}
#steps > .tab-wrapper [role=tab][data-tab-id=run]::before{content:"STEP 3"}
#steps > .tab-wrapper [role=tab]:hover{color:#4b5565!important;border-top-color:#c3c9d6!important}
#steps > .tab-wrapper [role=tab][aria-selected=true]{color:#1b2333!important;border-top-color:#4f46e5!important}
#steps > .tab-wrapper [role=tab][aria-selected=true]::before{color:#4f46e5}
/* 요약 카드 */
.cards{display:flex;gap:12px}
.card{flex:1;background:#fff;border:1px solid #e3e7ef;border-radius:10px;padding:12px 14px}
.card .l{color:#5b6577;font-size:12px}.card .v{font-size:24px;font-weight:800}.card .s{color:#8a93a5;font-size:11px}
.card.amb{border-left:4px solid #c98111}
/* 하단 고정 작업 바 */
.actionbar{position:sticky;bottom:0;z-index:20;background:#fff;border:1px solid #e3e7ef;border-radius:10px;
           padding:8px 12px;box-shadow:0 4px 14px rgba(20,30,60,.10);align-items:center}
/* 결과 KPI 카드 버튼 */
.kpi button, button.kpi{white-space:pre-line;text-align:left;justify-content:flex-start;font-size:13px;line-height:1.4;
        min-height:64px;font-size:14px;border-radius:10px;background:#fff;color:#1b2333;border:1px solid #e3e7ef}
button.kpi::first-line{color:#5b6577}
button.kpi-red{border-left:4px solid #d8434b} button.kpi-grn{border-left:4px solid #1f9d6b}
button.kpi-amb{border-left:4px solid #c98111} button.kpi-gry{border-left:4px solid #6b7280}
button.kpi.primary{box-shadow:0 0 0 2px #2f5bea;background:#e9efff;color:#1b2333}
.muted{color:#8a93a5;font-size:12px}
.badge{display:inline-block;padding:2px 8px;border-radius:10px;font-size:11px;font-weight:700}
/* 공통 정리 */
.apptitle{font-size:24px;font-weight:800;color:#1b2333;padding:8px 0 4px;letter-spacing:-.01em}
/* 프롬프트 목차: 박스 없이 왼쪽 선 하나로 된 목록 */
.outline{background:transparent!important;border:none!important;padding:4px 0!important}
.outline .wrap{flex-direction:column!important;gap:0!important}
.outline label{background:transparent!important;border:none!important;box-shadow:none!important;border-radius:0!important;
  border-left:2px solid #e6e9f0!important;padding:7px 12px!important;margin:0!important;color:#5b6577;font-size:13px;width:100%}
.outline label:hover{color:#1b2333;background:#f1f3f8!important}
.outline label input{display:none!important}
.outline label.selected{border-left:2px solid #4f46e5!important;color:#4338ca!important;font-weight:700;background:#eef0ff!important}
.outline label.selected span{color:#4338ca!important}
/* 세그먼트 버튼 (편집/변경 비교, 추론 정도) */
.seg .wrap{display:inline-flex!important;gap:0!important;border:1px solid #dfe3ea;border-radius:8px;overflow:hidden;background:#fff;flex-wrap:nowrap!important}
.seg label{border:none!important;border-radius:0!important;box-shadow:none!important;background:#fff!important;margin:0!important;padding:3px 10px!important;min-height:0!important;
  border-right:1px solid #dfe3ea!important;color:#5b6577}
.seg label:last-child{border-right:none!important}
.seg label input{display:none!important}
.seg label.selected{background:#eef0ff!important;color:#4338ca!important;font-weight:700}
.seg label.selected span{color:#4338ca!important}
/* 칩 버튼 (시스템, 스키마) */
.chips .wrap{gap:5px!important}
.chips label{border:1px solid #dfe3ea!important;border-radius:999px!important;box-shadow:none!important;background:#fff!important;padding:2px 10px!important;min-height:0!important;color:#5b6577}
.chips label input{display:none!important}
.chips label.selected{background:#4f46e5!important;border-color:#4f46e5!important}
.chips label.selected span{color:#fff!important;font-weight:700}
/* 칩·세그먼트 버튼 글자: 본문보다 한 단계 작게 */
.chips label span, .seg label span{font-size:12.5px!important;line-height:1.5!important}
.chips label, .seg label{gap:0!important;justify-content:center}
.chips label span, .seg label span{margin:0!important;padding:0!important}

button.secondary{border:1px solid #dfe3ea!important;background:#fff!important}
button.secondary:hover{background:#f3f5fa!important}
[role=gridcell], [role=gridcell] *, th, th *{font-size:13px!important}
th{background:#f7f8fb!important;color:#4b5565!important}
/* 키워드 표: '행 추가'를 표 머리줄(복사·확대 아이콘 왼쪽)에 겹쳐 둔다 */
.kw-tablebar{justify-content:flex-end;margin-bottom:-44px;padding-right:72px;position:relative;z-index:5;
  background:transparent!important;border:none!important;pointer-events:none}
.kw-tablebar button{pointer-events:auto}
.section-title{font-size:20px;font-weight:800;color:#1b2333;padding:4px 2px}
#close-detail{align-self:flex-end}
/* STEP 0: 스키마 선택 (제목 / 안내 문구 ······ 전체 선택 / 칩) */
.schemagroup{gap:6px!important;padding:0 14px 0 15px!important}   /* 간격을 좁게, 좌우는 카드 제목과 맞춤 */
.schemagroup .html-container{padding:0!important}
.fieldlabel{display:block;font-size:14px;font-weight:700;color:#1b2333;line-height:20px}
.schemabar{align-items:center!important;justify-content:space-between!important;flex-wrap:nowrap!important;
  gap:12px!important;margin:0 0 4px!important;padding:0!important;min-height:0!important}
.schemabar > *{flex:0 0 auto!important;min-width:0!important;width:auto!important}
.schemabar > *:first-child{flex:1 1 auto!important}         /* 안내 문구가 남는 폭을 차지 → 버튼은 오른쪽 끝 */
.schemanote{font-size:12.5px;color:#8a93a5}
.schemanote.warn{color:#c98111}                             /* 아무것도 고르지 않았을 때 */
.schemagroup .chips{padding:0!important}
.minichip{flex:0 0 auto!important;min-width:0!important;width:auto!important;height:24px!important;padding:0 10px!important;
  font-size:12px!important;font-weight:600!important;border-radius:999px!important;border:1px solid #d5dae3!important;
  background:#fff!important;color:#4b5565!important;box-shadow:none!important;line-height:22px!important}
.minichip:hover{border-color:#4f46e5!important;color:#4338ca!important}
/* STEP 0: 설정 카드 */
.setcard{background:#fff;border:1px solid #e3e7ef;border-radius:12px;padding:18px 20px!important}
.sethead{font-size:15px;font-weight:800;color:#1b2333;margin-bottom:2px}
.sethead .n{display:inline-block;width:20px;height:20px;border-radius:50%;background:#eef0ff;color:#4338ca;
  font-size:12px;text-align:center;line-height:20px;margin-right:6px}
.setsub{color:#8a93a5;font-size:12px;margin-bottom:10px}
/* STEP 0: 국가핵심기술 O/X 선택 카드 (gr.Radio에 CSS만 입힌 것) */
.choice .wrap{display:grid!important;grid-template-columns:1fr 1fr;gap:12px!important}
.choice label{align-items:flex-start!important;padding:14px 16px!important;border:1.5px solid #dfe3ea!important;
  border-radius:10px!important;background:#fff!important;box-shadow:none!important;min-height:74px}
.choice label span{white-space:pre-line;font-size:12.5px!important;color:#6b7486;line-height:1.55!important}
.choice label span::first-line{font-size:15px;font-weight:800;color:#1b2333}
.choice label.selected{border-color:#4f46e5!important;background:#f5f5ff!important}
/* STEP 0 설정 요약 · STEP 3 실행 설정 카드 */
.summary, .runcfg{background:#fff;border:1px solid #e3e7ef;border-radius:12px;padding:18px 20px}
.runcfg{padding:14px 16px}
.summary h4, .runcfg h4{margin:0 0 12px;font-size:15px}
.kv{display:grid;grid-template-columns:96px 1fr;gap:9px 10px;font-size:13px}
.kv .k{color:#8a93a5}
.kv .v{color:#1b2333;font-weight:600}
.flow{display:flex;gap:6px;align-items:center;flex-wrap:wrap;margin-top:6px}
.flow span.s{background:#f1f3f8;border-radius:6px;padding:4px 8px;font-size:12px;font-weight:700;color:#4b5565}
.flow span.s.on{background:#eef0ff;color:#4338ca}
.flow i{color:#a3abb9;font-style:normal}
.otag{display:inline-block;padding:1px 8px;border-radius:10px;font-size:11.5px;font-weight:800}
.otag.o{background:#eef0ff;color:#4338ca}.otag.x{background:#eef0f3;color:#6b7280}.otag.none{background:#fdf3e1;color:#c98111}
/* 실행 로그 */
#log textarea{font-size:12px!important;line-height:1.6!important;background:#fafbfd!important}
"""


THEME = gr.themes.Soft(primary_hue="indigo", neutral_hue="slate", radius_size="md",
                       font=[gr.themes.Font(f) for f in FONTS]).set(
    body_background_fill="#f6f7fb",
    block_shadow="none", block_border_color="#e6e9f0", block_radius="12px",
    block_label_background_fill="transparent", block_label_text_color="#6b7486",
    block_label_text_weight="600", block_label_text_size="13px", block_label_padding="0 0 4px 0",
    block_title_background_fill="transparent", block_title_text_color="#6b7486",
    block_title_text_weight="600", block_title_padding="0 0 4px 0",
    button_primary_shadow="none", button_primary_shadow_hover="none", button_secondary_shadow="none",
    button_secondary_shadow_hover="none",
    button_secondary_background_fill="#ffffff", button_secondary_background_fill_hover="#f3f5fa",
    button_secondary_border_color="#dfe3ea", input_shadow="none", checkbox_label_shadow="none",
)


def now() -> str:
    return datetime.now().strftime("%m%d_%H%M%S")


def backup(path) -> None:
    """저장 전에 원본을 backup/ 폴더에 복사해 둔다."""
    if path.exists():
        folder = path.parent / "backup"
        folder.mkdir(exist_ok=True)
        shutil.copy2(path, folder / f"{path.stem}_{now()}{path.suffix}")


def cards_html(items) -> str:
    """[(제목, 값, 설명, 강조여부)] → 요약 카드 HTML."""
    return '<div class="cards">' + "".join(
        f'<div class="card{" amb" if hl else ""}"><div class="l">{t}</div><div class="v">{v}</div>'
        f'<div class="s">{s}</div></div>' for t, v, s, hl in items) + "</div>"


# =====================================================================
# 실행 상태 (실행은 백그라운드 스레드, 화면은 1초마다 이 값을 읽어 갱신)
# =====================================================================
class RunState:
    def __init__(self):
        self.running = False
        self.stage = "대기"
        self.total = 0
        self.counts = Counter()
        self.logs = deque(maxlen=300)
        self.started = 0.0
        self.result_path = None
        self.table_info = {}          # table_id → TableInfo (한글명 · 원천 · 잠금여부만, 화면 표시용)
        self.stop_event = threading.Event()
        self.core_tech = False
        self.stage_started = 0.0

    def reset(self, total: int, core_tech: bool = False):
        self.__init__()
        self.core_tech = core_tech               # 국가핵심기술 탐지 O이면 True (진행 단계에 '탐지'가 추가됨)
        self.running, self.total, self.started, self.stage = True, total, time.time(), "준비"
        self.stage_started = self.started

    def set_stage(self, name: str, total: int):    # app.run()이 단계가 바뀔 때 호출
        if name in ("국가핵심기술 탐지", "판정"):    # 테이블 수를 세는 단계는 진행 수를 0부터 다시 센다
            self.total, self.stage_started = total, time.time()
            self.counts["done"] = 0
        self.stage = name

    def add_detect(self, detection):           # 국가핵심기술 탐지가 테이블 1건 끝날 때마다 호출
        self.counts["done"] += 1
        self.counts["core_tech"] += detection.found

    def add(self, result):                     # 민감 판정이 테이블 1건 끝날 때마다 호출
        self.counts["done"] += 1
        self.counts[result.decision] += 1
        self.counts["needs_review"] += result.needs_review


STATE = RunState()


class UILogHandler(logging.Handler):
    """파이프라인 로그를 화면 로그 창으로 보낸다."""
    def emit(self, record):
        STATE.logs.append(self.format(record))


# =====================================================================
# 1 키워드 관리 (일반 키워드 keywords.txt / 국가핵심기술 키워드 keywords_core_tech.txt)
#   - 두 파일은 열 구성만 다르고 편집 방식은 같다 → KeywordFile에 파일별 차이를 모아 두고 같은 함수로 처리
#   - full : 편집 중인 전체 표 (No 열로 행을 구분)
#   - orig : 마지막으로 저장된 표 (변경 여부 비교용)
#   - 화면 표 : full을 분류 버튼·검색어로 거른 것. 편집하면 No 기준으로 full에 합친다
# =====================================================================
@dataclass(frozen=True)
class KeywordFile:
    name: str                 # 화면에 보일 이름
    path: object              # 파일 경로
    cols: tuple               # 파일의 열 (저장 순서)
    keyword_col: str          # 키워드 열
    group_col: str            # 분류 버튼으로 거를 열
    group_label: str          # 분류 버튼 제목
    required: tuple           # 비어 있으면 저장할 수 없는 열
    unique: tuple             # 이 열 조합이 같은 행이 2개 이상이면 중복 (history '삭제' 제외)
    widths: tuple             # 표 열 폭 (No 포함, 합 100%)


GENERAL_KW = KeywordFile(
    name="일반 키워드", path=KEYWORDS_FILE,
    cols=("sys_cd", "keyword", "description", "equivalent_terms", "high_risk_tag", "source", "source_detail", "history"),
    keyword_col="keyword", group_col="sys_cd", group_label="시스템 (sys_cd)",
    required=("sys_cd", "keyword"), unique=("sys_cd", "keyword"),
    widths=("5%", "8%", "11%", "24%", "18%", "9%", "9%", "9%", "7%"))
CORE_KW = KeywordFile(
    name="국가핵심기술 키워드", path=app.CORE_TECH_KEYWORDS_FILE,
    cols=("L1", "L2", "L3", "L4", "L5_keyword", "equivalent_terms", "source", "source_detail", "history"),
    keyword_col="L5_keyword", group_col="L1", group_label="분류 (L1)",
    required=("L1", "L5_keyword"), unique=("L1", "L2", "L3", "L4", "L5_keyword"),
    widths=("5%", "9%", "9%", "9%", "9%", "14%", "19%", "9%", "10%", "7%"))
ROW_COLORS = {"신규": "#e6f6ef", "수정": "#fdf3e1"}


def go_tab_js(tab_id: str, condition: str = "() => true") -> str:
    """'다음' 버튼용 브라우저 코드: 조건이 맞으면 상단 단계 탭을 직접 눌러 바로 넘어간다.

    탭 전환을 서버 응답(gr.Tabs(selected=...))으로 하면 서버 왕복과 단계 탭 묶음 전체 갱신(큰 키워드 표 포함)
    때문에 느려진다. 탭은 브라우저에서 바로 바꾸고, 서버 함수는 입력 확인·경고만 한다(출력 없음).
    condition: 버튼 입력값을 받아 넘어가도 되는지 돌려주는 JS 함수
    """
    return f"""(...args) => {{
        if (({condition})(...args)) {{
            document.querySelector('#steps [role=tab][data-tab-id={tab_id}]')?.click();
        }}
        return args.length === 1 ? args[0] : args;
    }}"""


def read_keywords(kf: KeywordFile) -> pd.DataFrame:
    """키워드 파일을 화면용 표로 읽는다. 파일이 없으면 빈 표 (저장하면 새로 만들어진다)."""
    cols = list(kf.cols)
    if Path(kf.path).exists():
        df = read_txt(kf.path).fillna("").astype(str)
        df = df.rename(columns={c.lower(): c for c in cols})   # read_txt가 소문자로 바꾼 열 이름(l1 → L1)을 되돌린다
    else:
        df = pd.DataFrame(columns=cols)
    for c in cols:
        if c not in df:
            df[c] = ""
    df = df[cols]
    df.insert(0, "No", [str(i) for i in range(1, len(df) + 1)])
    return df


def clean(kf: KeywordFile, df: pd.DataFrame) -> pd.DataFrame:
    """앞뒤 공백 제거 + 완전히 빈 행(행 추가 후 비워 둔 행)은 버린다."""
    df = df[list(kf.cols)].fillna("").astype(str).apply(lambda col: col.str.strip())
    return df[(df != "").any(axis=1)]


def change_status(kf: KeywordFile, full: pd.DataFrame, orig: pd.DataFrame) -> pd.Series:
    """행마다 신규 / 수정 / 유지."""
    cols = list(kf.cols)
    o = orig.set_index("No")[cols]
    f = full.set_index("No")[cols]
    is_new = ~f.index.isin(o.index)
    common = f[~is_new]
    changed = (common != o.loc[common.index]).any(axis=1)
    status = pd.Series("유지", index=f.index)
    status[is_new] = "신규"
    status[changed[changed].index] = "수정"
    return status.values


def active_rows(kf: KeywordFile, full: pd.DataFrame) -> pd.DataFrame:
    """판정에 쓰이는 행: history가 '삭제'가 아니고 키워드가 있는 행."""
    return full[(full["history"] != "삭제") & (full[kf.keyword_col].str.strip() != "")]


def find_problems(kf: KeywordFile, full: pd.DataFrame) -> pd.DataFrame:
    """저장을 막는 문제를 칸 단위로 찾는다. (No, 열, 사유) 표를 돌려준다."""
    cols = list(kf.cols)
    df = full.copy()
    df[cols] = df[cols].apply(lambda col: col.str.strip())
    filled = df[(df[cols] != "").any(axis=1)]                 # 완전히 빈 행은 저장 시 버리므로 제외
    rows = []
    for col in kf.required:
        for no in filled.loc[filled[col] == "", "No"]:
            rows.append((no, col, f"{col} 비어 있음"))
    active = filled[(filled["history"] != "삭제") & (filled[kf.keyword_col] != "")]
    dup = active[active.duplicated(list(kf.unique), keep=False)]
    for row in dup.to_dict("records"):
        rows.append((row["No"], kf.keyword_col, f"'{row[kf.keyword_col]}' 중복 ({' · '.join(kf.unique[:-1])} 같음)"))
    return pd.DataFrame(rows, columns=["No", "col", "msg"])


def kw_view(kf: KeywordFile, full, orig, group_sel, query):
    """화면에 보여 줄 표(색 포함). 신규 행은 검색어와 무관하게 항상 보여 준다.
    변경 상태(신규/수정/유지)는 표에 열로 넣지 않고 행 색으로만 보여 준다."""
    cols = list(kf.cols)
    df = full.copy()
    status = pd.Series(change_status(kf, full, orig), index=df.index)
    if group_sel and group_sel != "전체":
        df = df[(df[kf.group_col] == group_sel) | (status == "신규")]
    if query:
        hit = df[cols].apply(lambda col: col.str.contains(query, case=False, regex=False)).any(axis=1)
        df = df[hit | (status[df.index] == "신규")]
    status = dict(zip(df["No"], status[df.index]))          # No → 변경 상태 (행 색칠용)
    df = df.reset_index(drop=True)

    problems = find_problems(kf, full)
    bad = problems.groupby(["No", "col"]).size().index     # 문제 있는 (No, 열) 목록

    def paint(row):
        base = ROW_COLORS.get(status[row["No"]], "")
        if row["history"] == "삭제":
            base = "#f3f4f6;color:#9aa1ad"
        return [("background-color:#fdecec;color:#d8434b;font-weight:700" if (row["No"], c) in bad
                 else f"background-color:{base}" if base else "") for c in row.index]

    return df.style.apply(paint, axis=1)


def group_name(kf: KeywordFile, value: str) -> str:
    return "공통(*)" if kf.group_col == "sys_cd" and value == "*" else value


def kw_summary(kf: KeywordFile, full, orig):
    """요약 카드(분류 / 적용 중 키워드 / 유사어 포함 매칭 단어 / 저장 안 된 변경) + 하단 바 문구 + 문제 목록."""
    active = active_rows(kf, full)
    terms = active["equivalent_terms"].str.split("|").explode().str.strip()
    words = len(active) + int((terms != "").sum())
    groups = sorted(g for g in active[kf.group_col].unique() if g)
    status = Counter(change_status(kf, full, orig))
    removed = len(set(orig["No"]) - set(full["No"]))
    n_change = status["신규"] + status["수정"] + removed
    names = " · ".join(group_name(kf, g) for g in groups[:5]) + (" …" if len(groups) > 5 else "")
    cards = cards_html([
        (kf.group_label, len(groups), names, False),
        ("적용 중 키워드", len(active), "history가 '삭제'인 행 제외", False),
        ("유사어 포함 매칭 단어", words, f"{kf.keyword_col} + equivalent_terms", False),
        ("저장 안 된 변경", n_change, f"신규 {status['신규']} · 수정 {status['수정']}", n_change > 0),
    ])
    bar = (f"<span class='badge' style='background:#fdf3e1;color:#c98111'>변경 {n_change}건</span> "
           f"신규 {status['신규']} · 수정 {status['수정']} — 저장하면 이전 파일은 data/backup/에 보관됩니다"
           if n_change else "<span class='muted'>저장 안 된 변경 없음</span>")
    problems = find_problems(kf, full)
    msg = ""
    if len(problems):
        msg = "⚠ **저장 전에 고쳐야 할 칸 " + str(len(problems)) + "개** (빨간 칸): " + \
              " · ".join(f"No {no} {m}" for no, m in problems[["No", "msg"]].head(6).itertuples(index=False))
    return cards, bar, msg


def group_choices(kf: KeywordFile, full):
    """분류 선택 버튼: '전체 (128)', '공통(*) (41)', 'GSCM (23)' …"""
    active = active_rows(kf, full)
    counts = active[kf.group_col].value_counts()
    return [(f"전체 ({len(active)})", "전체")] + [
        (f"{group_name(kf, g)} ({n})", g) for g, n in sorted(counts.items()) if g]


def keyword_editor(kf: KeywordFile, tabs) -> dict:
    """키워드 파일 1개의 편집 화면(요약 카드 · 검색 · 분류 버튼 · 표 · 하단 작업 바)과 이벤트를 만든다."""
    first = read_keywords(kf)
    full, orig = gr.State(first), gr.State(first)
    c0, b0, m0 = kw_summary(kf, first, first)
    cards = gr.HTML(c0)
    hint = "키워드 · 설명 · 유사어" if kf.group_col == "sys_cd" else "키워드 · 분류(L1~L4) · 유사어"
    query = gr.Textbox(placeholder=f"🔍 {hint} 검색", show_label=False, container=False)
    group = gr.Radio(group_choices(kf, first), value="전체", label=kf.group_label, elem_classes="chips")
    msg = gr.Markdown(m0)
    with gr.Row(elem_classes="kw-tablebar"):          # 표 머리줄의 복사·확대 아이콘 왼쪽에 겹쳐 놓는다
        add_btn = gr.Button("＋ 행 추가", size="sm", scale=0, min_width=90)
    table = gr.Dataframe(value=kw_view(kf, first, first, "전체", ""), interactive=True, wrap=True,
                         static_columns=[0], max_height=520, column_widths=list(kf.widths),   # 합 100% → 화면 너비에 맞춰 늘어남
                         label="셀을 눌러 편집 · 초록 = 신규, 노랑 = 수정, 회색 = history '삭제', 빨강 = 저장 전에 고칠 칸")
    with gr.Row(elem_classes="actionbar"):
        bar = gr.HTML(b0)
        revert_btn = gr.Button("↺ 원본으로 되돌리기", size="sm", scale=0, min_width=150)
        save_btn = gr.Button("💾 저장", size="sm", scale=0, min_width=80)
        next_btn = gr.Button("다음: 프롬프트 편집 →", variant="primary", size="sm", scale=0, min_width=160)

    def refresh(f, o, sel, q):
        """표·요약·분류 버튼을 한 번에 다시 그린다."""
        c, b, m = kw_summary(kf, f, o)
        values = [v for _, v in group_choices(kf, f)]
        sel = sel if sel in values else "전체"
        return f, kw_view(kf, f, o, sel, q), c, b, m, gr.Radio(choices=group_choices(kf, f), value=sel)

    def on_edit(edited: pd.DataFrame, f, o, sel, q):
        """화면 표를 고치면 No 기준으로 전체 표에 반영한다."""
        edited = edited.fillna("").astype(str)
        merged = f.set_index("No")
        merged.update(edited.set_index("No")[list(kf.cols)])
        return refresh(merged.reset_index(), o, sel, q)

    def add_row(f, o, sel, q):
        new_no = str(int(f["No"].astype(int).max() if len(f) else 0) + 1)
        row = {c: "" for c in kf.cols} | {"No": new_no, kf.group_col: "" if sel == "전체" else sel}
        f = pd.concat([f, pd.DataFrame([row])], ignore_index=True)
        gr.Info(f"No {new_no} 행을 추가했습니다. 표 아래쪽(초록색 행)에서 입력하세요.")
        return refresh(f, o, sel, q)

    def save(f, o, sel, q):
        if STATE.running:
            raise gr.Error("실행 중에는 저장할 수 없습니다. 실행이 끝난 뒤 저장해 주세요.")
        problems = find_problems(kf, f)
        if len(problems):
            raise gr.Error(f"빨간 칸 {len(problems)}개를 먼저 고쳐 주세요.")
        df = clean(kf, f)
        bad_sep = df[df["equivalent_terms"].str.contains(r"[/,]")]
        if len(bad_sep):
            gr.Warning("equivalent_terms에 '/' 또는 ','가 있습니다. 여러 표현은 '|'로 구분해야 합니다: "
                       + ", ".join(bad_sep[kf.keyword_col].head(5)))
        if df.reset_index(drop=True).equals(clean(kf, read_keywords(kf)).reset_index(drop=True)):
            gr.Info("변경된 내용이 없어 저장하지 않았습니다.")
            return refresh(f, o, sel, q) + (o,)
        if Path(kf.path).exists():
            backup(kf.path)
        df.to_csv(kf.path, sep="\t", index=False, encoding="utf-8-sig")
        gr.Info(f"{Path(kf.path).name} 저장 완료 ({len(df)}행, 이전 파일은 data/backup/에 보관)")
        saved = read_keywords(kf)
        return refresh(saved, saved, sel, q) + (saved,)

    def revert(sel, q):
        saved = read_keywords(kf)
        return refresh(saved, saved, sel, q) + (saved,)

    def to_prompt(f, o):
        n = sum(st != "유지" for st in change_status(kf, f, o)) + len(set(o["No"]) - set(f["No"]))
        if n:
            gr.Warning(f"{kf.name}에 저장하지 않은 변경 {n}건이 있습니다. 저장해야 실행에 반영됩니다.")

    outs = [full, table, cards, bar, msg, group]
    table.input(on_edit, [table, full, orig, group, query], outs, trigger_mode="always_last")
    group.change(refresh, [full, orig, group, query], outs)
    query.submit(refresh, [full, orig, group, query], outs)
    query.change(refresh, [full, orig, group, query], outs)
    add_btn.click(add_row, [full, orig, group, query], outs)
    save_btn.click(save, [full, orig, group, query], outs + [orig])
    revert_btn.click(revert, [group, query], outs + [orig])
    next_btn.click(to_prompt, [full, orig], None, js=go_tab_js("prompt"))   # 탭은 브라우저에서 바로 전환
    return {"group": group}


# =====================================================================
# 2 프롬프트 편집
#   - 목차: '# 제목' 줄로 구역을 나눈다. 구역을 고르면 그 구역만 편집창에 띄운다
#   - 변경 비교: 같은 편집 칸에서 저장본(또는 고른 이전 버전) 대비 바뀐 줄을 색으로 보여 준다
# =====================================================================
def read_prompt(key: str) -> str:
    return PROMPT_FILES[key].read_text(encoding="utf-8")


def split_sections(text: str) -> list[tuple[str, int, int]]:
    """[(제목, 시작 줄, 끝 줄)] — '# '로 시작하는 줄마다 새 구역."""
    lines = text.split("\n")
    starts = [i for i, ln in enumerate(lines) if ln.startswith("# ")]
    if not starts or starts[0] != 0:
        starts = [0] + starts
    ends = starts[1:] + [len(lines)]
    return [(lines[s][2:].strip() if lines[s].startswith("# ") else "(머리말)", s, e) for s, e in zip(starts, ends)]


def outline_choices(text: str):
    return [("전체 보기", -1)] + [(title, i) for i, (title, _, _) in enumerate(split_sections(text))]


def section_text(text: str, idx: int) -> str:
    if idx is None or idx < 0:
        return text
    secs = split_sections(text)
    if idx >= len(secs):
        return text
    _, s, e = secs[idx]
    return "\n".join(text.split("\n")[s:e])


def replace_section(text: str, idx: int, new_part: str) -> str:
    if idx is None or idx < 0:
        return new_part
    lines = text.split("\n")
    _, s, e = split_sections(text)[idx]
    return "\n".join(lines[:s] + new_part.split("\n") + lines[e:])


def diff_html(old: str, new: str, title: str) -> str:
    """바뀐 줄만(앞뒤 2줄 포함) 초록=추가, 빨강=삭제로 보여 준다."""
    rows = []
    for ln in difflib.unified_diff(old.split("\n"), new.split("\n"), lineterm="", n=2):
        if ln.startswith(("---", "+++")):
            continue
        t = html.escape(ln[1:]) or "&nbsp;"
        if ln.startswith("@@"):
            rows.append("<div style='color:#8a93a5;margin-top:8px'>⋯</div>")
        elif ln.startswith("+"):
            rows.append(f"<div style='background:#e3f6ec;color:#1f6b4b'>+ {t}</div>")
        elif ln.startswith("-"):
            rows.append(f"<div style='background:#fdecec;color:#b4323a;text-decoration:line-through'>- {t}</div>")
        else:
            rows.append(f"<div style='color:#5b6577'>&nbsp; {t}</div>")
    body = "".join(rows) or "<div class='muted'>바뀐 줄이 없습니다.</div>"
    return (f"<div class='muted' style='margin-bottom:6px'>{title}</div>"
            f"<div style='font-size:12px;line-height:1.7;border:1px solid #e3e7ef;"
            f"border-radius:8px;padding:10px 12px;max-height:620px;overflow:auto;white-space:pre-wrap'>{body}</div>")


def prompt_info(key: str, text: str) -> str:
    changed = text != read_prompt(key)
    mark = "<span class='badge' style='background:#fdf3e1;color:#c98111'>수정됨 · 저장 안 됨</span>" if changed \
        else "<span class='badge' style='background:#e6f6ef;color:#1f9d6b'>저장본과 같음</span>"
    return f"{mark} <span class='muted'>{PROMPT_FILES[key].name} · {len(text):,}자</span>"


def version_choices(key: str):
    """prompts/backup/ 의 이전 버전 목록 (최신순)."""
    p = PROMPT_FILES[key]
    files = sorted((p.parent / "backup").glob(f"{p.stem}_*{p.suffix}"), reverse=True)
    out = []
    for f in files:
        stamp = f.stem.rsplit("_", 2)[-2:]                       # ['1118', '164701']
        label = f"{stamp[0][:2]}/{stamp[0][2:]} {stamp[1][:2]}:{stamp[1][2:4]}:{stamp[1][4:]}"
        out.append((label, str(f)))
    return out


def prompt_bar(sys_text: str, tag_text: str) -> str:
    changed = [PROMPT_TITLES[k] for k, t in (("system", sys_text), ("tag", tag_text)) if t != read_prompt(k)]
    if not changed:
        return "<span class='muted'>저장 안 된 변경 없음</span>"
    return ("<span class='badge' style='background:#fdf3e1;color:#c98111'>저장 안 된 변경</span> "
            + ", ".join(changed) + " — 저장하면 이전 버전은 prompts/backup/에 보관됩니다")


def save_prompts(sys_text: str, tag_text: str):
    if STATE.running:
        raise gr.Error("실행 중에는 저장할 수 없습니다.")
    changed = []
    for key, text in (("system", sys_text), ("tag", tag_text)):
        if text == read_prompt(key):
            continue                                   # 변경 없음: 저장·백업 안 함
        backup(PROMPT_FILES[key])
        PROMPT_FILES[key].write_text(text, encoding="utf-8")
        changed.append(PROMPT_FILES[key].name)
    if changed:
        gr.Info(f"{', '.join(changed)} 저장 완료 (이전 버전은 prompts/backup/에 보관)")
    else:
        gr.Info("변경된 내용이 없어 저장하지 않았습니다.")
    return (prompt_bar(sys_text, tag_text), prompt_info("system", sys_text), prompt_info("tag", tag_text),
            gr.Dropdown(choices=version_choices("system"), value=None),
            gr.Dropdown(choices=version_choices("tag"), value=None))


def prompt_editor(key: str, text_state: gr.State):
    """프롬프트 1개의 편집 화면(목차 · 편집/비교 · 이전 버전)을 만든다."""
    text = read_prompt(key)
    with gr.Row():
        with gr.Column(scale=1, min_width=180):
            outline = gr.Radio(outline_choices(text), value=-1, label="목차", elem_classes="outline", container=False)
        with gr.Column(scale=4):
            with gr.Row():
                info = gr.HTML(prompt_info(key, text))
                mode = gr.Radio(["편집", "변경 비교"], value="편집", show_label=False, container=False, scale=0, min_width=200,
                                elem_classes="seg")
            editor = gr.Code(text, language="markdown", lines=26, max_lines=26, show_label=False, wrap_lines=True)
            diff = gr.HTML(visible=False)
            compare_to = gr.State("")                    # 비어 있으면 저장본과 비교
        with gr.Column(scale=1, min_width=230):
            version = gr.Dropdown(version_choices(key), value=None, label="이전 버전 (prompts/backup)")
            with gr.Row():
                cmp_btn = gr.Button("비교", size="sm")
                restore_btn = gr.Button("복원", size="sm")
            gr.Markdown("<span class='muted'>복원하면 편집 칸에 불러오기만 합니다. 저장해야 파일에 반영됩니다.</span>")

    def show(t, sel, m, target, part):
        t = replace_section(t, sel, part) if m == "변경 비교" else t   # 방금 입력한 내용까지 반영 후 비교
        base = target and open(target, encoding="utf-8").read()
        title = f"비교 대상: 이전 버전 {[l for l, v in version_choices(key) if v == target][0]}" if base \
            else "비교 대상: 저장된 파일"
        return (t, gr.Code(section_text(t, sel), visible=m == "편집"),
                gr.HTML(diff_html(base or read_prompt(key), t, title), visible=m == "변경 비교"))

    def on_edit(part, t, sel):
        t = replace_section(t, sel, part)
        return t, prompt_info(key, t), gr.Radio(choices=outline_choices(t), value=sel)

    def on_compare(v):
        if not v:
            raise gr.Error("비교할 이전 버전을 고르세요.")
        return v, "변경 비교"

    def on_restore(v):
        if not v:
            raise gr.Error("복원할 이전 버전을 고르세요.")
        t = open(v, encoding="utf-8").read()
        gr.Info("이전 버전을 편집 칸에 불러왔습니다. 저장해야 파일에 반영됩니다.")
        return t, "편집", gr.Radio(choices=outline_choices(t), value=-1), prompt_info(key, t), \
            gr.Code(t, visible=True), gr.HTML(visible=False), ""

    shown = [text_state, editor, diff]
    outline.input(show, [text_state, outline, mode, compare_to, editor], shown)
    mode.input(show, [text_state, outline, mode, compare_to, editor], shown)
    editor.input(on_edit, [editor, text_state, outline], [text_state, info, outline], trigger_mode="always_last")
    cmp_btn.click(on_compare, version, [compare_to, mode]).then(
        show, [text_state, outline, mode, compare_to, editor], shown)
    restore_btn.click(on_restore, version, [text_state, mode, outline, info, editor, diff, compare_to])
    return dict(outline=outline, mode=mode, editor=editor, diff=diff, info=info, version=version, compare_to=compare_to)


# =====================================================================
# 0 분석 설정 (스키마 · LLM 모델 · 추론 정도 · 국가핵심기술 탐지 O/X)
#   여기서 고른 값은 STEP 3의 실행 버튼이 그대로 읽어 간다
# =====================================================================
def schema_choices():
    out = []
    for s in app.SCHEMAS:
        p = app.tables_file(s)
        out.append((f"{s}" if p.exists() else f"{s} · 없음", s))
    return out


_TABLE_COUNTS: dict = {}     # (파일 경로, 수정 시각, 크기) → 테이블 수. 파일이 바뀌지 않으면 다시 읽지 않는다


def table_count(path) -> int:
    """크롤링 결과 파일의 테이블 수 (화면 표시용, 캐시).

    설정을 바꾸거나 탭을 옮길 때마다 큰 크롤링 파일을 통째로 읽으면 화면이 느려지므로,
    테이블 이름 열만 읽어 세고 파일이 바뀌기 전까지 그 값을 다시 쓴다.
    """
    stat = path.stat()
    key = (str(path), stat.st_mtime_ns, stat.st_size)
    if key not in _TABLE_COUNTS:
        _TABLE_COUNTS[key] = count_tables(path)
    return _TABLE_COUNTS[key]


def total_tables(schemas) -> tuple[int, list[str]]:
    """고른 스키마들의 테이블 수 합계와, 크롤링 결과 파일이 없는 스키마 목록."""
    total, missing = 0, []
    for s in app.as_schema_list(schemas or []):
        p = app.tables_file(s)
        if p.exists():
            total += table_count(p)
        else:
            missing.append(s)
    return total, missing


def schema_info(schemas) -> str:
    """스키마 칩 위에 보이는 안내 문구: 고른 스키마 수와 테이블 수 합계."""
    if not schemas:
        return "스키마를 1개 이상 고르세요"
    total, missing = total_tables(schemas)
    note = f" · 파일 없음: {', '.join(missing)}" if missing else ""
    return f"{len(schemas)}개 스키마 · 테이블 수: {total:,}개{note}"


def schema_label(schemas) -> str:
    """요약 카드용: 'cim, erp · 테이블 1,240개'"""
    if not schemas:
        return "선택 안 함"
    total, missing = total_tables(schemas)
    note = f" (파일 없음: {', '.join(missing)})" if missing else ""
    return f"{', '.join(app.as_schema_list(schemas))} · 테이블 {total:,}개{note}"


def available_schemas() -> list[str]:
    """크롤링 결과 파일이 있는 스키마 (전체 선택 대상)."""
    return [s for s in app.SCHEMAS if app.tables_file(s).exists()]


def schema_info_html(schemas) -> str:
    """스키마 제목 아래 안내 문구 (고른 스키마 수 · 테이블 수). 아무것도 안 고르면 주황색으로."""
    return f"<span class='schemanote{'' if schemas else ' warn'}'>{html.escape(schema_info(schemas))}</span>"


def toggle_all_schemas(schemas):
    """전체 선택 버튼: 파일이 있는 스키마를 모두 고른다. 이미 모두 골라져 있으면 모두 해제한다."""
    every = available_schemas()
    picked = [] if every and set(every) <= set(schemas or []) else every
    return gr.CheckboxGroup(value=picked), schema_info_html(picked), all_button(picked)


def all_button(schemas):
    """전체 선택 버튼 글자: 모두 골라져 있으면 '전체 해제'."""
    every = available_schemas()
    done = bool(every) and set(every) <= set(schemas or [])
    return gr.Button("전체 해제" if done else "전체 선택")


def core_tech_badge(core_tech: str | None) -> str:
    if core_tech == "O":
        return "<span class='otag o'>O · 탐지함</span>"
    if core_tech == "X":
        return "<span class='otag x'>X · 탐지 안 함</span>"
    return "<span class='otag none'>선택 필요</span>"


def setting_rows(schema, model, effort, core_tech) -> str:
    """요약 카드의 '항목 · 값' 줄들 (STEP 0 설정 요약, STEP 3 실행 설정 공통)."""
    keywords = {"O": "keywords.txt (공통 * + 테이블 시스템) + keywords_core_tech.txt",
                "X": "keywords.txt (공통 * + 테이블 시스템)"}.get(core_tech, "-")
    return (f"<div class='kv'>"
            f"<span class='k'>스키마</span><span class='v'>{html.escape(schema_label(schema))}</span>"
            f"<span class='k'>LLM 모델</span><span class='v'>{html.escape(model or '-')}</span>"
            f"<span class='k'>추론 정도</span><span class='v'>{html.escape(effort or '-')}</span>"
            f"<span class='k'>국가핵심기술</span><span class='v'>{core_tech_badge(core_tech)}</span>"
            f"<span class='k'>키워드</span><span class='v'>{keywords}</span></div>")


def setup_summary(schema, model, effort, core_tech) -> str:
    """STEP 0 오른쪽 '설정 요약' 카드: 고른 값 + O/X에 따른 처리 흐름."""
    steps = {"O": [("국가핵심기술(HBM) 탐지", True), ("포함 테이블만 키워드 매칭", False), ("민감 판정", False),
                   ("고위험 태깅 (L1 규칙)", True)],
             "X": [("키워드 매칭", False), ("민감 판정", False), ("고위험 태깅 (LLM)", False)]}.get(core_tech)
    if steps:
        flow = "<i>→</i>".join(f"<span class='s{' on' if on else ''}'>{name}</span>" for name, on in steps)
    else:
        flow = "<span class='muted'>국가핵심기술 탐지 여부를 고르면 처리 흐름이 표시됩니다.</span>"
    return (f"<div class='summary'><h4>설정 요약</h4>{setting_rows(schema, model, effort, core_tech)}"
            f"<div style='border-top:1px solid #eef0f4;margin:14px 0 10px'></div>"
            f"<div class='muted' style='font-weight:700'>처리 흐름</div><div class='flow'>{flow}</div></div>")


def keyword_note(core_tech) -> str:
    """STEP 1 위쪽 안내 문구: O/X에 따라 판정에 쓰이는 키워드가 다르다."""
    if core_tech == "O":
        return ("<div class='muted' style='margin:2px 0 6px'>국가핵심기술 탐지 <b>O</b> — 일반 키워드(sys_cd가 "
                "<b>*</b>이거나 테이블의 시스템코드와 같은 것)와 국가핵심기술 키워드 전체가 판정에 쓰입니다.</div>")
    return ""


def set_head(no: int, title: str, sub: str) -> str:
    """STEP 0 설정 카드의 제목줄: 번호 · 제목 · 설명."""
    return f"<div class='sethead'><span class='n'>{no}</span>{title}</div><div class='setsub'>{sub}</div>"


SETUP_READY_JS = "(schemas, coreTech) => Boolean(schemas && schemas.length && coreTech)"   # 스키마·O/X를 다 골랐는지


def setup_next(schemas, core_tech):
    """입력이 비었을 때만 경고한다 (다 골랐으면 브라우저가 이미 STEP 1로 넘어간 상태)."""
    if not schemas:
        gr.Warning("스키마를 1개 이상 선택해 주세요.")
    elif core_tech is None:
        gr.Warning("국가핵심기술 탐지 여부(O/X)를 선택해 주세요.")


# =====================================================================
# 3 실행 · 결과
# =====================================================================
def run_config_html(schema, model, effort, core_tech) -> str:
    """STEP 3 왼쪽 '실행 설정' 카드 (읽기 전용. 바꾸려면 STEP 0으로)."""
    return f"<div class='runcfg'><h4>실행 설정</h4>{setting_rows(schema, model, effort, core_tech)}</div>"


def stage_html() -> str:
    """진행 단계(준비 → [탐지] → 판정 → 엑셀 저장 → 완료) + 진행 막대. 탐지는 국가핵심기술 O일 때만."""
    names = ["준비", "국가핵심기술 탐지", "판정", "엑셀 저장", "완료"] if STATE.core_tech else ["준비", "판정", "엑셀 저장", "완료"]
    if STATE.stage == "중단":                     # 멈춘 경우 마지막 칸을 '중단'으로
        names[-1] = "중단"
    cur = names.index(STATE.stage) if STATE.stage in names else -1
    chips = "".join(
        f"<div style='flex:1;text-align:center;padding:6px 2px;border-radius:6px;font-size:12px;font-weight:700;"
        f"background:{'#2f5bea' if i == cur else '#e6f6ef' if i < cur else '#eef0f3'};"
        f"color:{'#fff' if i == cur else '#1f9d6b' if i < cur else '#5b6577'}'>{'탐지' if n == '국가핵심기술 탐지' else n}</div>"
        for i, n in enumerate(names))
    done, total = STATE.counts["done"], max(STATE.total, 1)
    pct = 100 if STATE.stage in ("완료", "중단") else int(done / total * 100)
    elapsed = time.time() - STATE.started if STATE.started else 0
    stage_elapsed = time.time() - STATE.stage_started if STATE.stage_started else 0
    remain = stage_elapsed / done * (STATE.total - done) if done else 0
    what = "탐지" if STATE.stage == "국가핵심기술 탐지" else "판정"
    found = f" · 국가핵심기술 포함 {STATE.counts['core_tech']}개" if STATE.core_tech and STATE.stage != "준비" else ""
    return (f"<div style='display:flex;gap:6px;margin-bottom:8px'>{chips}</div>"
            f"<div style='height:8px;background:#e8ecf3;border-radius:4px;overflow:hidden'>"
            f"<div style='height:100%;width:{pct}%;background:#2f5bea'></div></div>"
            f"<div class='muted' style='margin-top:6px'>{what} {done} / {STATE.total} 테이블{found} · 경과 {app.format_elapsed(elapsed)}"
            f"{' · 남은 예상 ' + app.format_elapsed(remain) if STATE.running and done else ''}</div>")


def load_result(path) -> pd.DataFrame:
    """결과 엑셀의 result 시트를 화면용으로 읽는다 (테이블 1건 = 1행)."""
    if not path:
        return pd.DataFrame()
    df = pd.read_excel(path, sheet_name="result", dtype=str).fillna("")
    if "table_id" not in df.columns:              # 엑셀은 schema · table_name 두 열 → 화면 안에서 쓰는 키(스키마.테이블명)
        df.insert(0, "table_id", (df["schema"] + "." + df["table_name"]).str.lstrip("."))
    if "matched_keyword" in df.columns:          # 국가핵심기술 분기: 매칭 키워드 1개 = 1행 → 테이블별로 합친다
        df = merge_keyword_rows(df)
    return df


def merge_keyword_rows(df: pd.DataFrame) -> pd.DataFrame:
    """국가핵심기술 분기 엑셀(매칭 키워드 1개 = 1행)을 테이블 1건 = 1행으로 합친다. (화면 표시용)"""
    def join(values) -> str:                      # " | "로 이어진 값들을 중복 없이 합친다
        return " | ".join(dict.fromkeys(v for x in values for v in x.split(" | ") if v))

    rows = []
    for _, g in df.groupby("table_id", sort=False):
        kw = g[g["matched_keyword"] != ""]
        tags = dict.fromkeys(t for x in g["high_risk_tag"] for t in x.split("|") if t)
        rows.append({**g.iloc[0].to_dict(),
                     "sensitive_columns": join(g["sensitive_columns"]),
                     "row_conditions": join(g["row_conditions"]),
                     "matched_keywords": join(kw["matched_keyword"]),
                     "high_risk_tag": "|".join(tags),
                     "high_risk_tag_reason": join(g["high_risk_tag_reason"])})
    return pd.DataFrame(rows)


KPI = [("sensitive", "민감", "kpi-red"), ("non-sensitive", "비민감", "kpi-grn"),
       ("review", "검토 필요", "kpi-amb"), ("error", "에러", "kpi-gry")]


def kpi_buttons(counts: Counter, active: str | None):
    total = max(sum(counts[k] for k in ("sensitive", "non-sensitive", "error")), 1)
    out = []
    for key, name, _ in KPI:
        n = counts["needs_review" if key == "review" else key]
        mark = " ✓" if active == key else ""
        out.append(gr.Button(f"{name}{mark}\n{n}건  ({n * 100 // total}%)",
                             variant="primary" if active == key else "secondary"))
    return out


def result_counts(full: pd.DataFrame) -> Counter:
    if full.empty:
        return Counter()
    c = Counter(full["decision"])
    c["needs_review"] = int((full["needs_review"] == "True").sum())
    return c


def tag_html(full: pd.DataFrame) -> str:
    """고위험 유형 분포 막대 (민감 테이블 기준, 복수 태그)."""
    if full.empty:
        return "<div class='muted'>실행이 끝나면 고위험 유형 분포가 표시됩니다.</div>"
    sens = full[full["decision"] == "sensitive"]
    tags = sens["high_risk_tag"].str.split("|").explode().str.strip()
    counts = tags[tags != ""].value_counts()
    total = max(int(counts.sum()), 1)
    if set(counts.index) <= set(TAG_COLORS):     # 기본 5개 유형: 0건이어도 모두 표시
        colors = TAG_COLORS
    else:                                        # 국가핵심기술_{L1}: 실제로 나온 태그만, 많은 순서로
        colors = {t: EXTRA_TAG_COLORS[i % len(EXTRA_TAG_COLORS)] for i, t in enumerate(counts.index)}
    bar = "".join(f"<div title='{t} {counts.get(t, 0)}' style='width:{counts.get(t, 0) / total * 100:.1f}%;background:{c}'></div>"
                  for t, c in colors.items())
    legend = " ".join(f"<span style='margin-right:10px'><span style='display:inline-block;width:8px;height:8px;"
                      f"border-radius:50%;background:{c}'></span> {t} {counts.get(t, 0)}</span>" for t, c in colors.items())
    return (f"<div style='display:flex;justify-content:space-between'><b>고위험 유형 분포</b>"
            f"<span class='muted'>민감 {len(sens)}건 기준 · 복수 태그</span></div>"
            f"<div style='display:flex;height:10px;border-radius:5px;overflow:hidden;background:#eef0f3;margin:8px 0'>{bar}</div>"
            f"<div class='muted'>{legend}</div>")


DECISION_LABEL = {"sensitive": "민감", "non-sensitive": "비민감", "error": "에러"}
DECISION_STYLE = {"민감": "background-color:#fdecec;color:#d8434b;font-weight:700",
                  "비민감": "background-color:#e6f6ef;color:#1f9d6b;font-weight:700",
                  "에러": "background-color:#eef0f3;color:#6b7280;font-weight:700"}


# 결과 표 열 폭: 모두 %로 지정(합 100%)해서 화면이 넓어지면 표도 꽉 차게 늘어난다.
# (px 고정 폭을 섞으면 넓은 화면에서 오른쪽이 비거나 넘친다)
RESULT_COL_WIDTHS = ["7%", "15%", "8%", "9%", "9%", "14%", "14%", "16%", "8%"]   # 합 100%


RESULT_COLS = ["스키마", "테이블명", "잠금 여부", "민감 여부", "검토", "민감 컬럼", "민감 행 조건", "고위험 유형", "신뢰도"]


def filtered_results(full: pd.DataFrame, active: str | None) -> pd.DataFrame:
    """KPI 카드 필터를 적용한 결과 (화면 표의 행 순서와 같다)."""
    if active == "review":
        return full[full["needs_review"] == "True"]
    if active:
        return full[full["decision"] == active]
    return full


def result_view(df: pd.DataFrame) -> pd.DataFrame:
    """화면 표에 보일 값 (색 입히기 전)."""
    return pd.DataFrame({
        "스키마": df["schema"],
        "테이블명": df["table_name"],
        "잠금 여부": df["table_id"].map(lambda t: "🔒" if is_locked(t) else ""),
        "민감 여부": df["decision"].map(DECISION_LABEL).fillna(df["decision"]),
        "검토": df["needs_review"].map({"True": "검토 필요"}).fillna(""),
        "민감 컬럼": df["sensitive_columns"], "민감 행 조건": df["row_conditions"],
        "고위험 유형": df["high_risk_tag"].str.replace("|", " · ", regex=False),
        "신뢰도": pd.to_numeric(df["confidence"], errors="coerce").round(2).astype(str).replace("nan", ""),
    }).reset_index(drop=True)


def result_table(full: pd.DataFrame, active: str | None):
    """KPI 필터를 적용한 결과 표(색 포함)."""
    if full.empty:
        return pd.DataFrame(columns=RESULT_COLS)
    view = result_view(filtered_results(full, active))
    return (view.style
            .map(lambda v: DECISION_STYLE.get(v, ""), subset=["민감 여부"])
            .map(lambda v: "background-color:#fdf3e1;color:#c98111;font-weight:700" if v else "", subset=["검토"]))


def is_locked(table_id: str) -> bool:
    meta = STATE.table_info.get(table_id)
    return bool(meta and meta.locked)


def section(title: str, body: str, style: str = "") -> str:
    """상세 패널의 항목 1개: 굵은 제목 + 내용. 항목 사이는 한 줄(약 20px) 띄운다."""
    return f"<div style='margin-bottom:20px'><b>{title}</b><div style='margin-top:4px;{style}'>{body}</div></div>"


def detail_html(full: pd.DataFrame, table_id: str) -> str:
    row = full[full["table_id"] == table_id].iloc[0]
    label = DECISION_LABEL.get(row["decision"], row["decision"])
    conf = float(row["confidence"] or 0)
    tag_reasons = "".join(f"<div style='margin:3px 0'>{html.escape(p.strip())}</div>"
                          for p in row["high_risk_tag_reason"].split(" | ") if p.strip()) or "-"
    conds = "".join(f"<div style='background:#fafbfd;border:1px solid #e3e7ef;border-radius:6px;"
                    f"padding:6px 8px;margin:3px 0'>{html.escape(c.strip())}</div>"
                    for c in row["row_conditions"].split(" | ") if c.strip()) or "-"
    reviews = "".join(f"<div style='margin:3px 0'>{html.escape(r.strip())}</div>"
                      for r in row["review_reason"].split(" | ") if r.strip()) or "-"
    meta = STATE.table_info.get(table_id)
    kor_name, source_table = (meta.table_kor_name, meta.source_table) if meta else ("", "")
    lock = " <span title='잠금 테이블'>🔒</span>" if is_locked(table_id) else ""
    return (f"<h3 style='margin:0'>{html.escape(row['table_name'])}{lock}</h3>"
            f"<div class='muted'>{html.escape(kor_name) or '-'}</div>"
            f"<div class='muted'>원천: {html.escape(source_table) or '-'}</div>"
            f"<div style='display:grid;grid-template-columns:80px 1fr;gap:6px 10px;margin:12px 0 20px;font-size:13px'>"
            f"<span class='muted'>판정</span><span><span class='badge' style='{DECISION_STYLE.get(label, '')}'>{label}</span></span>"
            f"<span class='muted'>신뢰도</span><span><span style='display:inline-block;width:120px;height:8px;background:#e8ecf3;"
            f"border-radius:4px;vertical-align:middle'><span style='display:block;height:100%;width:{conf * 100:.0f}%;"
            f"background:{'#c98111' if conf < 0.7 else '#1f9d6b'};border-radius:4px'></span></span> {conf:.2f}</span></div>"
            + section("민감 컬럼", html.escape(row["sensitive_columns"]) or "-")
            + section("민감 행 조건", conds)
            + section("매칭 키워드", html.escape(row["matched_keywords"]) or "-")
            + section("고위험 유형", tag_reasons)
            + section("판정 이유", html.escape(row["decision_reason"]) or "-")
            + section("추가 검토 필요 사항", reviews)
            + (section("error", html.escape(row["error"]), "color:#d8434b") if row["error"] else ""))


def file_size_label(path) -> str:
    """파일 크기를 '6.0 KB' 같은 읽기 쉬운 형태로 바꾼다."""
    size = path.stat().st_size
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024


def download_button(path):
    if not path:
        return gr.DownloadButton("⬇ 다운로드 (결과 없음)", value=None, interactive=False, size="sm", scale=0, min_width=170)
    return gr.DownloadButton(f"⬇ 다운로드 ({file_size_label(path)})", value=str(path), interactive=True, size="sm")


def run_pipeline(schema: list[str], model: str, effort: str, core_tech: bool):
    try:
        STATE.result_path = app.run(schema=schema, model=model, reasoning_effort=effort, core_tech=core_tech,
                                    on_stage=STATE.set_stage, on_detect=STATE.add_detect,
                                    on_result=STATE.add, stop_event=STATE.stop_event)
    except Exception:
        logging.exception("실행 실패")
    finally:
        STATE.running = False
        STATE.stage = "중단" if STATE.stop_event.is_set() else "완료"   # 중지 버튼·LLM 시간 초과 연속이면 '중단'


def start_run(schema, model, effort, core_tech):
    """실행 버튼: 백그라운드에서 파이프라인을 돌리고, 1초마다 화면을 갱신한다.

    schema: STEP 0에서 고른 스키마 목록 (여러 개면 테이블을 합쳐 한 번에 돌리고 엑셀 1개로 저장)
    """
    if STATE.running:
        raise gr.Error("이미 실행 중입니다.")
    if not schema:
        raise gr.Error("STEP 0에서 스키마를 1개 이상 선택해 주세요.")
    if core_tech is None:
        raise gr.Error("STEP 0에서 국가핵심기술 탐지 여부(O/X)를 선택해 주세요.")
    use_core_tech = core_tech == "O"
    missing = [f"data/{p.name}" for p in app.input_files(schema, use_core_tech) if not p.exists()]
    if missing:
        raise gr.Error(f"입력 파일이 없습니다: {', '.join(missing)}. 스키마 선택과 파일 이름을 확인해 주세요.")
    if use_core_tech and importlib.util.find_spec("lakes") is None:   # 국가핵심기술 탐지는 사내 Data Lake SDK로 조회한다
        raise gr.Error("국가핵심기술 탐지에 필요한 Data Lake SDK(lakes)를 찾을 수 없습니다.")
    try:
        load_settings(model=model, reasoning_effort=effort)   # .env의 LLM 연결 정보 확인
    except ValueError as e:
        raise gr.Error(str(e))
    # 화면에는 테이블별 한글명·원천·잠금여부만 둔다 (컬럼·샘플값까지 올리면 메모리를 많이 쓴다)
    STATE.reset(total=sum(table_count(app.tables_file(s)) for s in schema), core_tech=use_core_tech)
    STATE.table_info = {k: v for s in schema for k, v in load_table_info(app.tables_file(s)).items()}
    worker = threading.Thread(target=run_pipeline, args=(schema, model, effort, use_core_tech), daemon=True)
    worker.start()
    keep = [gr.update()] * 5
    while worker.is_alive():
        yield stage_html(), "\n".join(STATE.logs), *kpi_buttons(STATE.counts, None), *keep
        time.sleep(1)

    if STATE.stop_event.is_set():           # 중지 버튼 또는 LLM 시간 초과 연속으로 멈춤
        gr.Warning("실행이 중단되어 그때까지의 결과만 저장했습니다. 사유는 실행 로그를 확인해 주세요.")
    full = load_result(STATE.result_path)
    yield (stage_html(), "\n".join(STATE.logs), *kpi_buttons(result_counts(full), None),
           full, None, tag_html(full), result_table(full, None), download_button(STATE.result_path))


def stop_run():
    if STATE.running:
        STATE.stop_event.set()
        gr.Info("중지 요청됨: 새 LLM 요청을 멈추고 지금까지의 결과를 바로 엑셀로 저장합니다.")


def toggle_filter(key: str):
    def handler(full, active):
        active = None if active == key else key
        return (active, *kpi_buttons(result_counts(full), active), result_table(full, active), gr.Column(visible=False))
    return handler


def on_select(full, active, evt: gr.SelectData):
    """누른 행의 table_id를 찾는다.

    여러 스키마를 함께 돌리면 테이블명이 같은 행이 있을 수 있어 테이블명만으로는 구분이 안 된다.
    누른 행의 값 전체(row_value)와 같은 행을 찾고, 그래도 여러 개면 누른 위치(evt.index)를 쓴다.
    """
    rows = filtered_results(full, active).reset_index(drop=True)
    view = result_view(rows).astype(str)
    clicked = [str(v) for v in (evt.row_value or [])]
    matches = [i for i in range(len(view)) if list(view.iloc[i]) == clicked] if clicked else []
    position = evt.index[0]
    if position not in matches:
        position = matches[0] if matches else min(position, len(rows) - 1)
    table_id = rows.loc[position, "table_id"]
    return gr.Column(visible=True), detail_html(full, table_id)


# =====================================================================
# 화면 구성
# =====================================================================
def build() -> gr.Blocks:
    with gr.Blocks(title="고위험 데이터 분류기", fill_width=True) as demo:
        gr.HTML("<div class='apptitle'>고위험 데이터 분류기</div>")
        with gr.Tabs(elem_id="steps", selected="setup") as tabs:   # 앱을 열면 STEP 0(분석 설정)부터

            # ── 0 분석 설정 ──
            with gr.Tab("분석 설정", id="setup") as setup_tab:
                choices = schema_choices()
                default = []                    # 처음엔 아무 스키마도 고르지 않은 상태 (직접 고르거나 전체 선택)
                with gr.Row(equal_height=False):
                    with gr.Column(scale=3):
                        with gr.Column(elem_classes="setcard"):
                            gr.HTML(set_head(1, "분석 대상", "판정할 Data Lake 스키마를 고릅니다. 여러 개를 고르면 한 번에 돌리고 결과 엑셀은 1개로 저장됩니다."))
                            # 스키마
                            # 스키마를 1개 이상 고르세요 ············ [전체 선택]
                            # (cim) (erp) (mes) ...
                            with gr.Column(elem_classes="schemagroup"):
                                gr.HTML("<span class='fieldlabel'>스키마</span>", container=False, padding=False)
                                with gr.Row(elem_classes="schemabar"):
                                    schema_note = gr.HTML(schema_info_html(default), container=False, padding=False)
                                    all_btn = gr.Button("전체 선택", size="sm", scale=0, min_width=0, elem_classes="minichip")
                                schema = gr.CheckboxGroup(choices, value=default, show_label=False, container=False,
                                                          elem_classes="chips")
                        with gr.Column(elem_classes="setcard"):
                            gr.HTML(set_head(2, "LLM 설정", "추론 정도가 높을수록 판단이 꼼꼼하지만 오래 걸립니다."))
                            with gr.Row():
                                model = gr.Dropdown(MODELS, value=MODELS[0], label="LLM 모델", scale=1)
                                effort = gr.Radio(REASONING_EFFORTS, value=DEFAULT_EFFORT, label="추론 정도 (reasoning_effort)",
                                                  elem_classes="seg", scale=1)
                        with gr.Column(elem_classes="setcard"):
                            gr.HTML(set_head(3, "국가핵심기술 탐지",
                                             "선택에 따라 다른 처리 흐름으로 판정합니다. 반드시 하나를 골라야 다음 단계로 넘어갑니다."))
                            core_tech = gr.Radio(CORE_TECH_CHOICES, value=None, show_label=False, container=False,
                                                 elem_classes="choice")
                    with gr.Column(scale=2, min_width=320):
                        summary = gr.HTML(setup_summary(default, MODELS[0], DEFAULT_EFFORT, None))
                with gr.Row(elem_classes="actionbar"):
                    gr.HTML("<span class='muted'>설정은 STEP 3 실행 시 그대로 사용됩니다. 실행 전 언제든 이 단계로 돌아와 바꿀 수 있습니다.</span>")
                    setup_next_btn = gr.Button("다음: 키워드 관리 →", variant="primary", size="sm", scale=0, min_width=160)

                settings = [schema, model, effort, core_tech]
                schema.input(lambda s: (schema_info_html(s), all_button(s)), schema, [schema_note, all_btn])
                all_btn.click(toggle_all_schemas, schema, [schema, schema_note, all_btn])
                for comp in settings:
                    comp.change(setup_summary, settings, summary)
                setup_tab.select(lambda s: (gr.CheckboxGroup(choices=schema_choices(), value=s), schema_info_html(s)),
                                 schema, [schema, schema_note])
                setup_next_btn.click(setup_next, [schema, core_tech], None,
                                     js=go_tab_js("keyword", SETUP_READY_JS))   # 다 골랐으면 브라우저에서 바로 전환

            # ── 1 키워드 관리 ──
            # 국가핵심기술 O를 고르면 '국가핵심기술 키워드' 탭이 나타난다 (X면 일반 키워드만)
            with gr.Tab("키워드 관리", id="keyword"):
                kw_note = gr.HTML(keyword_note(None))
                with gr.Tabs(selected="kw_general") as kw_tabs:
                    with gr.Tab(GENERAL_KW.name, id="kw_general"):
                        keyword_editor(GENERAL_KW, tabs)
                    with gr.Tab(CORE_KW.name, id="kw_core", visible=False) as core_kw_tab:
                        keyword_editor(CORE_KW, tabs)
                core_tech.change(lambda v: (keyword_note(v), gr.Tab(visible=v == "O"), gr.Tabs(selected="kw_general")),
                                 core_tech, [kw_note, core_kw_tab, kw_tabs])

            # ── 2 프롬프트 편집 ──
            with gr.Tab("프롬프트 편집", id="prompt"):
                sys_text, tag_text = gr.State(read_prompt("system")), gr.State(read_prompt("tag"))
                with gr.Tabs():
                    with gr.Tab(PROMPT_TITLES["system"]):
                        ed_sys = prompt_editor("system", sys_text)
                    with gr.Tab(PROMPT_TITLES["tag"]):
                        ed_tag = prompt_editor("tag", tag_text)
                with gr.Row(elem_classes="actionbar"):
                    pr_bar = gr.HTML(prompt_bar(read_prompt("system"), read_prompt("tag")))
                    pr_revert = gr.Button("↺ 원본으로 되돌리기", size="sm", scale=0, min_width=150)
                    pr_save = gr.Button("💾 저장", size="sm", scale=0, min_width=80)
                    pr_next = gr.Button("다음: 실행 · 결과 →", variant="primary", size="sm", scale=0, min_width=150)

                def current(s, t, e1, o1, m1, e2, o2, m2):
                    """편집 칸에 방금 입력한 내용까지 반영한 두 프롬프트 전문."""
                    s = replace_section(s, o1, e1) if m1 == "편집" else s
                    t = replace_section(t, o2, e2) if m2 == "편집" else t
                    return s, t
                cur_in = [sys_text, tag_text, ed_sys["editor"], ed_sys["outline"], ed_sys["mode"],
                          ed_tag["editor"], ed_tag["outline"], ed_tag["mode"]]

                for ed in (ed_sys, ed_tag):
                    ed["editor"].input(prompt_bar, [sys_text, tag_text], pr_bar, trigger_mode="always_last")
                pr_save.click(current, cur_in, [sys_text, tag_text]).then(
                    save_prompts, [sys_text, tag_text],
                    [pr_bar, ed_sys["info"], ed_tag["info"], ed_sys["version"], ed_tag["version"]])

                def revert():
                    s, t = read_prompt("system"), read_prompt("tag")
                    return (s, t, gr.Code(s, visible=True), gr.Code(t, visible=True),
                            gr.Radio(choices=outline_choices(s), value=-1), gr.Radio(choices=outline_choices(t), value=-1),
                            "편집", "편집", prompt_info("system", s), prompt_info("tag", t), prompt_bar(s, t),
                            gr.HTML(visible=False), gr.HTML(visible=False), "", "")
                pr_revert.click(revert, None, [sys_text, tag_text, ed_sys["editor"], ed_tag["editor"],
                                               ed_sys["outline"], ed_tag["outline"], ed_sys["mode"], ed_tag["mode"],
                                               ed_sys["info"], ed_tag["info"], pr_bar, ed_sys["diff"], ed_tag["diff"],
                                               ed_sys["compare_to"], ed_tag["compare_to"]])

                def to_run(s, t):
                    if s != read_prompt("system") or t != read_prompt("tag"):
                        gr.Warning("저장하지 않은 프롬프트 변경이 있습니다. 저장해야 실행에 반영됩니다.")
                pr_next.click(current, cur_in, [sys_text, tag_text], js=go_tab_js("run")).then(
                    to_run, [sys_text, tag_text], None)                    # 탭은 브라우저에서 바로 전환

            # ── 3 실행 · 결과 ──
            with gr.Tab("실행 · 결과", id="run") as run_tab:
                full_result, active = gr.State(pd.DataFrame()), gr.State(None)
                with gr.Row():
                    # 좌측: 실행 설정(STEP 0에서 고른 값) → 실행 → 진행 단계 → 로그
                    with gr.Column(scale=1, min_width=280):
                        run_cfg = gr.HTML(run_config_html(default, MODELS[0], DEFAULT_EFFORT, None))
                        edit_btn = gr.Button("⚙ 설정 변경 (STEP 0)", size="sm")
                        with gr.Row():
                            run_btn = gr.Button("▶ 실행", variant="primary", size="md", scale=3, min_width=120)
                            stop_btn = gr.Button("■ 중지", size="md", scale=1, min_width=70)
                        stage = gr.HTML(stage_html())
                        with gr.Accordion("실행 로그", open=True):
                            log_box = gr.Textbox(show_label=False, lines=14, max_lines=14, autoscroll=True, elem_id="log")

                    # 가운데: 결과 미리보기 → KPI 카드(누르면 필터) → 유형 분포 → 표
                    with gr.Column(scale=3):
                        with gr.Row():
                            gr.HTML("<div class='section-title'>테이블 분류 결과</div>", container=False, padding=False)
                            download_btn = download_button(None)
                        with gr.Row():
                            kpis = [gr.Button(f"{name}\n-", elem_classes=["kpi", cls], min_width=110) for _, name, cls in KPI]
                        gr.HTML("<div class='muted' style='margin-top:-6px'>카드를 누르면 그 건만 표에 표시되고, 한 번 더 누르면 전체로 돌아갑니다.</div>")
                        tags = gr.HTML(tag_html(pd.DataFrame()))
                        preview = gr.Dataframe(value=result_table(pd.DataFrame(), None), interactive=False, wrap=True,
                                               show_search="search", max_height=560,
                                               column_widths=RESULT_COL_WIDTHS,
                                               label="행을 누르면 오른쪽에 상세가 열립니다")

                    # 오른쪽: 상세 (행을 누르면 열림)
                    with gr.Column(scale=1, min_width=300, visible=False) as detail_col:
                        close_btn = gr.Button("✕ 닫기", size="sm", scale=0, min_width=70, elem_id="close-detail")
                        detail = gr.HTML()

                run_tab.select(run_config_html, settings, run_cfg)
                edit_btn.click(None, None, None, js=go_tab_js("setup"))   # 서버를 거치지 않고 STEP 0으로
                run_btn.click(start_run, settings,
                              [stage, log_box, *kpis, full_result, active, tags, preview, download_btn])
                stop_btn.click(stop_run)
                for btn, (key, _, _) in zip(kpis, KPI):
                    btn.click(toggle_filter(key), [full_result, active], [active, *kpis, preview, detail_col])
                preview.select(on_select, [full_result, active], [detail_col, detail])
                close_btn.click(lambda: gr.Column(visible=False), None, detail_col)
    return demo


def launch():
    handler = UILogHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%H:%M:%S"))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger().addHandler(handler)
    build().launch(inbrowser=True, css=CSS.replace("__FONT__", FONT_CSS), theme=THEME)
