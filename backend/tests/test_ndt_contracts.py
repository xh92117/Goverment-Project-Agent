"""Version rejection, checked-in schema consistency and import purity."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.ndt import SCHEMA_VERSION, ContractHeader

ROOT = Path(__file__).resolve().parents[2]


def test_contract_example_and_schema_agree():
    example = (ROOT / "contracts/ndt/header.example.json").read_text(encoding="utf-8")
    header = ContractHeader.model_validate_json(example)
    assert header.schema_version == SCHEMA_VERSION
    assert json.loads(header.model_dump_json()) == json.loads(example)
    schema = json.loads((ROOT / "contracts/ndt/header.schema.json").read_text(encoding="utf-8"))
    assert schema == ContractHeader.model_json_schema()


@pytest.mark.parametrize("payload", [{}, {"schema_version": "2.0.0"}, {"schema_version": "1.0"}, {"schema_version": 1}, {"schema_version": None}, {"schema_version": True}, {"schema_version": "1.0.0", "owner_user_id": "someone-else"}])
def test_contract_rejects_missing_unknown_or_unexpected_input(payload):
    with pytest.raises(ValidationError):
        ContractHeader.model_validate(payload)


def test_contract_version_cannot_be_changed_after_validation():
    header = ContractHeader(schema_version=SCHEMA_VERSION)
    with pytest.raises(ValidationError):
        header.schema_version = "2.0.0"


def test_domain_import_has_no_runtime_side_effects(tmp_path):
    code = """
import os
import sys

def reject_side_effects(event, args):
    if event in {"os.mkdir", "os.remove", "os.rename", "subprocess.Popen", "socket.connect", "socket.bind", "ctypes.dlopen"}:
        raise AssertionError((event, args))
    if event == "open" and args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
        raise AssertionError((event, args))

sys.addaudithook(reject_side_effects)
from app.ndt import ContractHeader
assert ContractHeader(schema_version="1.0.0").schema_version == "1.0.0"
assert not any(name.startswith(("app.gateway", "deerflow", "ctypes")) for name in sys.modules)
"""
    env = {**os.environ, "PYTHONPATH": str(ROOT / "backend"), "PYTHONDONTWRITEBYTECODE": "1"}
    result = subprocess.run([sys.executable, "-B", "-c", code], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    assert not list(tmp_path.iterdir())
