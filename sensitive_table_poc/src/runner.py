"""테이블을 스레드 여러 개로 처리하되, 메모리에는 일부만 올리는 도우미.

크롤링 결과의 테이블을 한꺼번에 메모리에 올리면 큰 스키마에서 수백 MB를 쓴다.
bounded_map()은 테이블을 하나씩 꺼내 처리 대기열에 넣고, 대기열에는 정해진 개수만 둔다.
"""
from __future__ import annotations

import logging
import os
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

log = logging.getLogger(__name__)


def bounded_map(fn, items, workers: int, stop_event=None, max_pending: int | None = None):
    """items를 하나씩 꺼내 fn(item)을 workers개 스레드로 실행하고, 끝난 Future를 끝난 순서대로 돌려준다.

    - 처리 중 + 대기 중인 항목은 최대 max_pending개(기본 workers × 2)만 메모리에 둔다
    - stop_event가 설정되면 새 항목을 넣지 않고, 진행 중인 작업은 기다리지 않고 바로 끝낸다
      (1초마다 중지 여부를 확인한다)
    """
    max_pending = max_pending or workers * 2
    stopped = (lambda: stop_event.is_set()) if stop_event is not None else (lambda: False)
    items = iter(items)
    exhausted = False
    pending = set()
    ex = ThreadPoolExecutor(max_workers=workers)
    try:
        while True:
            while not exhausted and len(pending) < max_pending and not stopped():   # 빈 자리만큼 채운다
                try:
                    item = next(items)
                except StopIteration:
                    exhausted = True
                    break
                pending.add(ex.submit(fn, item))
            if not pending or stopped():
                break
            finished, pending = wait(pending, timeout=1, return_when=FIRST_COMPLETED)
            yield from finished
    finally:
        # 시작 안 한 작업은 취소하고, 진행 중인 작업은 기다리지 않는다
        ex.shutdown(wait=False, cancel_futures=True)


def memory_mb() -> float | None:
    """현재 프로세스의 메모리 사용량(MB). 알 수 없으면 None. (서버 메모리 확인용 로그)"""
    try:
        import psutil
        return psutil.Process(os.getpid()).memory_info().rss / 2**20
    except Exception:
        pass
    try:                                   # 리눅스: 현재 사용량
        with open("/proc/self/status", encoding="ascii") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024
    except Exception:
        pass
    return None


def log_memory(stage: str) -> None:
    mb = memory_mb()
    if mb is not None:
        log.info("메모리 사용량 [%s] %.0f MB", stage, mb)
