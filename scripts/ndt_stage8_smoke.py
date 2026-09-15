"""Real authenticated draft flow; artifacts contain only candidate text."""

import hashlib
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import httpx


async def deliverables_probe(client, sessions):
    client.cookies = httpx.Cookies(sessions["owner-a"])
    origin = str(client.base_url).rstrip("/")
    headers = {
        "Origin": origin,
        "X-CSRF-Token": client.cookies.get("csrf_token", ""),
        "Idempotency-Key": "stage8-candidate",
    }
    output = Path(__file__).resolve().parents[1] / ".tools/ndt-stage0/stage8-docx"
    output.mkdir(parents=True, exist_ok=True)
    for kind in ("plan", "report"):
        headers["Idempotency-Key"] = "stage8-" + kind
        created = await client.post(
            "/api/ndt/projects/raw-smoke/deliverables/candidate",
            json={"kind": kind},
            headers=headers,
        )
        assert created.status_code == 200, created.text
        base = "/api/ndt/deliverables/" + created.json()["deliverable_id"]
        version = (await client.get(base + "/versions")).json()[0]
        body = {
            "expected_version": 1,
            "version_id": version["version_id"],
            "content_hash": version["content_hash"],
            "findings": "候选模板复核，材料待补充。",
        }
        assert (await client.post(base + "/review", json=body, headers={"Idempotency-Key": "csrf"})).status_code == 403
        review = await client.post(base + "/review", json=body, headers=headers)
        assert review.status_code == 200, review.text
        assert review.json()["reviewer_id"]
        assert (await client.post(base + "/review", json=body, headers=headers)).json() == review.json()
        for action in ("approve", "finalize"):
            assert (await client.post(base + "/" + action, json={"expected_version": 2}, headers=headers)).status_code == 409
        url = base + "/versions/" + version["version_id"] + "/export"
        for format in ("md", "docx"):
            exported = await client.get(url, params={"format": format})
            assert exported.status_code == 200, exported.text
            assert hashlib.sha256(exported.content).hexdigest() == exported.headers["X-Content-SHA256"]
            (output / f"{kind}.{format}").write_bytes(exported.content)
            if format == "docx":
                with ZipFile(BytesIO(exported.content)) as archive:
                    assert "草稿" in archive.read("word/document.xml").decode()
        for other in ("owner-b", "admin"):
            client.cookies = httpx.Cookies(sessions[other])
            assert (await client.get(url)).status_code == 404
            assert (await client.get(base + "/readiness")).status_code == 404
        client.cookies = httpx.Cookies(sessions["owner-a"])
    client.cookies.clear()
    assert (await client.get(url)).status_code == 401
    print(
        "PASS stage8 real Cookie/CSRF: candidate, review/replay, material gates, frozen MD/DOCX, cross-owner/admin and anonymous denial",
        flush=True,
    )
