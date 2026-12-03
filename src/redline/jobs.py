"""화면에서 시작한 실행을 백그라운드 스레드로 돌리고, 진행 기록을 화면이 읽을 수 있게 보관합니다."""
from __future__ import annotations

import threading
import traceback
from dataclasses import dataclass, field
from typing import Any, Callable


@dataclass
class Job:
    job_id: str
    kind: str                                   # run | approve | monitor
    events: list = field(default_factory=list)  # 진행 기록 (EventSink.events 와 같은 리스트)
    result: Any = None
    error: str = ""
    done: bool = False
    thread: threading.Thread | None = None


JOBS: dict[str, Job] = {}
_lock = threading.Lock()


def start(job_id: str, kind: str, fn: Callable[[], Any], events: list | None = None) -> Job:
    job = Job(job_id, kind, events if events is not None else [])

    def work():
        try:
            job.result = fn()
        except Exception as e:  # 화면에 그대로 보여 줍니다.
            job.error = f"{type(e).__name__}: {e}"
            traceback.print_exc()
        finally:
            job.done = True

    job.thread = threading.Thread(target=work, name=f"redline-{kind}-{job_id}", daemon=True)
    with _lock:
        JOBS[job_id] = job
    job.thread.start()
    return job


def get(job_id: str | None) -> Job | None:
    return JOBS.get(job_id) if job_id else None
