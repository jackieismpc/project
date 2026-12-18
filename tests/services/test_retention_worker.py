"""后台保留策略调度。"""

import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from gelinspect.app_context import AppContext
from gelinspect.services import retention_worker


def test_worker_stays_idle_when_disabled_and_retries_failure_then_tracks_changes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = SimpleNamespace(retention_days=None)
    engine = SimpleNamespace(active_experiment_id=None)
    context = cast(
        "AppContext",
        SimpleNamespace(
            settings=settings,
            config=SimpleNamespace(data_dir=tmp_path, video=SimpleNamespace(device="")),
            database=SimpleNamespace(wal_checkpoint=lambda: None),
            engine=engine,
        ),
    )
    calls: list[int] = []
    done = threading.Event()

    def run(
        _context: AppContext,
        days: int,
        _now: object,
        *,
        stop_event: threading.Event | None = None,
    ) -> None:
        assert stop_event is not None
        calls.append(days)
        if len(calls) == 1:
            raise RuntimeError("temporary audit failure")
        if days == 3:
            done.set()

    monkeypatch.setattr(retention_worker, "run_retention", run)
    worker = retention_worker.RetentionWorker(context, interval_s=0.02)
    assert worker._thread.daemon is True
    worker.start()
    try:
        time.sleep(0.05)
        assert calls == []
        settings.retention_days = 2
        deadline = time.monotonic() + 3
        while len(calls) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert calls == [2, 2]
        # 有试验在运行时必须跳过清理，试验结束后补跑
        engine.active_experiment_id = "EXP-RUNNING"
        settings.retention_days = 3
        time.sleep(0.06)
        assert calls == [2, 2]
        engine.active_experiment_id = None
        assert done.wait(3)
        assert calls == [2, 2, 3]
    finally:
        worker.stop()
