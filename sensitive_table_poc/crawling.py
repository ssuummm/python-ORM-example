"""Data Lake 2.0 카탈로그 크롤러.

Step 1: 카탈로그 API로 테이블·컬럼 정보(설명·동치컬럼·표준용어·데이터타입)를 수집한다.
Step 2: LakeHouse SQL로 컬럼별 대표 값(sample_values)을 수집한다. (--no-sample 로 끔)
결과는 엑셀 "컬럼정보" 시트 1개로 저장한다.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import csv
import gc
import json
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timezone
from itertools import chain
from pathlib import Path
from urllib.parse import quote

from playwright.async_api import BrowserContext, Page, async_playwright


# --------------------------------------------------------------------------
# 사이트 상수
# --------------------------------------------------------------------------
# 사내 Data Lake 주소는 공개 저장소에 올리지 않는다. .env 의 LAKE_BASE_URL 에서 읽는다.
#   예) LAKE_BASE_URL=https://<data-lake-host>
# .env 는 실행 위치(cwd) 또는 이 파일이 있는 폴더에서 찾는다. 이미 있는 환경변수가 우선한다.
def _read_lake_base_url() -> str:
    try:
        from dotenv import load_dotenv
        here = Path(__file__).resolve().parent
        for path in dict.fromkeys([Path.cwd() / ".env", here / ".env"]):
            if path.is_file():
                load_dotenv(path, override=False)
    except ImportError:          # python-dotenv 가 없으면 환경변수만 본다
        pass
    return os.getenv("LAKE_BASE_URL", "").strip().rstrip("/")


LAKE_BASE_URL = _read_lake_base_url()       # 비어 있으면 run() 시작 시 안내하고 종료
CATALOG_PAGE = f"{LAKE_BASE_URL}/catalog/main"
DATA_PROXY = f"{LAKE_BASE_URL}/api/wb/v1/catalog/data-proxy/v1"
CATALOG_TREE = f"{DATA_PROXY}/catalogs/table_count"  # 카탈로그→DB→테이블 수 (1회 호출)
AUTH_PROBE = f"{DATA_PROXY}/catalogs"                # SSO 완료 판별용

# 엑셀 "컬럼정보" 시트 (순서 고정)
BASE_FIELDS = [
    "table_name", "table_desc", "sys_cd", "schema_name", "column_name",
    "column_desc", "equivalent_columns", "std_term", "std_term_desc", "data_type",
]
BASE_WIDTHS = [34, 60, 10, 12, 22, 40, 26, 18, 34, 14]

# ### added: 2026.11.05 — Step 2(sample_values) 결과 열. "컬럼정보" 시트 맨 뒤에 붙는다.
SAMPLE_FIELDS = ["sample_values", "sample_source", "sample_matched", "sample_distinct", "sample_error"]
SAMPLE_WIDTHS = [70, 18, 12, 12, 40]
COLUMN_FIELDS = BASE_FIELDS + SAMPLE_FIELDS
COLUMN_WIDTHS = BASE_WIDTHS + SAMPLE_WIDTHS

# 테이블 1건을 크롤하는 동시 실행 수 기본값
DEFAULT_CONCURRENCY = 6

# ### modified: 2026.11.16 — 크롤링할 최대 테이블 수 기본값
# 0 = 무제한. 예전 기본값 200 때문에 스키마에 200개가 넘는 테이블이 있으면
# 조용히 잘려서 크롤링됐다. 이제 기본은 전부 수집하고, 제한은 --limit 으로 건다.
DEFAULT_LIMIT = 0

# ### added: 2026.11.05 — Step 2 기본값
DEFAULT_SAMPLE_SIZE = 10        # 컬럼당 최종 sample_value 개수
DEFAULT_TOP_N = 1000            # 컬럼당 조회할 최대 고유값 수 (빈도 높은 순)
DEFAULT_SCAN_LIMIT = 1_000_000  # 컬럼당 읽을 최대 행 수 (큰 테이블 부하 제한)
DEFAULT_SQL_CHUNK = 80          # SQL 1회에 묶을 컬럼 수
DEFAULT_SQL_CONCURRENCY = 3     # 테이블 동시 조회 수

# ### added: 2026.12.04 — 파티션 테이블 조회 설정
# 파티션 범위가 넓고 SQL에 컬럼을 많이 묶으면, StarRocks가 SQL 실행 계획을 세우는 단계에서
# 파티션 메타정보를 (UNION 갈래마다) 모두 읽느라 "planner use long time" 오류가 난다.
PARTITION_RECENT = 3            # 최근 파티션 몇 개만 읽을지 (0 = 처음~마지막 전체)
PARTITION_SQL_CHUNK = 10        # 파티션 조건이 붙은 SQL은 1회에 묶는 컬럼 수를 줄인다
PLANNER_TIMEOUT_MS = 30_000     # 실행 계획 제한 시간 (StarRocks 기본 3000ms)


# --------------------------------------------------------------------------
# 작은 도우미
# --------------------------------------------------------------------------
def _log(message: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {message}", flush=True)


def _is_partition_error(message: str) -> bool:
    """StarRocks 의 '파티션 컬럼이 where 절 조건에 들어가야 합니다' 오류인지.

    ### added: 2026.12.04 — 이 오류가 나면 $PARTITIONS 로 파티션 범위를 찾아 WHERE 조건을 붙여 다시 조회한다.
    """
    return "파티션" in message and "where" in message.lower()


def _is_permission_error(message: str) -> bool:
    """'권한이 없습니다' 또는 errCode 9100 이면 권한 없음으로 본다."""
    return "권한이 없습니다" in message or "9100" in message


# ### added: 2026.11.20 — 권한이 없어 건너뛴 테이블도 시트에 행을 남긴다.
# 컬럼 정보는 없지만 "이 테이블은 대상에서 빠진 것이 아니라 권한이 없다"는 사실이
# 결과 파일에 남아야 나중에 누락과 구분할 수 있다.
SKIPPED_TABLE_DESC = "권한 없음"

# ### added: 2026.11.16 — 엑셀 셀 값 정리
# openpyxl 은 셀 값에 제어문자(\x00-\x08, \x0B, \x0C, \x0E-\x1F)가 있으면
# IllegalCharacterError("... cannot be used in worksheets.") 를 던지고 저장을 중단한다.
# LakeHouse 실데이터(sample_values)·카탈로그 설명에는 구분자로 \x0B·\x1A 같은 문자가
# 섞여 있는 경우가 있어 저장 직전에 제거한다. (\t, \n, \r 은 원래 허용)
_ILLEGAL_CHARACTERS_RE = re.compile(r"[\x00-\x08]|[\x0b-\x0c]|[\x0e-\x1f]")
MAX_CELL_LEN = 32767            # 엑셀 셀 1개 최대 길이


def _clean_cell(value):
    """엑셀에 쓸 수 없는 제어문자를 제거하고 길이를 자른다.

    0x0B(수직탭)·0x0C(폼피드)는 값 구분자로 쓰이는 경우가 많아 지우지 않고
    줄바꿈으로 바꾼다. 그 밖의 제어문자는 지운다.
    """
    if not isinstance(value, str):
        return value
    if _ILLEGAL_CHARACTERS_RE.search(value):
        value = value.replace("\x0b", "\n").replace("\x0c", "\n")
        value = _ILLEGAL_CHARACTERS_RE.sub("", value)
    return value[:MAX_CELL_LEN]


# 컬럼 튜플(_column_values)에서 "설명/표시용"인 위치.
#   0 column_name, 1 column_desc, 2 equivalent_columns, 3 std_term,
#   4 std_term_desc, 5 data_type
# 식별자(0)와 타입(5)은 Step 2 SQL 에 그대로 쓰이므로 건드리지 않는다.
_TEXT_COLUMN_IDX = (1, 2, 3, 4)


def _clean_record(record: dict) -> dict:
    """Step 1 레코드의 표시용 텍스트에서 엑셀에 못 쓰는 제어문자를 제거한 사본을 돌려준다.

    테이블명·컬럼명은 Step 2 의 SQL 식별자로 쓰이므로 손대지 않는다
    (설명/동치컬럼/표준용어만 정리). 식별자까지는 저장 직전 save() 에서 거른다.
    """
    cleaned = dict(record)
    cleaned["description"] = _clean_cell(record.get("description") or "")
    cleaned["columns"] = [
        tuple(_clean_cell(v) if i in _TEXT_COLUMN_IDX else v for i, v in enumerate(column))
        for column in record["columns"]
    ]
    return cleaned
    
def _table_desc(meta: dict) -> str:
    """테이블 설명. 짧은 설명이 있으면 그것을, 없으면 전체 설명을 쓴다."""
    return (meta.get("shortDescription") or meta.get("description") or "").strip()


def _column_values(column: dict) -> tuple:
    """컬럼 1건을 시트에 넣을 6개 값으로 바꾼다.

    (column_name, column_desc, equivalent_columns, std_term, std_term_desc, data_type)
    """
    glossary = column.get("glossaryTermInfo") or {}
    synonyms = (glossary.get("customProperties") or {}).get("synonyms") or []
    return (
        column.get("name"),
        column.get("description") or "",
        ", ".join(map(str, synonyms)),
        column.get("standardTerminology") or "",
        (column.get("standardTerminologyCtn") or "").strip(),
        (column.get("type") or "").split("(")[0].strip(),
    )

def format_elapsed(seconds: float) -> str:
    """초를 '1시간 2분 3.4초' 형태로 바꾼다."""
    minutes, sec = divmod(seconds, 60)
    hours, minutes = divmod(int(minutes), 60)
    if hours:
        return f"{hours}시간 {minutes}분 {sec:.1f}초"
    if minutes:
        return f"{minutes}분 {sec:.1f}초"
    return f"{sec:.1f}초"

# --------------------------------------------------------------------------
# 크롤러 (브라우저 세션 + API 호출)
# --------------------------------------------------------------------------
class DatalakeCrawler:
    def __init__(
        self,
        *,
        browser: str = "auto",
        headless: bool = True,
        page_size: int = 100,
        concurrency: int = DEFAULT_CONCURRENCY,
        timeout_ms: int = 180_000,
        verbose: bool = True,
    ) -> None:
        self.browser = browser
        self.headless = headless
        self.page_size = page_size
        self.timeout_ms = timeout_ms
        self.verbose = verbose

        self.concurrency = concurrency
        self._pw = None
        self._browser = None
        self.context: BrowserContext | None = None
        self.page: Page | None = None

        # crawl() 이 실행되는 동안 쓰는 값
        self._done = 0            # 결과가 나온 테이블 수 (진행 로그용)

    # ---- 브라우저 수명주기 -------------------------------------------------
    async def __aenter__(self) -> "DatalakeCrawler":
        await self.start()
        return self

    async def __aexit__(self, *exc) -> None:
        await self.close()

    async def start(self) -> None:
        self._pw = await async_playwright().start()
        self._browser = await self._launch_browser()
        self.context = await self._browser.new_context(
            ignore_https_errors=True,  # 사내 인증서 체인 미검증
            viewport={"width": 1600, "height": 1000},
        )
        self.page = await self.context.new_page()
        await self._bootstrap_auth()

    async def _launch_browser(self):
        """이미 설치된 Chrome/Edge 를 먼저 쓰고, 없으면 playwright 기본 브라우저."""
        if self.browser == "auto":
            channels = [{"channel": "chrome"}, {"channel": "msedge"}, {}]
        else:
            channels = [{}] if self.browser == "chromium" else [{"channel": self.browser}]

        last_error: Exception | None = None
        for options in channels:
            try:
                browser = await self._pw.chromium.launch(headless=self.headless, **options)
                _log(f"브라우저: {options.get('channel', 'playwright chromium')}")
                return browser
            except Exception as e:
                last_error = e
        raise RuntimeError(f"브라우저 실행 실패: {last_error}")

    async def close(self) -> None:
        try:
            if self._browser:
                await self._browser.close()
        finally:
            if self._pw:
                await self._pw.stop()

    # ---- 인증 -------------------------------------------------------------
    async def _open_catalog_page(self) -> None:
        await self.page.goto(CATALOG_PAGE, wait_until="domcontentloaded", timeout=90_000)

    async def _auth_ok(self) -> bool:
        try:
            response = await self.context.request.get(
                AUTH_PROBE, params={"from": 0, "size": 1}, timeout=30_000
            )
            return response.ok
        except Exception:
            return False

    async def _wait_for_auth(self, timeout_s: int = 90) -> bool:
        """카탈로그 API 가 200 을 줄 때까지 기다린다."""
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if await self._auth_ok():
                return True
            await asyncio.sleep(1.5)
        return False

    async def _bootstrap_auth(self) -> None:
        await self._open_catalog_page()
        if not await self._wait_for_auth():
            raise RuntimeError("SSO 인증 실패: 카탈로그 API 가 200 을 반환하지 않습니다.")
        _log("SSO 인증 완료")

    async def _reauth(self) -> None:
        _log("세션 만료 감지 → 재로그인 시도")
        await self._open_catalog_page()
        if not await self._wait_for_auth():
            raise RuntimeError("세션 재확립 실패")
        _log("재로그인 완료")

    # ---- 저수준 API -------------------------------------------------------
    async def _request(
        self,
        method: str,
        url: str,
        *,
        params: dict | None = None,
        data: dict | None = None,
        retries: int = 3,
    ) -> dict | list:
        """재시도 + 세션만료(401) 처리를 포함한 JSON 호출."""
        headers = {"Accept": "application/json, text/plain, */*"}
        if isinstance(data, dict) or method == "POST":
            headers["Content-Type"] = "application/json;charset=UTF-8"
        body = json.dumps(data, ensure_ascii=False) if isinstance(data, dict) else data

        last_error = ""
        for attempt in range(retries + 1):
            try:
                response = await self.context.request.fetch(
                    url, method=method, params=params, headers=headers,
                    data=body, timeout=self.timeout_ms,
                )
                if response.status == 401:
                    await self._reauth()
                    last_error = "401"
                    continue
                if response.ok:
                    return await response.json()

                last_error = f"{response.status} {(await response.text())[:200]}"
                if response.status in (400, 403, 404):
                    raise RuntimeError(f"{method} {url} -> {last_error}")
            except RuntimeError:
                raise
            except Exception as e:  # timeout, 네트워크 오류 → 재시도
                last_error = f"{type(e).__name__}: {e}"
            await asyncio.sleep(1.5 * (attempt + 1))
        raise RuntimeError(f"{method} {url} 실패: {last_error}")

    async def _get(self, url: str, **kwargs) -> dict | list:
        return await self._request("GET", url, **kwargs)

    async def _post(self, url: str, **kwargs) -> dict | list:
        return await self._request("POST", url, **kwargs)

    # ---- 카탈로그 트리 ----------------------------------------------------
    async def get_catalog_tree(self) -> list[dict]:
        """카탈로그 → DB → 테이블 수 트리 (1회 호출)."""
        result = await self._get(
            CATALOG_TREE,
            params={"proxySearchKeyword": "", "proxyTreeYn": "Y",
                    "with_database": "true", "encoded": "true"},
        )
        return result["result"]["data"]

    @staticmethod
    def flatten_databases(tree: list[dict]) -> list[dict]:
        """트리를 '테이블을 조회할 수 있는 DB' 목록으로 펼친다.

        Data Hub 처럼 catalog-urn 아래에 database-urn 이 한 단계 더 있는 경우가
        있으므로 leaf 를 만날 때까지 내려간다.
        """
        def walk(node: dict, path: list[str]) -> list[dict]:
            name_path = [*path, node.get("name", "")]
            children = node.get("catalog-databases") or []
            if node.get("urnType") == "catalog-urn" and children:
                return list(chain.from_iterable(walk(c, name_path) for c in children))
            return [{
                "database": "/".join(filter(None, name_path)),
                "database_name": node.get("name"),
                "database_urn": node.get("urn"),
                "table_count": node.get("tableCount"),
            }]

        return [
            {**row, "catalog": catalog.get("name"), "catalog_type": catalog.get("type")}
            for catalog in tree
            for db in (catalog.get("databases") or [])
            for row in walk(db, [])
        ]

    # ---- 테이블 목록 ------------------------------------------------------
    async def _paged_tables(self, params: dict, limit: int = 0) -> list[dict]:
        """`/tables` 를 페이지 단위로 끝까지 읽어 한 목록으로 합친다.

        응답의 `from` 은 행 번호가 아니라 페이지 번호다(size 만큼씩 건너뜀).

        ### modified: 2026.11.16 — total_count 를 "종료 조건"으로 쓰지 않는다.
        예전에는 len(rows) >= total_count 이면 멈췄기 때문에, 서버가 알려주는
        total_count 가 실제보다 작거나(상한·집계 오차) --limit 기본값에
        걸리면 그 지점에서 조용히 잘렸다. 이제 종료 신호는
          * 빈 페이지 (서버가 더 안 준다)
          * 이번 페이지에서 "새" 테이블이 하나도 없음 (from 을 무시하는 서버)
        두 가지뿐이고, total_count 는 진행 로그와 경고에만 쓴다.
        페이지 크기는 서버가 size 보다 작게 줄 수 있으므로 짧은 페이지로
        끝났다고 판단하지 않는다.
        """
        rows: list[dict] = []
        seen: set[str] = set()                # urn 기준 중복 방지
        page = 0
        total = 0
        while True:
            result = (await self._post(
                f"{DATA_PROXY}/tables",
                params={**params, "from": page},
                data={"sort_type": "name"},
            ))["result"]
            batch = result["data"] or []
            total = result["metadata"].get("total_count") or total
            if not batch:
                break

            added = 0
            for meta in batch:
                key = meta.get("urn") or f"{meta.get('database_name')}.{meta.get('name')}"
                if key in seen:
                    continue
                seen.add(key)
                rows.append(meta)
                added += 1

            if self.verbose:
                _log(f"  테이블 목록 {len(rows)}/{total or '?'} (page {page + 1})")
            if not added:                     # 새 행이 없으면 더 읽어도 같다
                break
            if limit and len(rows) >= limit:
                break
            page += 1

        # limit 으로 일부러 자른 경우는 경고하지 않는다.
        truncated = bool(limit and len(rows) >= limit)
        if total and not truncated and len(rows) > total:
            _log(f"  ! total_count({total}) 보다 많은 테이블이 조회됨: {len(rows)}개")
        # "total_count 보다 적음" 은 호출부(_database_metas)에서 카탈로그 트리와
        # 비교해 한 번만 알린다(여기서도 찍으면 같은 경고가 두 번 나온다).
        return rows[:limit] if limit else rows

    async def list_tables_in_database(self, database_urn: str, *, limit: int = 0) -> list[dict]:
        """DB 1개에 속한 테이블 메타 목록."""
        return await self._paged_tables(
            {
                "proxySearchKeyword": "",
                "proxyIncludeDataYn": "N",
                "size": self.page_size,
                "encoded": "true",
                "proxyTreeUrnType": "database-urn",
                "proxyTreeUrn": database_urn,
            },
            limit,
        )

    async def search_tables(self, keyword: str, *, catalog_urn: str | None = None,
                            limit: int = 0) -> list[dict]:
        """테이블명 키워드 검색. 결과에 catalog_name/database_name 이 포함된다."""
        params = {
            "proxySearchKeyword": keyword,
            "proxyIncludeDataYn": "N",
            "size": self.page_size,
            "encoded": "true",
        }
        if catalog_urn:
            params["proxyCatalogUrns"] = catalog_urn
        return await self._paged_tables(params, limit)

    async def get_columns(self, table_urn: str) -> list[dict]:
        """컬럼 상세 (타입/설명/표준용어/동치컬럼)."""
        result = await self._get(
            f"{DATA_PROXY}/tables/{quote(table_urn, safe='')}/columns",
            params={"encoded": "true", "proxyIncludeDataYn": "Y"},
        )
        return result["result"]["data"]

    # ---- 메인 크롤 --------------------------------------------------------
    async def crawl(self, databases: list[dict], *, limit: int = 0, on_table=None) -> None:
        """DB 목록의 테이블을 병렬로 수집한다."""
        metas = list(chain.from_iterable(
            await asyncio.gather(*(self._database_metas(db) for db in databases))
        ))
        await self._crawl_metas(metas, limit, on_table)

    async def crawl_metas(self, metas: list[dict], *, limit: int = 0, on_table=None) -> None:
        """이미 알고 있는 테이블 메타 목록을 바로 수집한다 (검색 모드)."""
        await self._crawl_metas(metas, limit, on_table)

    async def _database_metas(self, db: dict) -> list[dict]:
        """DB 1개의 테이블 메타 목록. 실패하면 빈 목록."""
        _log(f"DB 수집: {db['catalog']} / {db['database']} ({db.get('table_count')} tables)")
        try:
            metas = await self.list_tables_in_database(db["database_urn"])
        except Exception as e:
            _log(f"  ✗ DB 조회 실패 {db['database']}: {e}")
            return []
        expected = db.get("table_count") or 0
        if expected and len(metas) != expected:
            _log(f"  ! {db['database']}: 카탈로그 트리는 {expected}개인데 "
                 f"테이블 목록은 {len(metas)}개 수집됨")
        return metas

    async def _crawl_metas(self, metas: list[dict], limit: int, on_table) -> None:
        """worker 여러 개가 큐에서 테이블을 하나씩 꺼내 동시에 처리한다."""
        # ### modified: 2026.11.16 — --limit 으로 잘린 경우 콘솔에 알린다.
        # (예전에는 조용히 200개만 크롤링돼서 전체를 수집한 줄 알기 쉬웠다)
        if limit > 0 and len(metas) > limit:
            _log(f"! --limit {limit} 적용: 전체 {len(metas)}개 중 {limit}개만 크롤링합니다 "
                 f"(전부 수집하려면 --limit 0)")
            metas = metas[:limit]

        self._done = 0
        queue = asyncio.Queue()
        for meta in metas:
            queue.put_nowait(meta)

        workers = min(self.concurrency, len(metas))
        await asyncio.gather(*(self._worker(queue, on_table) for _ in range(workers)))
        
    async def _worker(self, queue: asyncio.Queue, on_table) -> None:
        while not queue.empty():
            record = await self._crawl_table(queue.get_nowait())
            if record is None:
                continue
            self._done += 1
            if on_table:
                on_table(record)
            if self.verbose and self._done % 50 == 0:
                _log(f"  진행 {self._done} 테이블")

    async def _crawl_table(self, meta: dict) -> dict | None:
        """테이블 1건의 컬럼정보.

        ### modified: 2026.11.20 — 권한 없음이면 None(행 없음) 대신 컬럼 없는
        레코드를 돌려준다. 호출부가 시트에 "권한 없음" 행 1개를 남긴다.
        권한 외 오류는 예전처럼 None(로그에만 남김)이다.
        """
        table = meta.get("name")
        try:
            columns = await self.get_columns(meta["urn"])
        except Exception as e:
            message = str(e)
            if _is_permission_error(message):
                _log(f"  - {table}: 권한없음 (건너뜀)")
                return {
                    "table": table,
                    "description": SKIPPED_TABLE_DESC,
                    "database": meta.get("database_name") or "",
                    "columns": [],
                }
            _log(f"  - {table}: 오류: {message[:80]}")
            return None
        return {
            "table": table,
            "description": _table_desc(meta),
            "database": meta.get("database_name") or "",
            "columns": [_column_values(c) for c in columns],
        }


# --------------------------------------------------------------------------
# 출력 (엑셀 "컬럼정보" 시트 단일)
# --------------------------------------------------------------------------
class ColumnSheetWriter:
    """Step 1 크롤링 결과를 메모리 DataFrame 에 쌓고, 마지막에 "컬럼정보" 시트로 저장한다.

        with ColumnSheetWriter(path, sys_cd="SCM") as writer:
            writer.write_table(record)       # Step 1 — DataFrame 에 행을 추가
            writer.apply_samples(record, samples)   # Step 2 — 같은 DataFrame 의 행을 채움
        # with 블록을 벗어날 때 DataFrame → 엑셀 1회 저장

    ### modified: 2026.11.05 — 엑셀에 바로 쓰지 않고 DataFrame 에 쌓는다.
    Step 1 결과 엑셀은 암호화되어 다시 읽을 수 없는 경우가 있으므로, Step 2 는
    엑셀 파일을 재조회하지 않고 이 DataFrame 을 그대로 입력으로 쓴다.
    """

    def __init__(self, path: Path, *, sys_cd: str) -> None:
        self.path = Path(path)
        self.sys_cd = sys_cd
        self.n_tables = 0
        self.n_columns = 0
        # ### added: 2026.11.05 — Step 2 를 건너뛴 사유 (콘솔만 보면 놓치므로 파일에도 남긴다)
        self.sample_skip_reason = ""
        # ### added: 2026.11.05 — Step 1 결과 DataFrame
        # 테이블마다 concat 하면 O(n²) 이 되므로 무덤(block)을 모았다가 df 로 한 번에 합친다.
        self._blocks: list = []
        self._df = None
        self._nrows = 0
        self._rows: dict[str, list[int]] = {}  # 테이블 키 → df 의 행 번호(index) 목록
        self.n_sampled = 0                     # 샘플 값을 채운 테이블 수
        # ### added: 2026.11.16 — 엑셀 저장 성공 여부. close() 는 예외를 삼키므로
        # 실패를 "완료"로 보고하지 않도록 호출부(run)가 이 값을 확인한다.
        self.saved = False
        self.save_error = ""

    def __enter__(self) -> "ColumnSheetWriter":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    @property
    def df(self):
        """Step 1(+Step 2) 결과 DataFrame. 처음 꺼낼 때 한 번만 합친다."""
        import pandas as pd

        if self._df is None:
            if self._blocks:
                self._df = pd.concat(self._blocks, ignore_index=True)
            else:
                self._df = pd.DataFrame(columns=COLUMN_FIELDS, dtype="object")
            self._blocks = []
            # pandas 3 는 빈 문자열 열을 str dtype 으로 만들어 int/None 대입을 막는다.
            # sample_* 열은 object 로 바꿔 어떤 값이든 넣을 수 있게 한다.
            self._df[SAMPLE_FIELDS] = self._df[SAMPLE_FIELDS].astype(object)
        return self._df

    def write_table(self, record: dict) -> None:
        import pandas as pd

        # ### added: 2026.11.16 — 엑셀에 못 쓰는 제어문자를 DataFrame 단계에서 정리한다.
        # (셀을 쓰는 순간 openpyxl 이 예외를 던져 저장이 통째로 실패하는 것을 막는다)
        clean = _clean_record(record)
        # 테이블 정보는 컬럼 행마다 반복해서 채운다.
        head = [clean["table"], clean["description"], self.sys_cd, clean["database"]]
        rows = [[*head, *column] for column in clean["columns"]]
        if not rows:
            # ### modified: 2026.11.20 — 컬럼이 없어도 행 1개는 남긴다.
            # (권한 없음으로 건너뛴 테이블: table_name 만 채우고 나머지는 빈 값)
            empty_columns = [""] * (len(BASE_FIELDS) - len(head))
            rows = [[*head, *empty_columns]]

        block = pd.DataFrame(rows, columns=BASE_FIELDS, dtype="object")
        # sample_values 는 list[str] 이므로 None(빈 값·엑셀 공백) / 나머지는 빈 문자열
        block["sample_values"] = pd.Series([None] * len(block), dtype="object")
        for name in SAMPLE_FIELDS[1:]:        # Step 2 가 채울 열은 빈 값으로 둔다
            block[name] = ""

        start = self._nrows
        self._nrows += len(rows)
        if self._df is None:
            self._blocks.append(block)
        else:                                 # 이미 꺼낸 뒤에 추가되는 경우(드묾)
            self._df = pd.concat([self._df, block], ignore_index=True)

        self.n_columns += len(rows)
        self.n_tables += 1
        self._rows[self._table_key(record)] = list(range(start, start + len(rows)))
        
    # ### added: 2026.11.05 — Step 2 관련 메서드
    @staticmethod
    def _table_key(record: dict) -> str:
        """샘플 값 조회 키: "스키마.테이블명" """
        return f"{record['database']}.{record['table']}"

    def _sample_cells(self, sample) -> list | None:
        """한 컬럼 행에 채울 sample_* 5개 값. 채울 것이 없으면 None."""
        if sample is None or not (sample.values or sample.error):
            return None
        return [list(sample.values), sample.source, sample.matched,
                sample.distinct, sample.error]

    def apply_samples(self, record: dict, samples: dict) -> None:
        """Step 2 조회 결과를 DataFrame 의 해당 컬럼 행에 채운다 (엑셀은 아직 건드리지 않는다)."""
        rows = self._rows.get(self._table_key(record), [])
        if not rows:
            return
        assigned = False
        for row, column_name in zip(rows, record["columns"]):
            cells = self._sample_cells(samples.get(column_name[0]))
            if cells is None:                   # 조회 결과가 없으면 빈 값 그대로 둔다
                continue
            assigned = True
            for name, value in zip(SAMPLE_FIELDS, cells):
                self.df.at[row, name] = value  # 꺼내면 blocks 는 df 로 합쳐진다
        if assigned:
            self.n_sampled += 1

    def close(self) -> None:
        """저장을 시도하고, 실패는 로그로 남긴다. 저장 성공 여부는 self.saved 로 확인한다."""
        try:
            self.save()
            self.saved = True
        except Exception as e:
            self.save_error = f"{type(e).__name__}: {e}"
            _log(f"Excel 저장 실패: {self.save_error}")
            _log(f"  → 결과 파일이 만들어지지 않았습니다: {self.path}")
            partial = self.path.with_name(self.path.name + ".part")
            if partial.exists():    # 완성됐지만 이름만 못 바꾼 경우(파일이 열려 있음 등)
                _log(f"  완성된 파일이 임시 이름으로 남아 있습니다: {partial}")

    def save(self) -> None:
        """DataFrame 전체를 "컬럼정보" 시트에 한 번에 쓰고 저장한다."""

        # ### added: 2026.11.05 — Step 2 를 건너뛰었다면 결과 파일에도 표시를 남긴다.
        # (빈 sample_* 열만 보고는 "값이 없는 컬럼"과 "Step 2 미실행"을 구분할 수 없었다)
        if self.sample_skip_reason and len(self.df):
            self.df.at[0, "sample_error"] = f"Step 2 미실행: {self.sample_skip_reason}"
        from zipfile import ZIP_DEFLATED, ZipFile

        from openpyxl import Workbook
        from openpyxl.cell import WriteOnlyCell
        from openpyxl.styles import Alignment, Font, PatternFill
        from openpyxl.utils import get_column_letter
        from openpyxl.writer.excel import ExcelWriter
        from openpyxl.worksheet._writer import ALL_TEMP_FILES

        self.path.parent.mkdir(parents=True, exist_ok=True)
        frame = self.df
        columns = list(frame.columns)
        # sample_values 는 list[str] 이므로 엑셀에는 " | " 로 이어 붙인다.
        if "sample_values" in columns:
            frame = frame.assign(sample_values=[
                v if isinstance(v, str) else (" | ".join(map(str, v)) if isinstance(v, (list, tuple)) else "")
                for v in frame["sample_values"]
            ])

        # ### added: 2026.11.16 — 제어문자가 있으면 openpyxl 이 저장을 중단하고
        # write_only 의 임시 파일 핸들이 남아 atexit 에서 PermissionError 가 난다.
        # 쓰기 전에 임시 파일 목록을 기억해 두고, 실패하면 finally 에서 직접 정리한다.
        #
        # 또한 저장 도중 실패하면 ZipFile 핸들이 열린 채 깨진 .xlsx 가 남으므로,
        # .part 파일에 먼저 쓰고 끝까지 성공했을 때만 최종 경로로 바꾼다.
        temp_before = set(ALL_TEMP_FILES)
        partial = self.path.with_name(self.path.name + ".part")
        xlsx = None
        written = False                       # .part 파일이 온전히 완성됐는지
        try:
            xlsx = Workbook(write_only=True)      # 수만 행도 메모리를 적게 쓰도록 write_only
            sheet = xlsx.create_sheet("컬럼정보")
            # write_only 에서는 열 너비/고정을 행을 쓰기 전에 정해야 한다.
            sheet.freeze_panes = "C2"
            for letter, width in zip(map(get_column_letter, range(1, len(columns) + 1)), COLUMN_WIDTHS):
                sheet.column_dimensions[letter].width = width

            header = []
            for name in columns:
                cell = WriteOnlyCell(sheet, value=name)
                cell.font = Font(bold=True, color="FFFFFF")
                cell.fill = PatternFill("solid", fgColor="4472C4")
                cell.alignment = Alignment(horizontal="center", vertical="center")
                header.append(cell)
            sheet.append(header)

            for row in frame.itertuples(index=False, name=None):
                sheet.append([_clean_cell(v) for v in row])
            sheet.auto_filter.ref = f"A1:{get_column_letter(len(columns))}{len(frame) + 1}"

            # Workbook.save() 는 ZipFile 을 연 채로 워크시트를 쓰기 때문에, 도중에
            # 예외가 나면 .part 파일 핸들이 열린 채 남아 삭제도 안 된다.
            # ZipFile 을 직접 열고 with 로 닫아 어떤 경우에도 핸들이 반납되게 한다.
            # (속성 갱신은 save_workbook 과 동일하게 맞춘다)
            xlsx.properties.modified = datetime.now(tz=timezone.utc).replace(tzinfo=None)
            with ZipFile(partial, "w", ZIP_DEFLATED, allowZip64=True) as archive:
                ExcelWriter(xlsx, archive).save()
            written = True
            os.replace(partial, self.path)        # 완성된 파일만 최종 경로에 남긴다
        finally:
            # 쓰다가 실패한 .part 는 지운다. 파일은 완성됐는데 os.replace 만 실패한
            # 경우(엑셀에서 파일을 열어 둔 경우 등)는 결과를 잃지 않도록 남겨 둔다.
            if not written:
                self._discard(partial)
            _release_openpyxl_resources(xlsx, ALL_TEMP_FILES, temp_before)

    @staticmethod
    def _discard(path: Path) -> None:
        """실패로 남은 .part 파일을 지운다.

        저장 도중 예외가 나면 ZipFile 핸들이 아직 열려 있어 Windows 에서는 지워지지
        않을 수 있다. 그때는 위치만 알려 주고 넘어간다(다음 실행에 덮어쓴다).
        """
        if not path.exists():
            return
        for attempt in (0, 1):
            try:
                os.remove(path)
                return
            except OSError:
                if attempt == 0:
                    gc.collect()          # 남아 있는 ZipFile 핸들이 닫히도록 유도
        _log(f"  ! 임시 파일을 지우지 못했습니다(직접 삭제 가능): {path}")


def _release_openpyxl_resources(xlsx, temp_files: list, temp_before: set) -> None:
    """저장에 실패해도 write_only 임시 파일 핸들이 남지 않게 정리한다.

    정상 경로에서도 호출되지만 그때는 이미 정리된 뒤라 아무 일도 하지 않는다.
    실패 시에는 시트를 정상 종료(ws.close())해서 임시 XML 스트림의 파일 핸들을
    닫은 뒤 임시 파일을 지운다. 핸들이 열린 채 남으면 atexit 훅의 os.remove 가
    PermissionError(WinError 32) 로 실패한다.
    """
    leftovers = [p for p in temp_files if p not in temp_before]
    if not leftovers:
        return

    writers = [getattr(ws, "_writer", None)
               for ws in (getattr(xlsx, "worksheets", []) if xlsx is not None else [])]
    for writer in writers:
        if writer is None:
            continue
        # 이미 예외로 끊긴 제너레이터를 닫는 과정이라 GeneratorExit 등
        # BaseException 이 올라올 수 있다. 전부 무시하고 정리만 한다.
        with contextlib.suppress(BaseException):
            writer.close()             # xmlfile 스트림을 닫아 임시 파일 핸들을 반납
        with contextlib.suppress(BaseException):
            writer.cleanup()           # 임시 파일 삭제 + ALL_TEMP_FILES 에서 제거

    for path in [p for p in temp_files if p not in temp_before]:
        try:
            if os.path.exists(path):
                os.remove(path)        # 핸들이 닫혀 있으면 여기서 지워진다
        except OSError:
            pass                       # 그래도 열려 있으면 atexit 에 맡긴다
        else:
            with contextlib.suppress(ValueError):
                temp_files.remove(path)
        
# --------------------------------------------------------------------------
# Step 2 — LakeHouse에서 컬럼별 대표 값(sample_values) 수집
# --------------------------------------------------------------------------
# ### added: 2026.11.05
# 컬럼별로 다음 순서로 최대 sample_size(기본 10)개의 값을 고른다.
#   1. LakeHouse에 SQL을 보내 테이블 내 컬럼별 distinct value + 빈도(cnt)를 가져온다.
#   2. 그중 keywords(키워드 + equivalent_terms)에 매칭되는 값을 우선 sample_value로 삼는다.
#   3. 매칭된 값이 sample_size개 이하면 빈도(cnt)가 높은 값으로 sample_size개까지 채운다.
# `lakes`/`dotenv`는 Step 2를 켤 때만 import 한다(크롤링만 할 때는 설치 불필요).

_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*")
_SEP = re.compile(r"[\s_\-\.]+")


def _normalize(text: str) -> str:
    """구분자(공백·_·-·.) 제거 + 대문자 — 값/키워드 비교용."""
    return _SEP.sub("", text or "").upper()


@dataclass
class ColumnSample:
    """컬럼 1개의 sample_value 조회 결과."""
    values: list[str] = field(default_factory=list)
    matched: int = 0      # 키워드에 매칭된 값 개수
    distinct: int = 0     # 조회된 distinct value 개수
    source: str = "none"  # keyword | keyword+frequency | frequency | none
    error: str = ""


# ### added: 2026.11.05 — keywords / .env 자동 탐색 (경로를 안 줬을 때만 쓴다)
SCRIPT_DIR = Path(__file__).resolve().parent


def find_keywords_file() -> Path:
    """--sample-keywords 를 안 줬을 때 쓸 keywords 파일을 찾는다. 없으면 SystemExit."""
    candidates = [
        Path.cwd() / "keywords.txt",
        SCRIPT_DIR / "keywords.txt",
    ]
    found = next((p for p in candidates if p.is_file()), None)
    if found is None:
        raise SystemExit(
            "✗ keywords 파일을 찾지 못했습니다. --sample-keywords PATH 로 지정하세요.\n"
            "  탐색한 위치: " + ", ".join(str(p) for p in candidates)
        )
    return found


def find_env_files() -> list[Path]:
    """LAKEHOUSE_* 키가 들어 있는 .env 후보 목록 (앞에 있는 것을 우선)."""
    candidates = [
        Path.cwd() / ".env",
        SCRIPT_DIR / ".env",
        SCRIPT_DIR.parent / ".env",
        SCRIPT_DIR.parent.parent / ".env",
        Path.home() / "Desktop" / "lake" / ".env",
    ]
    files: list[Path] = []
    for path in dict.fromkeys(candidates):     # 순서 유지 + 중복 제거
        if path.is_file() and "LAKEHOUSE_" in path.read_text(encoding="utf-8", errors="ignore"):
            files.append(path)
    return files


def load_keywords(path: str) -> list[str]:
    """keywords 파일에서 매칭에 쓸 표현 목록(keyword + equivalent_terms)을 읽는다.

    탭 구분 txt(Excel 붙여넣기)를 기준으로 하고, 확장자가 .csv 면 쉼표 구분으로 읽는다.
    열 이름에 keyword / equivalent_terms 가 있어야 한다.
    """
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"키워드 파일이 없습니다: {p}")
    delimiter = "," if p.suffix.lower() == ".csv" else "\t"
    for encoding in ("utf-8-sig", "cp949"):
        try:
            with open(p, encoding=encoding, newline="") as f:
                rows = list(csv.DictReader(f, delimiter=delimiter))
            break
        except UnicodeDecodeError:
            continue
    else:
        raise RuntimeError(f"키워드 파일 인코딩을 읽을 수 없습니다: {p}")

    terms: list[str] = []
    for row in rows:
        row = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}
        keyword = row.get("keyword", "")
        if keyword:
            terms.append(keyword)
        for term in row.get("equivalent_terms", "").split("|"):
            if term.strip():
                terms.append(term.strip())
    return list(dict.fromkeys(terms))
    
def _quote_identifier(name: str) -> str:
    if not _IDENT.fullmatch(name or ""):
        raise ValueError(f"잘못된 식별자: {name!r}")
    return f"`{name}`"


def _quote_table(table: str) -> str:
    parts = (table or "").split(".")
    if len(parts) != 2:
        raise ValueError(f"테이블은 '스키마.테이블명' 형식이어야 합니다: {table!r}")
    return ".".join(_quote_identifier(p) for p in parts)


def build_value_sql(table: str, columns: list[str], top_n: int = DEFAULT_TOP_N,
                    scan_limit: int = DEFAULT_SCAN_LIMIT, where: str = "") -> str:
    """테이블의 여러 컬럼에 대해 컬럼별 고유값·빈도(상위 top_n개)를 한 번에 가져오는 SQL을 만든다.

    table      : "스키마.테이블명" (예: scm.scm_ddp_smpl_ship_req)
    columns    : 값을 가져올 컬럼명 목록
    top_n      : 컬럼당 가져올 최대 고유값 개수 (빈도 높은 순)
    scan_limit : 컬럼당 읽을 최대 행 수 (큰 테이블 부하 제한)
    where      : 행을 읽을 때 붙일 조건 (예: 파티션 조건 "`mt` BETWEEN '202101' AND '202612'"). 없으면 빈 값
    """
    if not columns:
        raise ValueError("columns 가 비어 있습니다.")
    quoted_table = _quote_table(table)
    where_sql = f" WHERE {where}" if where else ""        # ### added: 2026.12.04 — 파티션 테이블 재수집용
    # 파티션 조건이 있으면 이 쿼리만 실행 계획 제한 시간을 늘린다 (세션 설정은 바꾸지 않음)
    planner_hint = f"/*+ SET_VAR(new_planner_optimize_timeout={PLANNER_TIMEOUT_MS}) */ " if where else ""
    parts = []
    for col in columns:
        c = _quote_identifier(col)
        literal = col.replace("'", "''")
        # TRIM: 공백만 있는 값이 sample_value로 새는 것을 막는다.
        parts.append(
            f"    SELECT '{literal}' AS column_name, TRIM(CAST({c} AS VARCHAR(65533))) AS val, COUNT(*) AS cnt\n"
            f"    FROM (SELECT {c} FROM {quoted_table}{where_sql} LIMIT {int(scan_limit)}) t\n"
            f"    WHERE {c} IS NOT NULL AND TRIM(CAST({c} AS VARCHAR(65533))) <> ''\n"
            f"    GROUP BY {c}"
        )
    union_sql = "\n    UNION ALL\n".join(parts)
    return (
        f"SELECT {planner_hint}column_name, SUBSTR(val, 1, 50) AS val, cnt\n"
        "FROM (\n"
        "  SELECT column_name, val, cnt,\n"
        "         ROW_NUMBER() OVER (PARTITION BY column_name ORDER BY cnt DESC) AS rn\n"
        "  FROM (\n"
        f"{union_sql}\n"
        "  ) u\n"
        ") r\n"
        f"WHERE rn <= {top_n}\n"
        "ORDER BY column_name, cnt DESC"
    )


def value_matches(value: str, terms: list[str]) -> bool:
    """값이 키워드/동의어에 매칭되는지. 대소문자 무시 + 부분 포함(완전 일치 포함).

    - 정규화(구분자 제거·대문자) 후 부분 포함 : 'YLD' → 'YLD_RT', 'YLD01'
    - 원문 소문자 기준 부분 포함              : '마케팅 Roadmap' → '마케팅 Roadmap 2026'
    두 글자 미만 표현은 오탐이 많아 제외한다.
    """
    if not value:
        return False
    norm_value = _normalize(value)
    raw_value = value.lower()
    for term in terms:
        norm_term = _normalize(term)
        if len(norm_term) >= 2 and norm_term in norm_value:
            return True
        raw_term = term.lower()
        if len(raw_term) >= 2 and raw_term in raw_value:
            return True
    return False


def select_sample_values(values: list[tuple[str, int]], terms: list[str],
                         target: int = DEFAULT_SAMPLE_SIZE) -> tuple[list[str], int, str]:
    """distinct value 목록에서 sample_value를 고른다.

    values : [(val, cnt), ...] — cnt 내림차순 정렬 상태여야 한다.
    반환    : (선택된 값 목록, 키워드 매칭 개수, 선택 근거)
             근거 = "keyword" | "keyword+frequency" | "frequency" | "none"

    매칭된 값이 target개보다 많아도 최종 결과는 빈도 순 target개로 자른다.
    """
    matched = list(dict.fromkeys(v for v, _ in values if value_matches(v, terms)))
    matched_count = len(matched)

    selected = matched[:target]
    if matched_count and len(selected) >= target:
        return selected, matched_count, "keyword"

    for v, _ in values:                       # 빈도 높은 값으로 부족분 채우기
        if len(selected) >= target:
            break
        if v not in selected:
            selected.append(v)

    if not selected:
        source = "none"
    elif matched_count:
        source = "keyword+frequency" if len(selected) > matched_count else "keyword"
    else:
        source = "frequency"
    return selected, matched_count, source
    
class SampleValueCollector:
    """LakeHouse SQL로 컬럼별 sample_value를 수집한다.

    `LakeHouse` 인스턴스는 호출 시점에 한 번 만들고 재사용한다.
    """

    def __init__(self, *, catalog: str = "lake_catalog", terms: list[str] | None = None,
                 target: int = DEFAULT_SAMPLE_SIZE, top_n: int = DEFAULT_TOP_N,
                 scan_limit: int = DEFAULT_SCAN_LIMIT, chunk_size: int = DEFAULT_SQL_CHUNK,
                 env_file: str | None = None) -> None:
        self.catalog = catalog
        self.terms = terms or []
        self.target = target
        self.top_n = top_n
        self.scan_limit = scan_limit
        self.chunk_size = chunk_size
        self.env_file = env_file
        self._lakehouse = None
        self._lock = threading.Lock()   # SDK가 단일 세션을 쓰므로 조회는 한 번에 하나만

    # -- LakeHouse 연결 -----------------------------------------------------
    def _connect(self):
        import os
        import sys

        try:
            import dotenv
            from lakes.client import LakeHouse
        except ImportError as e:
            # ### added: 2026.11.05 — 어느 인터프리터로 돌았는지까지 알려준다
            # (PoC .venv 에는 lakes 가 없는데, 그 venv 를 그대로 쓰면 Step 2 가 조용히 비어 버린다)
            raise RuntimeError(
                f"LakeHouse SDK를 import 할 수 없습니다 ({e.name}, 패키지 '{e.name}' 없음).\n"
                f"  실행 중인 인터프리터: {sys.executable}\n"
                "  → `pip install lakes python-dotenv` 로 설치하거나,\n"
                "  → lakes 가 설치된 인터프리터로 실행하세요 (예: "
                r"%LOCALAPPDATA%\Programs\Python\Python313\python.exe)."
            ) from e

        # ### modified: 2026.11.05 — .env 자동 탐색 (없으면 환경변수만 사용)
        if self.env_file:
            if not Path(self.env_file).exists():
                raise FileNotFoundError(f".env 파일이 없습니다: {self.env_file}")
            dotenv.load_dotenv(self.env_file, override=False)
        else:
            for path in find_env_files():
                dotenv.load_dotenv(path, override=False)

        missing = [k for k in ("LAKEHOUSE_USER_ID", "LAKEHOUSE_TOKEN") if not os.getenv(k)]
        if missing:
            searched = ", ".join(str(p) for p in find_env_files()) or "없음"
            raise RuntimeError(
                f"LakeHouse 접속 정보가 없습니다: {', '.join(missing)} — "
                f"LAKEHOUSE_* 키가 든 .env 를 찾지 못했습니다(탐색: {searched}). "
                "--sample-env-file 로 경로를 지정하세요."
            )
        return LakeHouse()

    @property
    def lakehouse(self):
        if self._lakehouse is None:
            self._lakehouse = self._connect()
        return self._lakehouse

    # -- 조회 ---------------------------------------------------------------
    def _execute(self, table: str, columns: list[str], where: str = "") -> list[dict]:
        sql = build_value_sql(table, columns, self.top_n, self.scan_limit, where)
        with self._lock:
            df = self.lakehouse.execute_pd(query=sql, catalog=self.catalog)
        # ### modified: 2026.12.04 — SDK는 0행이면 빈 DataFrame, SQL 오류면 예외 대신 None을 돌려준다.
        # None을 "값 없음"으로 넘기면 오류가 sample_error에 남지 않으므로 예외로 바꾼다.
        if df is None:
            raise RuntimeError("LakeHouse 조회 실패 (SDK가 None 반환)")
        if len(df) == 0:
            return []
        return df.to_dict("records")

    def fetch_distinct_values(self, table: str, columns: list[str], where: str = ""
                              ) -> tuple[dict[str, list[tuple[str, int]]], dict[str, str]]:
        """컬럼별 [(값, 빈도)] (빈도 내림차순)과 컬럼별 오류 메시지를 돌려준다.

        한 쿼리에 여러 컬럼을 묶고, 실패하면 컬럼 단위로 쪼개 재시도한다
        (메타데이터에만 있고 실제로는 없는 컬럼 1개 때문에 테이블 전체가 날아가지 않도록).
        """
        if not columns:
            return {}, {}
        self.lakehouse      # 접속 실패는 컬럼 오류로 삼키지 않고 그대로 올린다.
        values: dict[str, list[tuple[str, int]]] = {}
        errors: dict[str, str] = {}
        chunk_size = min(self.chunk_size, PARTITION_SQL_CHUNK) if where else self.chunk_size
        for i in range(0, len(columns), chunk_size):
            chunk = columns[i:i + chunk_size]
            try:
                self._merge_rows(values, self._execute(table, chunk, where), chunk)
            except Exception as e:                                # noqa: BLE001
                # 파티션 조건 오류는 테이블 전체에 해당하므로 컬럼 단위로 쪼개 재시도하지 않는다.
                if len(chunk) == 1 or _is_partition_error(str(e)):
                    for col in chunk:
                        errors[col] = f"{type(e).__name__}: {str(e)[:200]}"
                    continue
                for col in chunk:
                    try:
                        self._merge_rows(values, self._execute(table, [col], where), [col])
                    except Exception as e2:                       # noqa: BLE001
                        errors[col] = f"{type(e2).__name__}: {str(e2)[:200]}"

        ordered = {
            col: sorted(self._dedupe(pairs), key=lambda x: (-x[1], x[0]))
            for col, pairs in values.items()
        }
        return ordered, errors

    @staticmethod
    def _merge_rows(values: dict[str, list[tuple[str, int]]], rows: list[dict],
                    columns: list[str]) -> None:
        """쿼리 결과를 컬럼명(대소문자 무시) 기준으로 모은다."""
        wanted = {c.upper(): c for c in columns}
        for row in rows:
            col = wanted.get(str(row.get("column_name", "")).upper())
            if col is None or row.get("val") is None:
                continue
            # ### modified: 2026.11.16 — 엑셀에 넣을 수 없는 제어문자를 여기서 미리 정리한다.
            # (DataFrame 단계에서 정리해 두면 CSV 등 다른 출력에도 안전하다)
            val = _clean_cell(str(row["val"]).strip())
            if val:
                values.setdefault(col, []).append((val, int(row.get("cnt") or 0)))

    @staticmethod
    def _dedupe(pairs: list[tuple[str, int]]) -> list[tuple[str, int]]:
        """SUBSTR(…,1,50) 절단으로 생긴 동일 값을 합산한다."""
        merged: dict[str, int] = {}
        for val, cnt in pairs:
            merged[val] = merged.get(val, 0) + cnt
        return list(merged.items())

    # -- 파티션 테이블 -------------------------------------------------------
    # ### added: 2026.12.04
    def partition_condition(self, table: str) -> str:
        """{카탈로그}.{스키마}.{테이블}$PARTITIONS 에서 파티션 범위를 찾아 WHERE 조건을 만든다.

        PARTITION_RECENT > 0 이면 최근 파티션 N개의 처음~마지막 값, 0 이면 전체 파티션의 처음~마지막 값.

        partition_value 예: {"mt":"202108"} → `mt` BETWEEN '202108' AND '202611'
        파티션 컬럼이 여러 개면 컬럼마다 조건을 만들어 AND 로 잇는다.
        """
        query = f"SELECT * FROM {self.catalog}.{table}$PARTITIONS ORDER BY partition_value"
        with self._lock:
            df = self.lakehouse.execute_pd(query=query, catalog=self.catalog)
        if df is None or len(df) == 0 or "partition_value" not in df.columns:
            raise ValueError("$PARTITIONS 에서 partition_value 를 찾지 못함")

        values: dict[str, list[str]] = {}            # 파티션 컬럼 → 파티션 값 목록
        for raw in df["partition_value"].dropna():
            info = json.loads(raw) if isinstance(raw, str) else raw
            for column, value in info.items():
                if value is not None:
                    values.setdefault(column, []).append(str(value))
        if not values:
            raise ValueError("partition_value 가 모두 비어 있음")

        conditions = []
        for column, vals in values.items():          # 처음 값 = 가장 작은 값, 마지막 값 = 가장 큰 값
            order = (lambda v: int(v)) if all(v.isdigit() for v in vals) else str   # 숫자면 숫자 크기 순서로
            vals = sorted(set(vals), key=order)
            if PARTITION_RECENT > 0:                 # 최근 파티션 N개만 (계획 단계 부하·조회량 축소)
                vals = vals[-PARTITION_RECENT:]
            first = vals[0].replace("'", "''")
            last = vals[-1].replace("'", "''")
            conditions.append(f"{_quote_identifier(column)} BETWEEN '{first}' AND '{last}'")
        return " AND ".join(conditions)

    # -- 공개 API -----------------------------------------------------------
    def collect(self, table: str, columns: list[str], where: str = "") -> dict[str, ColumnSample]:
        """테이블 1건의 컬럼별 sample_value를 만든다. where: 행 조건(파티션 조건 등, 없으면 빈 값)

        ### modified: 2026.12.04 — 파티션 조건 오류가 난 컬럼은 $PARTITIONS 로 찾은
        파티션 범위를 WHERE 조건으로 붙여 한 번 더 조회한다.
        """
        distinct, errors = self.fetch_distinct_values(table, columns, where)
        failed = [c for c in columns if _is_partition_error(errors.get(c, ""))]
        if failed and not where:
            try:
                where = self.partition_condition(table)
            except Exception as e:                                 # noqa: BLE001
                reason = f"파티션 조건 생성 실패: {type(e).__name__}: {str(e)[:150]}"
                _log(f"  ✗ {table}: {reason}")
                errors.update({c: reason for c in failed})
            else:
                _log(f"  {table}: 파티션 조건 필요 → {where} 로 다시 조회 (컬럼 {len(failed)}개)")
                retry_values, retry_errors = self.fetch_distinct_values(table, failed, where)
                distinct.update(retry_values)
                for col in failed:                                 # 재조회 결과로 오류를 바꾼다
                    errors.pop(col, None)
                errors.update(retry_errors)
        samples: dict[str, ColumnSample] = {}
        for col in columns:
            vals = distinct.get(col, [])
            selected, matched, source = select_sample_values(vals, self.terms, self.target)
            samples[col] = ColumnSample(values=selected, matched=matched,
                                        distinct=len(vals), source=source,
                                        error=errors.get(col, ""))
        return samples


class SampleValueEnricher:
    """Step 1 결과 DataFrame 에 컬럼별 sample_value를 채운다(Step 2).

        enricher = SampleValueEnricher(writer, collector, concurrency=3)
        enricher.add(record)      # 크롤링 중 테이블 단위로 쌓는다
        enricher.run()            # 크롤링이 끝난 뒤 조회해서 writer.df 를 채운다

    ### modified: 2026.11.05 — 엑셀이 아니라 writer.df(Step 1 결과 DataFrame)를 직접 채운다.
    """

    def __init__(self, writer: "ColumnSheetWriter", collector: SampleValueCollector,
                 *, concurrency: int = DEFAULT_SQL_CONCURRENCY) -> None:
        self.writer = writer
        self.collector = collector
        self.concurrency = max(1, concurrency)
        self._records: list[dict] = []
        self._lock = threading.Lock()

    def add(self, record: dict) -> None:
        with self._lock:
            self._records.append(record)

    def run(self) -> None:
        records, self._records = self._records, []
        if not records:
            _log("Step 2: 채울 테이블이 없습니다.")
            return

        total = len(records)
        _log(f"Step 2: {total} 테이블 sample_value 수집 시작 "
             f"(catalog={self.collector.catalog}, target={self.collector.target}, 동시 {self.concurrency})")

        done = 0
        failed = 0
        with ThreadPoolExecutor(max_workers=self.concurrency) as ex:
            futs = {ex.submit(self._collect_record, r): r for r in records}
            for fut in as_completed(futs):
                record = futs[fut]
                done += 1
                try:
                    samples = fut.result()
                except Exception as e:      # 한 테이블 실패가 전체를 멈추지 않도록
                    failed += 1
                    reason = f"테이블 조회 실패: {type(e).__name__}: {str(e)[:200]}"
                    _log(f"  ✗ {record['database']}.{record['table']}: {reason}")
                    # 행을 빈 채로 두면 "값이 없는 컬럼"과 구분되지 않으므로 사유를 남긴다.
                    samples = {c[0]: ColumnSample(error=reason) for c in record["columns"]}
                self.writer.apply_samples(record, samples)
                if done % 20 == 0 or done == total:
                    _log(f"  진행 {done}/{total} 테이블")
        if failed:
            _log(f"Step 2: {failed}/{total} 테이블 조회 실패 (sample_error 열 확인)")

    def _collect_record(self, record: dict) -> dict:
        # 컬럼명이 대소문자만 다른 경우는 1개로 합쳐 조회한다.
        columns = list(dict.fromkeys(c[0] for c in record["columns"]))
        return self.collector.collect(self.writer._table_key(record), columns)
        
# --------------------------------------------------------------------------
# 화면 출력 / 입력
# --------------------------------------------------------------------------
def print_catalog_tree(databases: list[dict]) -> None:
    total = sum(db.get("table_count") or 0 for db in databases)
    print(f"{'CATALOG':<16}{'TYPE':<16}{'DB':<20}{'TABLES':>8}")
    print("-" * 62)
    print("\n".join(
        f"{db['catalog']:<16}{db['catalog_type'] or '':<16}"
        f"{db['database']:<20}{db['table_count'] or 0:>8}"
        for db in databases
    ))
    print("-" * 62)
    print(f"{len(databases)} DB / {total:,} tables")


def ask_sys_cd() -> str:
    """크롤링 시작 전 시스템 코드를 입력받는다. 빈 값이면 다시 묻는다."""
    while True:
        try:
            value = input("시스템 코드(sys_cd)를 입력하세요 (예: SCM): ").strip()
        except EOFError:
            raise SystemExit("✗ sys_cd 를 입력받지 못했습니다 (표준입력 없음).")
        if value:
            return value
        print("  ! 빈 값입니다. 다시 입력해주세요.")


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Data Lake 2.0 카탈로그 크롤러 (주소는 .env 의 LAKE_BASE_URL)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--list-catalogs", action="store_true", help="카탈로그/DB 트리만 출력하고 종료")
    parser.add_argument("--catalog", nargs="+", default=None,
                        help="카탈로그 이름 (예: lake_catalog 'Data Hub'). 기본 lake_catalog")
    parser.add_argument("--all-catalogs", action="store_true", help="모든 카탈로그 대상")
    parser.add_argument("--db", nargs="+", default=None, help="DB(스키마) 이름 필터 (예: scm apc)")
    parser.add_argument("--search", default=None, help="테이블명 키워드 검색 모드")
    # ### modified: 2026.11.16 — 기본 200 → 무제한(0)
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT,
                        help="최대 테이블 수 (0=무제한, 기본 0=전부)")
    parser.add_argument("--page-size", type=int, default=100, help="API 페이지 크기 (기본 100)")
    parser.add_argument("--concurrency", type=int, default=DEFAULT_CONCURRENCY,
                        help=f"동시 요청 수 (기본 {DEFAULT_CONCURRENCY})")
    parser.add_argument("--out", default=None, help="출력 파일 접두어 (기본 out/datalake_<timestamp>)")
    parser.add_argument("--browser", choices=["auto", "chrome", "msedge", "chromium"], default="auto")
    parser.add_argument("--headed", action="store_true", help="브라우저 창 표시 (SSO 문제 디버깅용)")
    parser.add_argument("--quiet", action="store_true")
    add_sample_args(parser)                                    # ### added: 2026.11.05
    return parser


# ### modified: 2026.11.05 — Step 2(sample_values)는 기본 실행, --no-sample 로 끈다.
def add_sample_args(parser: argparse.ArgumentParser) -> None:
    g = parser.add_argument_group("Step 2: sample_values (기본 실행, LakeHouse 조회)")
    g.add_argument("--no-sample", dest="sample", action="store_false",
                   help="Step 2(sample_values)를 건너뛰고 Step 1 컬럼정보만 만든다.")
    g.add_argument("--sample-keywords", default=None, metavar="PATH",
                   help="keywords 파일(탭 구분 txt 또는 csv). 열: keyword, equivalent_terms. "
                        "기본: keywords.txt 자동 탐색")
    g.add_argument("--sample-env-file", default=None, metavar="PATH",
                   help="LAKEHOUSE_* 키가 있는 .env (기본: .env 자동 탐색 → 환경변수)")
    g.add_argument("--sample-catalog", default="lake_catalog",
                   help="LakeHouse catalog (기본: lake_catalog)")
    g.add_argument("--sample-size", type=int, default=DEFAULT_SAMPLE_SIZE,
                   help=f"컬럼당 최종 sample_value 개수 (기본 {DEFAULT_SAMPLE_SIZE})")
    g.add_argument("--sample-top-n", type=int, default=DEFAULT_TOP_N,
                   help=f"컬럼당 조회할 최대 고유값 수, 빈도순 (기본 {DEFAULT_TOP_N})")
    g.add_argument("--sample-scan-limit", type=int, default=DEFAULT_SCAN_LIMIT,
                   help=f"컬럼당 읽을 최대 행 수 (기본 {DEFAULT_SCAN_LIMIT})")
    g.add_argument("--sample-concurrency", type=int, default=DEFAULT_SQL_CONCURRENCY,
                   help="처리 worker 수. lakes SDK 세션 공유 때문에 실제 SQL은 1건씩 실행된다.")


def make_sample_enricher(args: argparse.Namespace, writer: "ColumnSheetWriter"):
    """### modified: 2026.11.05 — Step 2 수집기를 만든다.

    초기화에 실패해도 죽지 않고 None 을 돌려준다(Step 1 컬럼정보 엑셀은 그대로 만든다).
    Step 1 결과는 writer.df(DataFrame)에 있으므로 엑셀을 다시 읽지 않는다.
    """
    if not args.sample:
        _log("Step 2: --no-sample → sample_values 생략")
        writer.sample_skip_reason = "--no-sample 지정"
        return None
    try:
        keywords_path = args.sample_keywords or str(find_keywords_file())
        terms = load_keywords(keywords_path)
        collector = SampleValueCollector(catalog=args.sample_catalog, terms=terms,
                                         target=args.sample_size, top_n=args.sample_top_n,
                                         scan_limit=args.sample_scan_limit,
                                         env_file=args.sample_env_file)
        collector.lakehouse          # 접속 정보 확인은 미리 해둔다(크롤링 전에 실패를 아는 편이 낫다)
    except Exception as e:          # 경로/접속 문제로 Step 1 컬럼정보까지 버리지 않는다
        reason = f"{type(e).__name__}: {e}"
        writer.sample_skip_reason = reason      # 결과 파일에도 남긴다
        _log(f"! Step 2 건너뜀 — {reason}")
        _log("  (sample_values 없이 컬럼정보 엑셀만 저장합니다. --no-sample 로 조용히 끌 수 있습니다.)")
        return None
    _log(f"Step 2 활성: keywords={keywords_path}, 표현 {len(terms)}개, "
         f"컬럼당 최대 {args.sample_size}개")
    return SampleValueEnricher(writer, collector, concurrency=args.sample_concurrency)
    
def select_databases(databases: list[dict], args: argparse.Namespace,
                     tree: list[dict]) -> list[dict] | None:
    """--catalog / --db 조건에 맞는 DB 만 고른다. 못 찾으면 None."""
    if args.all_catalogs:
        selected = databases
    else:
        names = args.catalog or ["lake_catalog"]
        selected = [db for db in databases
                    if db["catalog"] in names or db["catalog_type"] in names]
        if not selected:
            available = sorted({f"{c['name']}({c['type']})" for c in tree})
            _log(f"✗ 카탈로그를 찾을 수 없습니다: {names}. 사용 가능: {', '.join(available)}")
            return None

    if args.db:
        selected = [db for db in selected
                    if db["database_name"] in args.db or db["database"] in args.db]
        if not selected:
            _log(f"✗ DB 필터 결과 없음: {args.db}")
            return None
    return selected


def find_catalog_urn(tree: list[dict], name: str) -> str | None:
    match = next((c for c in tree if name in (c.get("name"), c.get("type"))), None)
    return match["urn"] if match else None


def output_path(out: str | None) -> Path:
    """--out 접두어(없으면 out/datalake_<시각>) + _columns_info.xlsx"""
    prefix = out or Path(__file__).resolve().parent / "out" / f"datalake_{datetime.now():%Y%m%d_%H%M%S}"
    return Path(f"{prefix}_columns_info.xlsx")


async def run(args: argparse.Namespace) -> int:
    if not LAKE_BASE_URL:
        _log("✗ LAKE_BASE_URL 이 없습니다. .env 에 LAKE_BASE_URL=https://<data-lake-host> 를 적어 주세요.")
        return 2
    # 크롤링 전에 시스템 코드를 받아둔다 (트리 확인만 할 때는 묻지 않는다).
    sys_cd = "" if args.list_catalogs else ask_sys_cd()

    async with DatalakeCrawler(
        browser=args.browser,
        headless=not args.headed,
        page_size=args.page_size,
        concurrency=args.concurrency,
        verbose=not args.quiet,
    ) as crawler:
        tree = await crawler.get_catalog_tree()
        databases = crawler.flatten_databases(tree)

        if args.list_catalogs:
            print_catalog_tree(databases)
            return 0

        if args.search:
            # 검색 모드: 검색된 테이블 메타를 바로 크롤한다.
            catalog_urn = None
            if not args.all_catalogs and args.catalog:
                catalog_urn = find_catalog_urn(tree, args.catalog[0])
            _log(f"키워드 검색: '{args.search}'")
            metas = await crawler.search_tables(args.search, catalog_urn=catalog_urn,
                                                limit=args.limit)
            with _sheet_writer(sys_cd, args) as (writer, enricher):
                await crawler.crawl_metas(metas, limit=args.limit,
                                          on_table=_on_table(writer, enricher))
                _run_enricher(enricher)
        else:
            targets = select_databases(databases, args, tree)
            if targets is None:
                return 2
            _log(f"대상: {len(targets)} DB / 최대 {args.limit or '무제한'} 테이블")
            with _sheet_writer(sys_cd, args) as (writer, enricher):
                await crawler.crawl(targets, limit=args.limit,
                                    on_table=_on_table(writer, enricher))
                _run_enricher(enricher)

    _log(f"크롤링: 테이블 {writer.n_tables} / 컬럼 {writer.n_columns}")
    _log(f"Step 2: sample_values 채움 {writer.n_sampled} 테이블")
    # ### modified: 2026.11.16 — 저장에 실패했는데 "완료"로 보고하지 않는다.
    if not writer.saved:
        _log(f"✗ 엑셀 저장 실패: {writer.path}")
        _log(f"  사유: {writer.save_error}")
        return 1
    _log(f"완료: {writer.path}")
    return 0
    
# ### modified: 2026.11.05 — Step 1(DataFrame) → Step 2 → 엑셀 저장 순서로 엮는다.
@contextlib.contextmanager
def _sheet_writer(sys_cd: str, args: argparse.Namespace):
    """ColumnSheetWriter + (옵션) SampleValueEnricher 를 함께 여닫는다.

    엑셀은 with 블록이 끝날 때 한 번만 저장된다.
    Step 1 결과는 writer.df 에 있고, Step 2 는 그 DataFrame 을 그대로 입력으로 쓴다
    (Step 1 결과 엑셀은 암호화되어 다시 읽을 수 없으므로 파일을 재조회하지 않는다).
    """
    writer = ColumnSheetWriter(output_path(args.out), sys_cd=sys_cd)
    try:
        yield writer, make_sample_enricher(args, writer)
    finally:
        writer.close()


def _on_table(writer: ColumnSheetWriter, enricher: SampleValueEnricher | None):
    """테이블 1건마다 엑셀에 쓰고, Step 2가 켜져 있으면 수집 목록에 쌓는다."""
    def callback(record: dict) -> None:
        writer.write_table(record)
        if enricher:
            enricher.add(record)
    return callback


def _run_enricher(enricher: SampleValueEnricher | None) -> None:
    """엑셀에 테이블을 다 쓴 뒤 sample_value를 채운다(Step 2)."""
    if enricher:
        enricher.run()


def main() -> None:
    # Windows 콘솔(cp949)에서 한글/특수문자 출력 시 깨지지 않도록
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    args = build_parser().parse_args()
    try:
        raise SystemExit(asyncio.run(run(args)))
    except KeyboardInterrupt:
        _log("중단됨")
        raise SystemExit(130)


if __name__ == "__main__":
    start = time.perf_counter()
    main()
    print(f"총 소요 시간: {format_elapsed(time.perf_counter() - start)}")


