"""Real Gateway Dataset probe, using identities established by the NDT smoke."""

import hashlib
import json
import struct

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
        capabilities = (await call("GET", "/api/ndt/capabilities")).json()
        assert capabilities["recipes"] == [] and not capabilities["analysis_available"]
        await call("POST", "/api/ndt/projects", json={"name": "Raw intake smoke", "project_id": "raw-smoke", "metadata": {"schema_version": "1.0.0", "method": "impact_echo"}}, headers={"Idempotency-Key": "raw-project"})
        raw = f"synthetic raw for {owner}\n".encode()
        response = await call("POST", base, params={"filename": "same.dat"}, content=raw, headers={"Idempotency-Key": "raw-import", "Content-Type": "application/octet-stream"})
        original = response.json()
        originals[owner] = original
        analysis_body = {"dataset_id": original["dataset_id"], "dataset_version": 1, "raw_sha256": original["raw_sha256"], "recipe_id": "unverified", "recipe_version": "1", "parameters": {}}
        admission = await call("POST", "/api/ndt/projects/raw-smoke/analyses", expected=409, json=analysis_body, headers={"Idempotency-Key": "analysis"})
        assert admission.json()["detail"]["code"] == "dataset_not_valid"
        assert (await client.post("/api/ndt/projects/raw-smoke/analyses", json=analysis_body, headers={"Idempotency-Key": "csrf"})).status_code == 403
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
            await call(
                "POST",
                "/api/ndt/projects/raw-smoke/analyses",
                expected=404,
                json={"dataset_id": original["dataset_id"], "dataset_version": 1, "raw_sha256": original["raw_sha256"], "recipe_id": "unverified", "recipe_version": "1"},
                headers={"Idempotency-Key": "denied-analysis"},
            )
            for suffix in ("", "/raw", "/preview"):
                await call("GET", url + suffix, expected=404)
            await call("POST", url + "/validate", expected=404, json={"expected_version": 1}, headers={"Idempotency-Key": "denied"})
    client.cookies = httpx.Cookies(sessions["owner-a"])
    wave = b"".join(struct.pack("<ff", i / 8192, -i / 8192) for i in range(8192))
    created = (await call("POST", base, params={"filename": "synthetic.bin"}, content=wave, headers={"Idempotency-Key": "wave", "Content-Type": "application/octet-stream"})).json()
    url = base + "/" + created["dataset_id"]
    oac = json.dumps({"SmpInfo_Scan": 8192, "SmpInfo_Channels": 2, "SmpInfo_SmpDatatype": 1351, "SmpInfo_dataformat": 0, "SmpInfo_SmpClk": 4, "SmpInfo_DetDataSaveCounter": 1})
    validated = (await call("POST", url + "/validate", json={"expected_version": 1, "waveform_format": {"kind": "bin-oac-f32le-v1", "oac_text": oac}}, headers={"Idempotency-Key": "wave-validate"})).json()
    assert validated["validation_status"] == "valid" and not validated["analysis_ready"]
    admission = await call(
        "POST",
        "/api/ndt/projects/raw-smoke/analyses",
        expected=503,
        json={"dataset_id": validated["dataset_id"], "dataset_version": validated["version"], "raw_sha256": validated["raw_sha256"], "recipe_id": "unverified", "recipe_version": "1"},
        headers={"Idempotency-Key": "valid-analysis"},
    )
    assert admission.json()["detail"] == {"code": "analysis_unavailable", "blockers": ["U01", "U02", "U03b", "U04"]}
    preview = (await call("GET", url + "/preview", params={"channel": 1, "limit": 32})).json()
    assert len(preview["points"]) == 32 and preview["points"][-1]["voltage"] == -8191 / 8192
    exchange = await call("GET", url + "/exchange")
    assert exchange.content.startswith(b"record,sample,time_us,sensor_1_v,sensor_2_v")
    assert (await call("GET", url + "/preview", params={"version": 1})).json()["points"] == []
    client.cookies = httpx.Cookies(sessions["admin"])
    await call("GET", url + "/exchange", expected=404)
    client.cookies.clear()
    await call("GET", base, expected=401)
    await call("GET", "/api/ndt/capabilities", expected=401)
    await call("POST", "/api/ndt/projects/raw-smoke/analyses", expected=403, json={}, headers={"Idempotency-Key": "anonymous"})
    print("PASS real Gateway analysis admission: empty capabilities, valid-file gate, cross-owner/admin denial, anonymous denial and CSRF", flush=True)
    print("PASS real Gateway Dataset: three identities including admin, same-name raw, hash, replay, versions, thread deletion, cross-owner denial and CSRF", flush=True)
    from ndt_stage6_smoke import tasks_probe

    await tasks_probe(client, sessions, originals)
    from ndt_stage8_smoke import deliverables_probe

    await deliverables_probe(client, sessions)
    from ndt_stage7_smoke import agent_probe

    await agent_probe(client, sessions)
