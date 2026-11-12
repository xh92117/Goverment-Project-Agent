"""Real HTTP/auth/CSRF standards smoke, called only by the isolated baseline runner."""

from __future__ import annotations

import os
import secrets
from pathlib import Path

import httpx
import yaml


async def standards_probe(client: httpx.AsyncClient) -> None:
    fixture = Path(__file__).resolve().parents[1] / "backend/tests/evals/ndt_retrieval_cases.yaml"
    source = yaml.safe_load(fixture.read_text(encoding="utf-8"))["sources"][0]["source"]
    base = "/api/ndt/standards"
    sessions = {}
    references = {}
    origin = str(client.base_url).rstrip("/")

    async def call(method, path, *, expected=200, **kwargs):
        headers = {"Origin": origin, "X-CSRF-Token": client.cookies.get("csrf_token", "")}
        headers.update(kwargs.pop("headers", {}))
        response = await client.request(method, path, headers=headers, **kwargs)
        assert response.status_code == expected, (method, path, response.status_code, response.text)
        return response.json()

    for identity in ("admin", "owner-a", "owner-b"):
        client.cookies.clear()
        endpoint = "initialize" if identity == "admin" else "register"
        account = {"email": f"{identity}@example.com", "password": secrets.token_urlsafe(24)}
        if identity == "admin":
            account["bootstrap_token"] = os.environ["ADMIN_BOOTSTRAP_TOKEN"]
        await call("POST", f"/api/v1/auth/{endpoint}", expected=201 if identity == "admin" else 202, json=account)
        if identity != "admin":
            assert not client.cookies.get("access_token")
            await call("POST", "/api/v1/auth/login/local", data={"username": account["email"], "password": account["password"]})
        sessions[identity] = httpx.Cookies(client.cookies)
        if identity == "owner-b":
            continue
        scope = "public" if identity == "admin" else "private"
        built = await call("POST", base + f"/builds?scope={scope}", json=source, headers={"Idempotency-Key": "smoke-build"})
        await call("POST", base + f"/activation?scope={scope}", json={"generation": built["generation"], "expected_version": 0}, headers={"Idempotency-Key": "smoke-publish"})
        pack = await call("POST", base + "/search", json={"standard_number": "SYNTHETIC-IE-1", "clause_number": "1.1", "scope": scope})
        assert pack["count"] == 1 and pack["answer"]["status"] == "evidence_available"
        references[scope] = pack["results"][0]["reference"]
    for identity, cookies in sessions.items():
        client.cookies = httpx.Cookies(cookies)
        for scope, ref in references.items():
            if scope == "public":
                expected = 200 if identity == "admin" else 403
            else:
                expected = 200 if identity == "owner-a" else 404
            await call("POST", base + "/evidence/read", expected=expected, json={"reference": ref})
            await call("GET", base + f"/clauses/{ref['clause_id']}", expected=expected, params={"scope": scope, "generation": ref["generation"]})
        query = {"standard_number": "SYNTHETIC-IE-1", "limit": 20}
        if identity == "admin":
            pack = await call("POST", base + "/search", json=query)
            assert {result["scope"] for result in pack["results"]} == {"public"}
        else:
            await call("POST", base + "/search", expected=403, json=query)
            await call("POST", base + "/search", expected=403, json={**query, "scope": "public"})
        pack = await call("POST", base + "/search", json={**query, "scope": "private"})
        assert {result["scope"] for result in pack["results"]} == ({"private"} if identity == "owner-a" else set())
    client.cookies = httpx.Cookies(sessions["owner-b"])
    status = {"status": "withdrawn", "status_source": "synthetic smoke", "status_checked_on": "2026-09-15", "expected_version": 1}
    await call("PATCH", base + f"/{references['public']['standard_id']}/status?scope=public", expected=403, json=status, headers={"Idempotency-Key": "denied"})
    await call("POST", base + "/search", expected=422, json={"query": "x", "owner": "owner-a"})
    response = await client.post(base + "/search", headers={"Origin": origin}, json={"query": "x", "scope": "private"})
    assert response.status_code == 403 and response.json()["detail"].startswith("CSRF token missing")
    client.cookies = httpx.Cookies(sessions["owner-a"])
    ref = references["private"]
    await call("PATCH", base + f"/{ref['standard_id']}/status", json=status, headers={"Idempotency-Key": "status"})
    evidence = await call("POST", base + "/evidence/read", json={"reference": ref})
    assert "standard_status_changed" in evidence["warnings"] and evidence["metadata"]["status"] == "current"
    await call("PATCH", base + f"/{ref['standard_id']}/license", json={"license": {"authorization_source": "synthetic revocation"}, "expected_version": 2}, headers={"Idempotency-Key": "revoke"})
    await call("POST", base + "/evidence/read", expected=403, json={"reference": ref})
    print("PASS real Gateway: three cookie identities, public/private search, clause/Evidence ACL, CSRF, status snapshot and license revocation", flush=True)
    from ndt_stage4_smoke import datasets_probe

    await datasets_probe(client, sessions)
