"""
run_rewriter_tests.py

SQL Rewriter 로컬 회귀 테스트. Swagger 대신 테스트셋 전체를 API 로 호출하고
예상 결과와 비교한다. 표준 라이브러리만 사용하므로 설치할 패키지가 없다.

입력 파일 (둘 다 {json} 줄바꿈 {json} ... 형식, 같은 순서로 1:1 대응)
    test_set.txt         요청 JSON. 그대로 API 에 보낸다
    test_set_result.txt  예상 응답 JSON. 읽기만 하고 수정하지 않는다

사용법
    # 두 파일이 올바르게 읽히고 짝이 맞는지만 확인 (서버 호출 없음)
    python run_rewriter_tests.py --dry-run

    # app.py 를 자동으로 띄우고 -> 전체 테스트 -> 자동 종료
    python run_rewriter_tests.py --app app.py

    # 이미 띄워 둔 서버로 테스트
    python run_rewriter_tests.py

    # 3번, 7번 케이스만
    python run_rewriter_tests.py --app app.py --only 3,7

종료 코드: 0 = 전부 통과, 1 = 실패 있음, 2 = 실행 자체가 안 됨
"""

from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, List, Optional, Set, Tuple
from urllib.parse import urlsplit

# =============================================================================
# 설정
# =============================================================================

DEFAULT_URL = "http://127.0.0.1:5000/api/v1/sql-rewriter/rewrite"
DEFAULT_TESTSET = "test_set.txt"
DEFAULT_EXPECTED = "test_set_result.txt"

# API 키는 코드에 적지 않고 환경변수로 받는다 (X-API-Key 헤더로 전송)
API_KEY = os.environ.get("REWRITER_API_KEY", "").strip()

# 요청 JSON 에서 SQL 이 들어 있는 키 (화면 표시용)
REQUEST_SQL_KEY = "sql_query"

# 실행할 때마다 값이 달라져서 비교하면 안 되는 응답 키. 예: {"timestamp", "elapsed_ms"}
IGNORE_KEYS: Set[str] = set()


class SetupError(Exception):
    """테스트를 시작할 수 없는 문제 (파일 형식, 서버 미기동 등)."""


# =============================================================================
# 1. 테스트셋 읽기
# =============================================================================

@dataclass
class Case:
    no: int
    title: str          # JSON 앞에 적어 둔 제목이 있으면 그것, 없으면 SQL 앞부분
    line: int           # test_set.txt 의 줄 번호
    expected_line: int  # test_set_result.txt 의 줄 번호
    request: dict
    expected: dict


def read_text(path: Path) -> str:
    raw = path.read_bytes()
    for encoding in ("utf-8-sig", "cp949"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise SetupError(f"{path} 의 인코딩을 읽을 수 없습니다 (UTF-8 또는 CP949 필요)")


def parse_json_objects(text: str) -> List[Tuple[int, str, dict]]:
    """{json} 줄바꿈 {json} ... 을 [(줄번호, 앞에 적힌 제목, dict)] 로 읽는다.

    JSON 하나가 여러 줄이어도, SQL 문자열 안에 실제 줄바꿈이 있어도 읽는다.
    """
    decoder = json.JSONDecoder(strict=False)
    out: List[Tuple[int, str, dict]] = []
    pos = 0
    while True:
        start = text.find("{", pos)
        between = text[pos:] if start < 0 else text[pos:start]
        title = between.strip().strip(",[]").strip()
        if '"' in title or "}" in title:
            line = text.count("\n", 0, pos) + 1
            raise SetupError(
                f"{line}번째 줄 근처: JSON 바깥에 해석할 수 없는 내용이 있습니다 "
                f"(중괄호 짝을 확인하세요): {title[:80]!r}"
            )
        if start < 0:
            return out
        line = text.count("\n", 0, start) + 1
        try:
            obj, pos = decoder.raw_decode(text, start)
        except json.JSONDecodeError as e:
            raise SetupError(
                f"{line}번째 줄에서 시작하는 {len(out) + 1}번째 JSON 이 잘못되었습니다: "
                f"{e.msg} ({e.lineno}번째 줄 {e.colno}번째 글자)"
            ) from e
        out.append((line, title, obj))


def read_records(path: Path) -> List[Tuple[int, str, dict]]:
    if not path.is_file():
        raise SetupError(f"{path} 파일이 없습니다")
    try:
        records = parse_json_objects(read_text(path))
    except SetupError as e:
        raise SetupError(f"{path}: {e}") from e
    if not records:
        raise SetupError(f"{path} 에 JSON 이 없습니다")
    return records


def load_cases(testset: Path, expected: Path) -> List[Case]:
    requests, answers = read_records(testset), read_records(expected)
    if len(requests) != len(answers):
        raise SetupError(
            f"두 파일의 건수가 다릅니다: {testset} {len(requests)}건, "
            f"{expected} {len(answers)}건. 같은 순서로 1:1 이어야 합니다."
        )
    cases = []
    for no, (request, answer) in enumerate(zip(requests, answers), 1):
        line, title, body = request
        expected_line, _, expected_body = answer
        if not expected_body:      # {} 는 무엇과 비교해도 통과하므로 막는다
            raise SetupError(f"{expected} {expected_line}번째 줄: 예상 결과가 비어 있습니다")
        cases.append(Case(
            no=no,
            title=title or str(body.get(REQUEST_SQL_KEY, "")),
            line=line,
            expected_line=expected_line,
            request=body,
            expected=expected_body,
        ))
    return cases


def pairing_problem(case: Case) -> str:
    """요청과 예상 결과의 user_id 가 다르면 순서가 밀렸을 가능성이 크다."""
    want, got = case.request.get("user_id"), case.expected.get("user_id")
    if want is None or got is None or want == got:
        return ""
    return f"요청 user_id={want!r}, 예상 결과 user_id={got!r} - 두 파일의 순서를 확인하세요"


# =============================================================================
# 2. 비교
# =============================================================================

# 공백/줄바꿈 차이만 무시한다. 문자열 값, 대소문자, 주석, 힌트는 그대로 비교한다.
_TOKEN = re.compile(
    r"""
      [nN]?[qQ]'(?:\[.*?\]|\{.*?\}|\(.*?\)|<.*?>)'   # Oracle q'[...]'
    | '(?:[^']|'')*'                                  # 문자열
    | "[^"]*"                                         # 따옴표 식별자
    | --[^\n]*                                        # 한 줄 주석
    | /\*.*?\*/                                       # 블록 주석 / 힌트
    | [\w$#]+
    | <=|>=|<>|!=|\|\||:=|=>
    | \S
    """,
    re.VERBOSE | re.DOTALL,
)

_LINE_BREAK_BEFORE = {
    "SELECT", "FROM", "WHERE", "GROUP", "HAVING", "ORDER", "UNION", "INTERSECT",
    "MINUS", "WITH", "JOIN", "LEFT", "RIGHT", "INNER", "FULL", "CROSS", "ON",
    "AND", "OR", "FETCH", "CONNECT", "START",
}


def tokenize(sql: str) -> List[str]:
    return [m.group(0).rstrip() for m in _TOKEN.finditer(sql)]


def same_sql(expected: str, actual: str, strict: bool) -> bool:
    if strict:
        return expected == actual
    return tokenize(expected) == tokenize(actual)


def to_lines(sql: str) -> List[str]:
    """한 줄짜리 긴 SQL 도 차이를 읽을 수 있도록 절 단위로 줄을 나눈다 (표시 전용)."""
    lines: List[List[str]] = [[]]
    for token in tokenize(sql):
        if token.upper() in _LINE_BREAK_BEFORE and lines[-1]:
            lines.append([])
        lines[-1].append(token)
        if token == "," or token.startswith("--"):
            lines.append([])
    return [" ".join(line) for line in lines if line]


def sql_diff(expected: str, actual: str, strict: bool) -> str:
    if strict and tokenize(expected) == tokenize(actual):
        return "    공백/줄바꿈만 다릅니다 (--strict)"
    diff = difflib.unified_diff(to_lines(expected), to_lines(actual), lineterm="", n=2)
    # 앞의 두 줄은 파일명 헤더. "---" 로 거르면 삭제된 "-- 주석" 줄까지 사라진다
    body = [line for line in list(diff)[2:] if not line.startswith("@@")]
    return "\n".join("    " + line for line in body)


def is_sql(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    words = [t for t in tokenize(value) if t != "(" and not t.startswith(("--", "/*"))]
    return len(words) > 1 and words[0].upper() in ("SELECT", "WITH")


def short_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def compare(want: Any, got: Any, strict: bool, path: str = "") -> List[str]:
    """예상 JSON 에 적힌 항목을 모두 비교해 차이 목록을 돌려준다. SQL 은 공백을 무시한다."""
    where = path or "응답"
    if isinstance(want, dict) and isinstance(got, dict):
        problems: List[str] = []
        for key, value in want.items():
            if key in IGNORE_KEYS:
                continue
            child = f"{path}.{key}" if path else key
            if key not in got:
                problems.append(f"    {child}: 응답에 없는 항목입니다 (예상: {short_json(value)[:300]})")
            else:
                problems.extend(compare(value, got[key], strict, child))
        return problems
    if isinstance(want, list) and isinstance(got, list) and len(want) == len(got):
        return [
            problem
            for i, (w, g) in enumerate(zip(want, got))
            for problem in compare(w, g, strict, f"{path}[{i}]")
        ]
    if is_sql(want) and isinstance(got, str):
        if same_sql(want, got, strict):
            return []
        return [f"    {where}: SQL 이 다릅니다  (- 예상 / + 실제)\n" + sql_diff(want, got, strict)]
    if type(want) is type(got) and want == got:
        return []
    return [f"    {where}: 값이 다릅니다\n    - {short_json(want)}\n    + {short_json(got)}"]


def judge(case: Case, status: int, body: Any, strict: bool) -> Tuple[bool, str]:
    """(통과 여부, 실패 사유)"""
    problems = compare(case.expected, body, strict)
    if problems and status >= 400:
        text = body if isinstance(body, str) else short_json(body)
        problems.append(f"    HTTP {status}: {text[:1000]}")
    return not problems, "\n".join(problems)


def readable(value: Any) -> str:
    """리포트용: JSON 을 펼쳐 쓰고, SQL 안의 줄바꿈도 실제 줄바꿈으로 보여 준다."""
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, indent=2).replace("\\n", "\n")


# =============================================================================
# 3. 서버 호출 / 기동
# =============================================================================

# 사내 프록시 환경변수가 있어도 로컬 서버로 바로 접속한다
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def call_api(url: str, payload: dict, timeout: float) -> Tuple[int, Any]:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "X-API-Key": API_KEY},
        method="POST",
    )
    try:
        with _OPENER.open(request, timeout=timeout) as response:
            status, raw = response.status, response.read()
    except urllib.error.HTTPError as e:     # 4xx / 5xx 도 검증 대상이다
        status, raw = e.code, e.read()
    text = raw.decode("utf-8", errors="replace")
    try:
        return status, json.loads(text)
    except json.JSONDecodeError:
        return status, text


def port_open(url: str) -> bool:
    parts = urlsplit(url)
    port = parts.port or (443 if parts.scheme == "https" else 80)
    try:
        with socket.create_connection((parts.hostname, port), timeout=1):
            return True
    except OSError:
        return False


class AppServer:
    """python app.py 를 띄우고, 테스트가 끝나면 자식 프로세스까지 종료한다."""

    def __init__(self, app: Path, url: str, log_path: Path, wait: float):
        self.app, self.url, self.log_path, self.wait = app, url, log_path, wait
        self.process: Optional[subprocess.Popen] = None

    def __enter__(self) -> "AppServer":
        if not self.app.is_file():
            raise SetupError(f"{self.app} 파일이 없습니다")
        if port_open(self.url):
            raise SetupError(
                f"{self.url} 포트를 이미 다른 프로세스가 쓰고 있습니다. 수정 전 코드로 떠 있는 "
                "서버일 수 있으니 종료 후 다시 실행하거나, 그 서버로 테스트하려면 --app 을 빼세요."
            )
        with open(self.log_path, "wb") as log:
            self.process = subprocess.Popen(
                [sys.executable, self.app.name],
                cwd=str(self.app.resolve().parent),
                stdout=log,
                stderr=subprocess.STDOUT,
                env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                start_new_session=(os.name != "nt"),
            )
        try:
            self._wait_until_ready()
        except BaseException:
            self._stop()
            raise
        return self

    def _wait_until_ready(self) -> None:
        deadline = time.monotonic() + self.wait
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise SetupError("app.py 가 바로 종료되었습니다.\n" + self._log_tail())
            if port_open(self.url):
                return
            time.sleep(0.3)
        raise SetupError(f"{self.wait:.0f}초 안에 서버가 뜨지 않았습니다.\n" + self._log_tail())

    def _log_tail(self) -> str:
        text = self.log_path.read_text(encoding="utf-8", errors="replace")
        return f"[{self.log_path}]\n" + "\n".join(text.splitlines()[-20:])

    def _stop(self) -> None:
        if self.process is None:
            return
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(self.process.pid)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        else:
            try:
                os.killpg(self.process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        self.process.wait()

    def __exit__(self, *exc_info) -> None:
        self._stop()


# =============================================================================
# 4. 실행
# =============================================================================

def label(case: Case) -> str:
    title = " ".join(case.title.split())
    title = title[:60] + ("..." if len(title) > 60 else "")
    return f"#{case.no} {title} ({case.line}번째 줄)"


def dry_run(cases: List[Case]) -> int:
    suspicious = 0
    for case in cases:
        print(label(case))
        print(f"    요청 키: {list(case.request)}")
        print(f"    예상 결과({case.expected_line}번째 줄) 키: {list(case.expected)}")
        problem = pairing_problem(case)
        if problem:
            suspicious += 1
            print(f"    !! {problem}")
    print(f"\n총 {len(cases)}건, 짝이 의심되는 케이스 {suspicious}건")
    return 1 if suspicious else 0


def run_cases(cases: List[Case], args: argparse.Namespace) -> int:
    failures: List[str] = []
    for case in cases:
        try:
            status, body = call_api(args.url, case.request, args.timeout)
        except OSError as e:                # 연결 끊김, 타임아웃
            ok, reason, body = False, f"    호출 실패: {e}", None
        else:
            ok, reason = judge(case, status, body, args.strict)

        print(f"{'PASS' if ok else 'FAIL'}  {label(case)}")
        if ok:
            continue
        problem = pairing_problem(case)
        if problem:
            reason += f"\n    참고: {problem}"
        print(reason + "\n")
        failures.append("\n".join([
            f"===== {label(case)} =====",
            reason,
            "",
            "[요청 SQL]", str(case.request.get(REQUEST_SQL_KEY)),
            "",
            "[예상 응답]", readable(case.expected),
            "",
            "[실제 응답]", readable(body),
            "",
        ]))

    summary = f"총 {len(cases)}건 / 통과 {len(cases) - len(failures)} / 실패 {len(failures)}"
    Path(args.report).write_text(
        "\n".join([time.strftime("%Y-%m-%d %H:%M:%S"), summary, "", *failures]),
        encoding="utf-8",
    )
    print("\n" + summary)
    if failures:
        print(f"실패 상세(예상/실제 응답 전문): {args.report}")
    return 1 if failures else 0


def select_cases(cases: List[Case], only: Optional[str]) -> List[Case]:
    if not only:
        return cases
    try:
        wanted = {int(n) for n in only.split(",") if n.strip()}
    except ValueError:
        raise SetupError("--only 에는 번호를 쉼표로 적어 주세요. 예: --only 3,7") from None
    unknown = wanted - {c.no for c in cases}
    if unknown or not wanted:
        raise SetupError(f"없는 케이스 번호입니다: {sorted(unknown)} (전체 {len(cases)}건)")
    return [c for c in cases if c.no in wanted]


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")

    parser = argparse.ArgumentParser(description="SQL Rewriter 로컬 회귀 테스트")
    parser.add_argument("testset", nargs="?", default=DEFAULT_TESTSET, help="요청 JSON 파일")
    parser.add_argument("--expected", default=DEFAULT_EXPECTED, help="예상 응답 JSON 파일")
    parser.add_argument("--app", help="자동으로 띄울 app.py 경로 (생략하면 떠 있는 서버 사용)")
    parser.add_argument("--url", default=DEFAULT_URL)
    parser.add_argument("--only", help="실행할 케이스 번호. 예: 3,7")
    parser.add_argument("--strict", action="store_true", help="공백/줄바꿈까지 완전히 같은지 비교")
    parser.add_argument("--dry-run", action="store_true", help="호출 없이 테스트셋 인식 결과만 출력")
    parser.add_argument("--timeout", type=float, default=30, help="케이스당 제한 시간(초)")
    parser.add_argument("--wait", type=float, default=60, help="app.py 기동 대기 시간(초)")
    parser.add_argument("--report", default="rewriter_test_report.txt")
    args = parser.parse_args()

    try:
        inputs = {Path(args.testset).resolve(), Path(args.expected).resolve()}
        if Path(args.report).resolve() in inputs:
            raise SetupError("--report 가 입력 파일과 같습니다. 다른 이름을 지정하세요.")
        cases = select_cases(load_cases(Path(args.testset), Path(args.expected)), args.only)
        if args.dry_run:
            return dry_run(cases)
        if args.app:
            log_path = Path("rewriter_test_app.log").resolve()
            with AppServer(Path(args.app), args.url, log_path, args.wait):
                return run_cases(cases, args)
        if not port_open(args.url):
            raise SetupError(f"{args.url} 에 접속할 수 없습니다. 서버를 띄우거나 --app app.py 를 붙이세요.")
        print("안내: 이미 떠 있는 서버로 테스트합니다. 코드 수정 후 재시작했는지 확인하세요.\n")
        return run_cases(cases, args)
    except SetupError as e:
        print(f"[실행 불가] {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
