"""Configuration releases use disposable YAML and never activate services."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
from types import SimpleNamespace

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("ndt_config_release", ROOT / "scripts/config_release.py")
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)


def fixture_config(tmp_path, **overrides):
    data = {"config_version": 19, "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
            "models": [{"name": "configured", "use": "langchain_openai:ChatOpenAI", "model": "kept-model", "api_key": "$UNSET_MODEL_KEY"}],
            "custom_settings": {"prefilled": "secret-sentinel", "values": [1, 2, 3]}}
    data.update(overrides)
    path = tmp_path / "selected.yaml"
    path.write_bytes(b"\xef\xbb\xbf" + yaml.safe_dump(data, sort_keys=False).replace("\n", "\r\n").encode("utf-8"))
    return path, data


@pytest.mark.parametrize("operation", ["context", "budget-only", "upgrade"])
def test_release_is_independent_exact_and_private(tmp_path, operation):
    config, original_data = fixture_config(tmp_path)
    original = config.read_bytes()
    example = tmp_path / "example.yaml"
    example.write_text(yaml.safe_dump({"config_version": 20, "new_field": {"added": True}}), encoding="utf-8")
    output = tmp_path / "version"
    release.build_release(config, operation=operation, output_dir=output, example_path=example)
    manifest = release.verify(output)
    candidate = yaml.safe_load((output / "config.yaml").read_bytes())
    assert config.read_bytes() == (output / "source.yaml").read_bytes() == original
    assert candidate["models"] == original_data["models"]
    assert candidate["custom_settings"] == original_data["custom_settings"]
    assert "secret-sentinel" not in (output / "manifest.json").read_text(encoding="utf-8")
    assert "$UNSET_MODEL_KEY" not in (output / "manifest.json").read_text(encoding="utf-8")
    assert manifest["source_sha256"] == hashlib.sha256(original).hexdigest()
    assert manifest["schema_version"] == (20 if operation == "upgrade" else 19)
    if os.name == "posix":
        assert stat.S_IMODE(output.stat().st_mode) == 0o700
        assert all(stat.S_IMODE(child.stat().st_mode) == 0o600 for child in output.iterdir())


@pytest.mark.parametrize("budget_only", [False, True])
def test_context_transform_preserves_switches_when_budget_only(tmp_path, budget_only):
    memory = {"enabled": False, "engineering": {"archive_enabled": True, "recall_enabled": False,
              "extraction_enabled": True, "background_concurrency": 1}}
    summary = {"enabled": False, "keep": {"type": "messages", "value": 9}, "trim_tokens_to_summarize": 2000,
               "trigger": {"type": "tokens", "value": 32000}, "summary_prompt": "kept"}
    config, original = fixture_config(tmp_path, memory=memory, summarization=summary)
    output = release.build_release(config, operation="budget-only" if budget_only else "context")
    updated = yaml.safe_load((output / "config.yaml").read_bytes())
    assert original["memory"]["engineering"]["background_concurrency"] == 1
    assert updated["memory"]["enabled"] is False
    assert updated["memory"]["engineering"]["max_input_tokens"] == 272000
    assert updated["memory"]["engineering"]["reserve_output_tokens"] == 8192
    assert updated["summarization"]["trigger"] is None
    assert updated["summarization"]["summary_prompt"] == "kept"
    if budget_only:
        assert updated["memory"]["engineering"]["extraction_enabled"] is True
        assert updated["memory"]["engineering"]["background_concurrency"] == 1
        assert updated["summarization"]["keep"] == summary["keep"]
        assert updated["summarization"]["enabled"] is False
    else:
        assert updated["memory"]["engineering"]["extraction_enabled"] is False
        assert updated["memory"]["engineering"]["distillation_enabled"] is False
        assert updated["memory"]["engineering"]["shadow_recall"] is True
        assert updated["summarization"]["enabled"] is True


def test_upgrade_legacy_paths_and_missing_only_merge():
    source = {"sandbox": {"use": "src.sandbox.local:LocalSandboxProvider"}, "models": [],
              "subagents": {"enabled": False, "agents": {"custom": {"max_turns": 7}}}, "custom": {"kept": 9}}
    example = {"config_version": 19, "sandbox": {"use": "unused", "allow_host_bash": False},
               "models": [{"name": "ignored"}], "subagents": {"enabled": True, "research": {"enabled": True}}}
    updated = release.upgrade_transform(yaml.safe_dump(source).encode(), example)
    assert updated["sandbox"]["use"] == "deerflow.sandbox.local:LocalSandboxProvider"
    assert updated["sandbox"]["allow_host_bash"] is False
    assert updated["models"] == []
    assert updated["subagents"]["enabled"] is False
    assert updated["subagents"]["agents"] == source["subagents"]["agents"]
    assert updated["subagents"]["research"] == {"enabled": True}
    assert updated["custom"] == {"kept": 9}


def test_legacy_migration_does_not_rewrite_unknown_values_or_credentials():
    original = {"sandbox": {"use": "src.sandbox.local:LocalSandboxProvider"},
                "models": [{"use": "src.models.custom:Model", "api_key": "prefix-src.models.secret"}],
                "tools": [{"use": "src.tools.custom:Tool"}], "custom": {"keep": "src.community.custom"}}
    updated = release.upgrade_transform(yaml.safe_dump(original).encode(), {"config_version": 19})
    assert updated["models"][0]["use"] == "deerflow.models.custom:Model"
    assert updated["tools"][0]["use"] == "deerflow.tools.custom:Tool"
    assert updated["models"][0]["api_key"] == original["models"][0]["api_key"]
    assert updated["custom"] == original["custom"]


def test_newer_schema_does_not_downgrade_or_merge():
    original = {"config_version": 20, "custom": "kept"}
    assert release.upgrade_transform(yaml.safe_dump(original).encode(), {"config_version": 19, "added": 1}) == original


def test_same_schema_fills_missing_fields_and_preserves_prefilled_values():
    original = {"config_version": 19, "subagents": {"enabled": False, "agents": {"custom": {"max_turns": 7}}},
                "models": [], "custom": "kept"}
    example = {"config_version": 19, "subagents": {"enabled": True, "approvals": {"enabled": True}},
               "models": [{"name": "ignored"}], "tool_output": {"enabled": True}}
    updated = release.upgrade_transform(yaml.safe_dump(original).encode(), example)
    assert updated["config_version"] == 19
    assert updated["subagents"]["enabled"] is False
    assert updated["subagents"]["agents"] == original["subagents"]["agents"]
    assert updated["subagents"]["approvals"] == {"enabled": True}
    assert updated["tool_output"] == {"enabled": True}
    assert updated["models"] == []
    assert updated["custom"] == "kept"


def test_old_rollback_does_not_need_current_schema(tmp_path):
    source = tmp_path / "old.yaml"
    source.write_text("config_version: 0\ncustom: preserved\n", encoding="utf-8")
    example = tmp_path / "example.yaml"
    example.write_text("config_version: 19\nsandbox:\n  use: deerflow.sandbox.local:LocalSandboxProvider\n", encoding="utf-8")
    output = release.build_release(source, operation="upgrade", example_path=example)
    assert release.verify(output)["schema_version"] == 19
    assert (output / "source.yaml").read_bytes() == source.read_bytes()


@pytest.mark.parametrize("filename", ["source.yaml", "config.yaml"])
def test_verify_rejects_modified_bytes(tmp_path, filename):
    config, _ = fixture_config(tmp_path)
    output = release.build_release(config, operation="context")
    with (output / filename).open("ab") as stream:
        stream.write(b"\n# changed\n")
    with pytest.raises(ValueError, match="checksum"):
        release.verify(output)


def test_verify_rechecks_schema_even_with_updated_hash(tmp_path):
    config, _ = fixture_config(tmp_path)
    output = release.build_release(config, operation="context")
    invalid = b"config_version: 19\nsandbox: []\n"
    (output / "config.yaml").write_bytes(invalid)
    manifest_path = output / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["candidate_sha256"] = hashlib.sha256(invalid).hexdigest()
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError):
        release.verify(output)


@pytest.mark.parametrize("target_kind", ["existing-directory", "symlink-directory", "symlink-parent", "source-symlink", "source-hardlink"])
def test_unsafe_paths_are_refused_without_touching_outside(tmp_path, target_kind):
    config, _ = fixture_config(tmp_path)
    original = config.read_bytes()
    output = tmp_path / "version"
    outside = tmp_path / "outside"
    outside.mkdir()
    marker = outside / "marker"
    marker.write_bytes(b"unchanged")
    if target_kind == "existing-directory":
        output.mkdir()
    elif target_kind == "symlink-directory":
        output.symlink_to(outside, target_is_directory=True)
    elif target_kind == "symlink-parent":
        linked = tmp_path / "linked"
        linked.symlink_to(outside, target_is_directory=True)
        output = linked / "version"
    elif target_kind == "source-symlink":
        linked = tmp_path / "linked.yaml"
        linked.symlink_to(config)
        config = linked
    else:
        os.link(config, tmp_path / "linked.yaml")
    with pytest.raises((ValueError, FileExistsError)):
        release.build_release(config, operation="context", output_dir=output, in_place=True)
    assert config.read_bytes() == original
    assert marker.read_bytes() == b"unchanged"
    assert sorted(child.name for child in outside.iterdir()) == ["marker"]


@pytest.mark.parametrize("filename", ["source.yaml", "config.yaml", "manifest.json"])
def test_failed_write_cleans_new_release_and_preserves_source(tmp_path, monkeypatch, filename):
    config, _ = fixture_config(tmp_path)
    original = config.read_bytes()
    output = tmp_path / "version"
    write = release._write_new

    def fail_after_first(path, content):
        if path.name == filename:
            raise OSError("secret-sentinel")
        write(path, content)

    monkeypatch.setattr(release, "_write_new", fail_after_first)
    with pytest.raises(OSError):
        release.build_release(config, operation="context", output_dir=output, in_place=True)
    assert config.read_bytes() == original
    assert not output.exists()


def test_in_place_requires_saved_verified_release(tmp_path):
    config, _ = fixture_config(tmp_path)
    original = config.read_bytes()
    output = release.build_release(config, operation="context", in_place=True)
    assert config.read_bytes() == (output / "config.yaml").read_bytes()
    assert (output / "source.yaml").read_bytes() == original
    assert release.verify(output)["in_place_requested"] is True


def test_in_place_rejects_changed_source(tmp_path, monkeypatch):
    config, _ = fixture_config(tmp_path)
    output = tmp_path / "version"
    verify = release.verify
    current = b"# external update\n" + config.read_bytes()

    def modify_after_verify(path):
        result = verify(path)
        config.write_bytes(current)
        return result

    monkeypatch.setattr(release, "verify", modify_after_verify)
    with pytest.raises(ValueError, match="changed"):
        release.build_release(config, operation="context", output_dir=output, in_place=True)
    assert config.read_bytes() == current
    assert verify(output)["in_place_requested"] is True


def test_in_place_rejects_replaced_inode_with_same_content(tmp_path, monkeypatch):
    config, _ = fixture_config(tmp_path)
    original = config.read_bytes()
    verify = release.verify

    def replace_after_verify(path):
        result = verify(path)
        config.rename(tmp_path / "external-original.yaml")
        config.write_bytes(original)
        return result

    monkeypatch.setattr(release, "verify", replace_after_verify)
    with pytest.raises(ValueError, match="identity changed"):
        release.build_release(config, operation="context", in_place=True)
    assert config.read_bytes() == original


def test_in_place_rejects_owner_change_before_write(tmp_path, monkeypatch):
    config, _ = fixture_config(tmp_path)
    original = config.read_bytes()
    source_info = config.stat()
    verify, fstat = release.verify, release.os.fstat

    def changed_owner(descriptor):
        actual = fstat(descriptor)
        if (actual.st_dev, actual.st_ino) == (source_info.st_dev, source_info.st_ino):
            return SimpleNamespace(st_dev=actual.st_dev, st_ino=actual.st_ino, st_uid=actual.st_uid + 1,
                                   st_mode=actual.st_mode, st_nlink=actual.st_nlink)
        return actual

    def change_after_verify(path):
        result = verify(path)
        monkeypatch.setattr(release.os, "fstat", changed_owner)
        return result

    monkeypatch.setattr(release, "verify", change_after_verify)
    with pytest.raises(ValueError, match="identity changed"):
        release.build_release(config, operation="context", in_place=True)
    assert config.read_bytes() == original


def test_cli_works_outside_repo_without_dotenv_or_settings(tmp_path):
    config, _ = fixture_config(tmp_path)
    (tmp_path / ".env").write_text("AGENT_BASE_ALLOW_LOCAL_CONTAINER_SANDBOX=false\nOPENAI_API_KEY=secret-sentinel\n", encoding="utf-8")
    environment = {key: value for key, value in os.environ.items() if key.upper() in {
        "PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP", "USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA"}}
    environment.update(PYTHONUTF8="1", AGENT_BASE_SETTINGS_ENV_PATH=str(tmp_path / "must-not-read-settings.env"))
    output = tmp_path / "version"
    result = subprocess.run([sys.executable, str(ROOT / "scripts/enable_ndt_context.py"), "--config", str(config),
                             "--output-dir", str(output), "--budget-only"], cwd=tmp_path, env=environment,
                            capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert result.returncode == 0, result.stderr
    assert "secret-sentinel" not in result.stdout + result.stderr
    assert "$UNSET_MODEL_KEY" in (output / "config.yaml").read_text()
    checked = subprocess.run([sys.executable, str(ROOT / "scripts/config_release.py"), "verify", str(output)],
                             cwd=tmp_path, env=environment, capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert checked.returncode == 0, checked.stderr
    assert "candidate_sha256=" in checked.stdout


def test_cli_schema_failure_does_not_print_configuration_values(tmp_path, capsys):
    config, _ = fixture_config(tmp_path, sandbox={"use": "secret-sentinel", "upload_gid": "secret-sentinel"})
    output = tmp_path / "version"
    assert release.main(["build", "--config", str(config), "--output-dir", str(output), "--operation", "context"]) == 1
    printed = capsys.readouterr()
    assert "secret-sentinel" not in printed.out + printed.err
    assert printed.out == ""
    assert "configuration_release_failed" in printed.err
    assert not output.exists()


def test_shell_upgrade_entry_builds_synthetic_release(tmp_path):
    config, _ = fixture_config(tmp_path, config_version=0)
    original = config.read_bytes()
    output = tmp_path / "version"
    bash = shutil.which("bash")
    if os.name == "nt":
        bash = "C:/Program Files/Git/bin/bash.exe"
    assert bash and Path(bash).is_file(), "Git Bash/bash is required for repository shell entrypoints"
    environment = os.environ.copy()
    environment.update(AGENT_BASE_CONFIG_PATH=str(config), UV_PROJECT_ENVIRONMENT=str(ROOT / ".venv"), PYTHONUTF8="1")
    environment.pop("AGENT_BASE_SETTINGS_ENV_PATH", None)
    result = subprocess.run([bash, str(ROOT / "scripts/config-upgrade.sh"), "--output-dir", str(output)],
                            cwd=tmp_path, env=environment, capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert result.returncode == 0, result.stderr
    assert config.read_bytes() == original
    assert release.verify(output)["schema_version"] == 19
    assert "secret-sentinel" not in result.stdout + result.stderr


@pytest.mark.parametrize("selection", ["environment", "explicit-arguments"])
def test_shell_upgrade_preserves_callers_relative_paths(tmp_path, selection):
    config, _ = fixture_config(tmp_path, config_version=0)
    original = config.read_bytes()
    example = tmp_path / "relative-example.yaml"
    example.write_text("config_version: 21\nsandbox:\n  use: deerflow.sandbox.local:LocalSandboxProvider\nnew_field: true\n", encoding="utf-8")
    bash = "C:/Program Files/Git/bin/bash.exe" if os.name == "nt" else shutil.which("bash")
    assert bash and Path(bash).is_file()
    environment = os.environ.copy()
    environment.update(UV_PROJECT_ENVIRONMENT=str(ROOT / ".venv"), PYTHONUTF8="1",
                       # uv must not load even an explicitly inherited dotenv path.
                       UV_ENV_FILE=str(tmp_path / "must-not-read.env"))
    for name in ("AGENT_BASE_SETTINGS_ENV_PATH", "AGENT_BASE_CONFIG_PATH", "DEER_FLOW_CONFIG_PATH"):
        environment.pop(name, None)
    arguments = ["--output-dir", "relative-release", "--example", example.name]
    if selection == "environment":
        environment["AGENT_BASE_CONFIG_PATH"] = config.name
    else:
        arguments.extend(["--config", config.name])
    result = subprocess.run([bash, str(ROOT / "scripts/config-upgrade.sh"), *arguments], cwd=tmp_path,
                            env=environment, capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert result.returncode == 0, result.stderr
    assert config.read_bytes() == original
    output = tmp_path / "relative-release"
    assert release.verify(output)["schema_version"] == 21
    assert yaml.safe_load((output / "config.yaml").read_bytes())["new_field"] is True


def test_startup_does_not_run_config_migration():
    startup = (ROOT / "scripts/serve.sh").read_text(encoding="utf-8")
    assert '"$REPO_ROOT/scripts/config-upgrade.sh"' not in startup
    assert "--in-place" not in startup
