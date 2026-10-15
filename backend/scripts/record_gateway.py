"""Recording gateway for *record-through-browser* (Plan A).

Runs the gateway with a REAL model and a callback that appends every model
call's ``(input_hash, output)`` to a JSONL file. Because the run is driven by
the real frontend (Playwright), the captured inputs are EXACTLY what the
frontend produces (date system-reminder, title/memory calls, ...), so the
resulting fixture replays cleanly against the browser.

Used by ``frontend/playwright.record.config.ts``. Env:
  OPENAI_API_KEY / OPENAI_API_BASE  - the real upstream (never committed)
  AGENT_BASE_RECORD_OUT             - JSONL path to append captured turns to
  RECORD_PORT (default 8012), RECORD_MODEL (default gpt-5.5)
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

_BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_BACKEND))
sys.path.insert(0, str(_BACKEND / "tests"))


def _set_hermetic_agent_base_env(*, home: Path, config_path: Path, extensions_config_path: Path) -> None:
    """Install hermetic Agent Base runtime paths and legacy compatibility aliases."""
    values = {
        "PYTHON_DOTENV_DISABLED": "1",
        "AGENT_BASE_PROJECT_ROOT": str(_BACKEND.parent),
        "NDT_AGENT_HOME": str(home),
        "AGENT_BASE_HOME": str(home),
        "AGENT_BASE_HOST_BASE_DIR": str(home),
        "AGENT_BASE_DB_PATH": str(home / "db" / "agent_base.db"),
        "AGENT_BASE_CONFIG_PATH": str(config_path),
        "AGENT_BASE_EXTENSIONS_CONFIG_PATH": str(extensions_config_path),
        "AGENT_BASE_SKILLS_PATH": str(home / "skills"),
        "AGENT_BASE_KNOWLEDGE_ROOT": str(home / "knowledge"),
        "NDT_WORKSPACE_ROOT": str(home / "workspace"),
        "NDT_DRAFTS_ROOT": str(home / "workspace" / "proposal_drafts"),
        "NDT_PROJECTS_ROOT": str(home / "workspace" / "projects"),
        "NDT_LOG_ROOT": str(home / "logs"),
        "NDT_SOFTWARE_RUNTIME_ROOT": str(home / "instrument-sdks"),
    }
    os.environ.update(values)
    os.environ.pop("AGENT_BASE_SETTINGS_ENV_PATH", None)
    for legacy, current in {
        "DEER_FLOW_PROJECT_ROOT": "AGENT_BASE_PROJECT_ROOT",
        "GP_AGENT_HOME": "NDT_AGENT_HOME",
        "DEER_FLOW_HOME": "AGENT_BASE_HOME",
        "DEER_FLOW_HOST_BASE_DIR": "AGENT_BASE_HOST_BASE_DIR",
        "DEER_FLOW_DB_PATH": "AGENT_BASE_DB_PATH",
        "DEER_FLOW_CONFIG_PATH": "AGENT_BASE_CONFIG_PATH",
        "DEER_FLOW_EXTENSIONS_CONFIG_PATH": "AGENT_BASE_EXTENSIONS_CONFIG_PATH",
        "DEER_FLOW_SKILLS_PATH": "AGENT_BASE_SKILLS_PATH",
        "DEER_FLOW_KNOWLEDGE_ROOT": "AGENT_BASE_KNOWLEDGE_ROOT",
        "GOVERNMENT_PROJECT_WORKSPACE_ROOT": "NDT_WORKSPACE_ROOT",
        "GOVERNMENT_PROJECT_DRAFTS_ROOT": "NDT_DRAFTS_ROOT",
        "GOVERNMENT_PROJECT_PROJECTS_ROOT": "NDT_PROJECTS_ROOT",
        "GOVERNMENT_PROJECT_LOG_ROOT": "NDT_LOG_ROOT",
    }.items():
        os.environ[legacy] = values[current]


def _resolve_record_out() -> str | None:
    return os.environ.get("AGENT_BASE_RECORD_OUT") or os.environ.get("DEERFLOW_RECORD_OUT")


def _install_capture(out_path: Path) -> None:
    from langchain_core.callbacks import BaseCallbackHandler
    from langchain_core.messages import messages_to_dict
    from replay_provider import hash_messages

    import deerflow.models.factory as factory_mod

    class Capture(BaseCallbackHandler):
        def __init__(self) -> None:
            self.inputs: dict[str, list] = {}

        def on_chat_model_start(self, serialized, messages, *, run_id=None, **kwargs):  # noqa: ANN001
            self.inputs[str(run_id)] = messages[0] if messages else []

        def on_llm_end(self, response, *, run_id=None, **kwargs):  # noqa: ANN001
            inp = self.inputs.pop(str(run_id), None)
            if inp is None:
                return
            for batch in response.generations:
                for gen in batch:
                    message = getattr(gen, "message", None)
                    if message is None:
                        continue
                    record = {"input_hash": hash_messages(inp), "output": messages_to_dict([message])[0]}
                    with open(out_path, "a", encoding="utf-8") as handle:
                        handle.write(json.dumps(record, ensure_ascii=False) + "\n")
                        handle.flush()

    cb = Capture()
    original = factory_mod.create_chat_model

    def wrapped(*args, **kwargs):
        model = original(*args, **kwargs)
        model.callbacks = (model.callbacks or []) + [cb]
        return model

    factory_mod.create_chat_model = wrapped
    for module in list(sys.modules.values()):
        if getattr(module, "create_chat_model", None) is original:
            module.create_chat_model = wrapped


def main() -> int:
    if not os.environ.get("OPENAI_API_KEY") or not os.environ.get("OPENAI_API_BASE"):
        print("ERROR: set OPENAI_API_KEY and OPENAI_API_BASE (an OpenAI-compatible /v1 endpoint)", file=sys.stderr)
        return 2

    record_out = _resolve_record_out()
    if not record_out:
        print("ERROR: set AGENT_BASE_RECORD_OUT to the JSONL path to append captured turns to", file=sys.stderr)
        return 2

    port = int(os.environ.get("RECORD_PORT", "8012"))
    model = os.environ.get("RECORD_MODEL", "gpt-5.5")
    out = Path(record_out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("", encoding="utf-8")  # fresh capture per recording run

    from _replay_fixture import build_config_yaml, prepare_hermetic_extras, real_model_block

    home = Path(tempfile.mkdtemp(prefix="record-gw-"))
    cfg = home / "config.yaml"
    cfg.write_text(build_config_yaml(model_block=real_model_block(model), home=home), encoding="utf-8")
    # Override (not setdefault): the recorder must be hermetic, so an outer
    # runtime home can't leak in and shift prompt-affecting paths/skills.
    _set_hermetic_agent_base_env(
        home=home,
        config_path=cfg,
        extensions_config_path=prepare_hermetic_extras(home),
    )
    os.environ.setdefault("AUTH_JWT_SECRET", "record-secret")
    os.environ["PYTHONPATH"] = os.pathsep.join(p for p in (str(_BACKEND), str(_BACKEND / "tests"), os.environ.get("PYTHONPATH", "")) if p)

    _install_capture(out)

    import uvicorn

    print(f"[record-gw] model={model} out={out} port={port}", flush=True)
    uvicorn.run("app.gateway.app:app", host="127.0.0.1", port=port, log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
