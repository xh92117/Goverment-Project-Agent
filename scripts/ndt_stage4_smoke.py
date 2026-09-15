"""Real Gateway Dataset probe, using identities established by the NDT smoke."""

import hashlib

import httpx


async def datasets_probe(client: httpx.AsyncClient, sessions: dict) -> None:
    origin = str(client.base_url).rstrip("/")
    base = "/api/ndt/projects/raw-smoke/datasets"
    originals = {}

    async def call(method, path, *, expected=200, **kwargs):
        headers = {"Origin": origin, "X-CSRF-Token": client.cookies.get("csrf_token", "")}
        headers.update(kwargs.pop("headers", {}))
        response = await client.request(method, path, headers=headers, **kwargs)
        assert response.status_code == expected, (method, path, response.status_code, response.text)
        return response

    for owner, cookies in sessions.items():
        client.cookies = httpx.Cookies(cookies)
        await call("POST", "/api/ndt/projects", json={"name": "Raw intake smoke", "project_id": "raw-smoke", "metadata": {"schema_version": "1.0.0", "method": "impact_echo"}}, headers={"Idempotency-Key": "raw-project"})
        raw = f"synthetic raw for {owner}\n".encode()
        response = await call("POST", base, params={"filename": "same.dat"}, content=raw, headers={"Idempotency-Key": "raw-import", "Content-Type": "application/octet-stream"})
        original = response.json()
        originals[owner] = original
        assert original["raw_sha256"] == hashlib.sha256(raw).hexdigest()
        assert original["validation_status"] == "needs_parameters" and not original["analysis_ready"]
        replay = await call("POST", base, params={"filename": "same.dat"}, content=raw, headers={"Idempotency-Key": "raw-import", "Content-Type": "application/octet-stream"})
        assert replay.json() == original
        url = base + "/" + original["dataset_id"]
        body = {"expected_version": 1, "parameters": {"rate": {"value": 1000.0, "unit": "Hz", "source": "synthetic declaration, not U03"}}}
        updated = await call("POST", url + "/validate", json=body, headers={"Idempotency-Key": "raw-validate"})
        assert updated.json()["version"] == 2 and not updated.json()["analysis_ready"]
        assert (await call("GET", url, params={"version": 1})).json() == original
        assert (await call("GET", url + "/preview")).json()["points"] == []
        thread = (await call("POST", "/api/threads", json={})).json()
        await call("DELETE", "/api/threads/" + thread["thread_id"])
        assert (await call("GET", url + "/raw")).content == raw
        csrf_denied = await client.post(base, params={"filename": "same.dat"}, content=raw, headers={"Idempotency-Key": "csrf-denied", "Content-Type": "application/octet-stream"})
        assert csrf_denied.status_code == 403
    for owner, cookies in sessions.items():
        client.cookies = httpx.Cookies(cookies)
        assert len((await call("GET", base)).json()) == 1
        for other, original in originals.items():
            if other == owner:
                continue
            url = base + "/" + original["dataset_id"]
            for suffix in ("", "/raw", "/preview"):
                await call("GET", url + suffix, expected=404)
            await call("POST", url + "/validate", expected=404, json={"expected_version": 1}, headers={"Idempotency-Key": "denied"})
    client.cookies.clear()
    await call("GET", base, expected=401)
    print("PASS real Gateway Dataset: three identities including admin, same-name raw, hash, replay, versions, thread deletion, cross-owner denial and CSRF", flush=True)
