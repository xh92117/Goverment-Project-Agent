"""Two real Gateway processes in the baseline runner's disposable database.

Only this test writes synthetic task rows directly; admission remains closed.
"""

import asyncio
import os
import socket
import sys
import tempfile
from pathlib import Path

import httpx


async def tasks_probe(client: httpx.AsyncClient, sessions: dict, originals: dict) -> None:
    from app.ndt.repositories import NdtRepository
    from deerflow.persistence.engine import get_session_factory

    # Never seed records against an ordinary configured runtime.
    runtime = Path(os.environ["AGENT_BASE_HOME"]).resolve()
    assert runtime.parent.parent == Path(tempfile.gettempdir()).resolve() and runtime.parent.name.startswith("ndt-stage0-")
    repo = NdtRepository(get_session_factory())
    base = "/api/ndt/projects/raw-smoke/analyses"
    tasks = {}

    async def call(target, method, path, *, expected=200, **kwargs):
        headers = {"Origin": str(target.base_url).rstrip("/"), "X-CSRF-Token": target.cookies.get("csrf_token", "")}
        headers.update(kwargs.pop("headers", {}))
        response = await target.request(method, path, headers=headers, **kwargs)
        assert response.status_code == expected, (method, path, response.status_code, response.text)
        return response.json()

    for owner, cookies in sessions.items():
        client.cookies = httpx.Cookies(cookies)
        identity = await call(client, "GET", "/api/v1/auth/me")
        assert await call(client, "GET", base) == []
        dataset = originals[owner]
        tasks[owner] = {}
        for state in ("queued", "running"):
            row = await repo.create_analysis_request(
                identity["id"],
                "raw-smoke",
                dataset_id=dataset["dataset_id"],
                dataset_revision=1,
                raw_sha256=dataset["raw_sha256"],
                recipe_id="synthetic-control-record",
                recipe_version="1",
                payload_hash="0" * 64,
                state=state,
            )
            tasks[owner][state] = row.analysis_id

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    log = tempfile.TemporaryFile(mode="w+b")
    process = None

    async def start_peer(peer):
        nonlocal process
        process = await asyncio.create_subprocess_exec(sys.executable, "-m", "uvicorn", "app.gateway.app:app", "--host", "127.0.0.1", "--port", str(port), stdout=log, stderr=log)
        async with asyncio.timeout(60):
            while True:
                if process.returncode is not None:
                    raise RuntimeError(f"Peer Gateway exited: {process.returncode}")
                try:
                    if (await peer.get("/health")).status_code == 200:
                        return
                except httpx.TransportError:
                    pass
                await asyncio.sleep(0.1)

    async def stop_peer():
        if process is not None and process.returncode is None:
            process.terminate()
            try:
                await asyncio.wait_for(process.wait(), timeout=15)
            except TimeoutError:
                process.kill()
                await process.wait()

    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=15) as peer:
            await start_peer(peer)
            for owner, cookies in sessions.items():
                client.cookies = httpx.Cookies(cookies)
                peer.cookies = httpx.Cookies(cookies)
                thread = await call(client, "POST", "/api/threads", json={})
                await call(client, "DELETE", "/api/threads/" + thread["thread_id"])
                assert len(await call(peer, "GET", base)) == 2
                for state, task_id in tasks[owner].items():
                    url = base + "/" + task_id
                    first, second = await asyncio.gather(
                        call(client, "POST", url + "/cancel", json={"expected_revision": 1}, headers={"Idempotency-Key": state}),
                        call(peer, "POST", url + "/cancel", json={"expected_revision": 1}, headers={"Idempotency-Key": state}),
                    )
                    assert first == second
                    assert first["state"] == ("cancelled" if state == "queued" else "cancel_requested")
                    assert first["revision"] == 2
                    assert await call(peer, "GET", url) == first
                    # No CSRF token, despite a valid authenticated cookie.
                    denied = await peer.post(url + "/cancel", json={"expected_revision": 2}, headers={"Idempotency-Key": "no-csrf"})
                    assert denied.status_code == 403
                for other, their_tasks in tasks.items():
                    if owner == other:
                        continue
                    url = base + "/" + their_tasks["running"]
                    await call(peer, "GET", url, expected=404)
                    await call(peer, "POST", url + "/cancel", expected=404, json={"expected_revision": 1}, headers={"Idempotency-Key": "running"})
            # Restart only this test's Gateway process; no native process exists.
            await stop_peer()
            await start_peer(peer)
            peer.cookies = httpx.Cookies(sessions["owner-a"])
            for state, task_id in tasks["owner-a"].items():
                url = base + "/" + task_id
                current = await call(peer, "GET", url)
                assert current["revision"] == 2
                replay = await call(peer, "POST", url + "/cancel", json={"expected_revision": 1}, headers={"Idempotency-Key": state})
                assert replay == current
            peer.cookies.clear()
            await call(peer, "GET", base, expected=401)
            await call(peer, "GET", base + "/" + tasks["owner-a"]["running"], expected=401)
            await call(peer, "POST", base + "/" + tasks["owner-a"]["running"] + "/cancel", expected=403, json={"expected_revision": 1}, headers={"Idempotency-Key": "anonymous"})
    except BaseException:
        log.seek(0)
        print(log.read().decode("utf-8", errors="replace")[-12000:], flush=True)
        raise
    finally:
        await stop_peer()
        log.close()
    print("PASS task control: two real Gateway processes, three cookie identities, concurrent idempotent cancel, status after Gateway restart, owner/admin denial and CSRF; synthetic records only, no native execution", flush=True)
