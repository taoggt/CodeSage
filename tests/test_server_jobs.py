"""任务与 SSE 测试：创建 → 实时事件 → 终态 → 取消/并发闸门。"""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from codesage.core.config import Settings
from codesage.server.jobs import Job, JobEvent, JobManager
from codesage.server.sse import stream_job_events


def _wait(client: TestClient, job_id: str, timeout: float = 60.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        snapshot = client.get(f"/api/jobs/{job_id}").json()
        if snapshot["status"] in ("done", "failed", "cancelled"):
            return snapshot
        time.sleep(0.05)
    raise AssertionError(f"任务超时未结束：{job_id}")


def test_review_job_lifecycle(client: TestClient, workspace: Path) -> None:
    created = client.post(
        "/api/jobs", json={"target": str(workspace), "use_llm": False}
    )
    assert created.status_code == 202
    job_id = created.json()["job_id"]

    snapshot = _wait(client, job_id)
    assert snapshot["status"] == "done", snapshot.get("error")
    assert snapshot["phase"] == "persist"
    assert snapshot["counters"]["files"] == 2

    review_id = snapshot["result"]["review_id"]
    assert review_id
    detail = client.get(f"/api/reviews/{review_id}")
    assert detail.status_code == 200
    assert detail.json()["metadata"]["profile"] == "full"
    assert detail.json()["metadata"]["files"]


def test_sse_replays_events_and_closes(client: TestClient, workspace: Path) -> None:
    job_id = client.post(
        "/api/jobs", json={"target": str(workspace), "use_llm": False}
    ).json()["job_id"]
    _wait(client, job_id)

    with client.stream("GET", f"/api/jobs/{job_id}/events") as response:
        assert response.headers["content-type"].startswith("text/event-stream")
        text = "".join(response.iter_text())

    assert "event: snapshot" in text
    assert "event: scan" in text
    assert "event: static_done" in text
    assert "event: end" in text
    # 回放不应重复：同一个 seq 只出现一次
    ids = [line.split(": ")[1] for line in text.splitlines() if line.startswith("id: ")]
    assert len(ids) == len(set(ids))


def test_cancel_finished_job_returns_409(client: TestClient, workspace: Path) -> None:
    job_id = client.post(
        "/api/jobs", json={"target": str(workspace), "use_llm": False}
    ).json()["job_id"]
    _wait(client, job_id)
    response = client.post(f"/api/jobs/{job_id}/cancel")
    assert response.status_code == 409
    assert response.json()["code"] == "job_finished"


def test_concurrency_limit_returns_429(client: TestClient, workspace: Path) -> None:
    settings = client.app.state.settings
    settings.server.max_review_jobs = 1

    manager = client.app.state.jobs
    busy = Job(
        id="busy00000000",
        kind="review",
        params={},
        workspace=str(workspace),
        status="running",
    )
    manager._jobs[busy.id] = busy

    response = client.post(
        "/api/jobs", json={"target": str(workspace), "use_llm": False}
    )
    assert response.status_code == 429
    assert response.json()["code"] == "busy"
    assert response.headers.get("retry-after")


def test_unknown_job_404(client: TestClient) -> None:
    assert client.get("/api/jobs/not-exist").status_code == 404
    assert client.get("/api/jobs/not-exist/events").status_code == 404


def test_invalid_target_is_rejected_before_queueing(
    client: TestClient, tmp_path: Path
) -> None:
    response = client.post(
        "/api/jobs", json={"target": str(tmp_path / "nope"), "use_llm": False}
    )
    assert response.status_code in (403, 404)


# ------------------------------------------------------------ 实时推送


def _make_job(tmp_path: Path, job_id: str) -> Job:
    return Job(id=job_id, kind="review", params={}, workspace=str(tmp_path))


def test_publish_wakes_idle_loop_without_waiting_for_heartbeat(
    settings: Settings, tmp_path: Path
) -> None:
    """工作线程 publish 后，订阅者必须立刻被唤醒。

    回归点：若退化回"在工作线程里直接 queue.put_nowait()"，唤醒走的是
    loop.call_soon，它不写 self-pipe，空闲的 loop 要等到 timeout 才醒。
    这里超时设成 5s，用 1s 阈值把两条路径区分开。
    """
    manager = JobManager(settings)
    job = _make_job(tmp_path, "push00000000")

    async def scenario() -> tuple[float, JobEvent]:
        manager.bind_loop(asyncio.get_running_loop())
        queue = manager.subscribe(job)
        threading.Thread(
            target=lambda: manager.publish(job, "scan", {"files": 1}),
            daemon=True,
        ).start()
        started = time.perf_counter()
        item = await asyncio.wait_for(queue.get(), timeout=5.0)
        return time.perf_counter() - started, item

    try:
        elapsed, item = asyncio.run(scenario())
    finally:
        manager.shutdown()

    assert item.type == "scan"
    assert item.payload == {"files": 1}
    assert item.seq == 1
    assert elapsed < 1.0, (
        f"事件未被 self-pipe 唤醒，耗时 {elapsed:.2f}s（疑似退化成定时器唤醒）"
    )


def test_sse_pushes_live_frame_before_heartbeat(
    settings: Settings, tmp_path: Path
) -> None:
    """端到端：任务还在跑时（不是回放），事件应立刻变成一帧 SSE。"""
    manager = JobManager(settings)
    job = _make_job(tmp_path, "live00000000")

    async def scenario() -> tuple[float, str]:
        manager.bind_loop(asyncio.get_running_loop())
        frames = stream_job_events(job, manager, heartbeat=5.0)
        await frames.__anext__()  # retry: 3000
        await frames.__anext__()  # snapshot
        threading.Thread(
            target=lambda: manager.publish(job, "scan", {"files": 3}),
            daemon=True,
        ).start()
        started = time.perf_counter()
        frame = await frames.__anext__()
        elapsed = time.perf_counter() - started
        await frames.aclose()
        return elapsed, frame

    try:
        elapsed, frame = asyncio.run(scenario())
    finally:
        manager.shutdown()

    assert "event: scan" in frame
    assert "id: 1" in frame
    assert elapsed < 1.0, f"实时帧等了 {elapsed:.2f}s，说明唤醒走了定时器"


def test_publish_without_bound_loop_fails_loudly(
    settings: Settings, tmp_path: Path
) -> None:
    """没走 lifespan 时必须报错，而不是静默降级成 15s 延迟。"""
    manager = JobManager(settings)
    job = _make_job(tmp_path, "noloop000000")
    manager.subscribe(job)
    try:
        with pytest.raises(RuntimeError, match="bind_loop"):
            manager.publish(job, "scan", {"files": 1})
    finally:
        manager.shutdown()
