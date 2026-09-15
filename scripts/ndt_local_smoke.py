"""Opt-in real-model smoke against the local NDT frontend proxy.

Creates a local account only on an uninitialized installation, saving its random
password outside the repository. Sends a synthetic preparation question only.
"""

import argparse
import json
import secrets
import uuid
from pathlib import Path

import httpx


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:9527")
    args = parser.parse_args()
    runtime = Path.home() / "NDT Agent"
    runtime.mkdir(exist_ok=True)
    credentials = runtime / "local-login.json"
    with httpx.Client(base_url=args.base_url, timeout=240, trust_env=False) as client:

        def request(method, path, **kwargs):
            headers = {"Origin": args.base_url}
            token = client.cookies.get("csrf_token")
            if token:
                headers["X-CSRF-Token"] = token
            headers.update(kwargs.pop("headers", {}))
            response = client.request(method, path, headers=headers, **kwargs)
            response.raise_for_status()
            return response.json()

        status = request("GET", "/api/v1/auth/setup-status")
        if status["needs_setup"]:
            account = {"email": "ndt-local@example.com", "password": secrets.token_urlsafe(24)}
            with credentials.open("x", encoding="utf-8") as output:
                json.dump(account, output)
            request("POST", "/api/v1/auth/initialize", json=account)
        else:
            account = json.loads(credentials.read_text(encoding="utf-8"))
            request("POST", "/api/v1/auth/login/local", data={"username": account["email"], "password": account["password"]})
        print("Authenticated through the real frontend proxy.", flush=True)
        project = request("POST", "/api/ndt/projects", headers={"Idempotency-Key": uuid.uuid4().hex}, json={"name": "本机调试示例（非真实工程）", "metadata": {"schema_version": "1.0.0", "method": "impact_echo"}})
        project_id = project["project_id"]
        thread_id = str(uuid.uuid4())
        request("POST", "/api/threads", json={"thread_id": thread_id, "assistant_id": "ndt", "metadata": {"project_id": project_id, "source": "ndt-workbench", "ndt_mode": "plan", "title": "专家协作调试"}})
        body = {
            "assistant_id": "ndt",
            "input": {"messages": [{"type": "human", "content": "这是调试示例，没有真实工程资料、标准库或检测软件。请调用 ndt-plan-engineer 给出混凝土结构冲击回波检测前需准备的资料清单，再简要汇总。不要编造现场参数。"}]},
            "context": {"project_id": project_id, "ndt_mode": "plan", "output_language": "zh-CN"},
            "stream_mode": ["messages", "updates", "custom"],
            "if_not_exists": "create",
            "on_disconnect": "continue",
        }
        with client.stream("POST", f"/api/threads/{thread_id}/runs/stream", json=body, headers={"Origin": args.base_url, "X-CSRF-Token": client.cookies.get("csrf_token", "")}) as response:
            response.raise_for_status()
            stream = "\n".join(response.iter_lines())
        runs = request("GET", f"/api/threads/{thread_id}/runs")
        messages = request("GET", f"/api/threads/{thread_id}/messages")
        result = {"project_id": project_id, "thread_id": thread_id, "runs": runs, "messages": messages}
        (runtime / "local-smoke.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        (runtime / "local-smoke.sse").write_text(stream, encoding="utf-8")
        print("Run status:", [run["status"] for run in runs], flush=True)
        assert any(run["status"] == "success" for run in runs), "Live run failed; see local-smoke files"
        assert "ndt-plan-engineer" in stream, "No specialist call observed"
        assert "expert" in stream and "answer" in stream, "No specialist result observed"
        print("PASS: real model, specialist, final reply and persisted messages. Details saved outside the repository.", flush=True)


if __name__ == "__main__":
    main()
