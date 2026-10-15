"""Guard shared proxy limits so newly routed APIs inherit long idle waits."""

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("filename", ["nginx.conf", "nginx.local.conf"])
def test_all_proxy_routes_inherit_shared_idle_limits(filename):
    config = (ROOT / "docker" / "nginx" / filename).read_text(encoding="utf-8")
    # Config contract only; actual nginx syntax and timing need runtime checks.
    code = "\n".join(line.split("#", 1)[0] for line in config.splitlines())
    server = code.index("server {")
    first_location = code.index("location ", server)
    for directive, value in (
        ("proxy_connect_timeout", "5s"),
        ("proxy_send_timeout", "600s"),
        ("proxy_read_timeout", "600s"),
    ):
        assert code.count(directive) == 1, "a route overrides the shared timeout"
        declaration = code.index(f"{directive} {value};")
        assert server < declaration < first_location
        # Exactly http + server: do not accidentally place the default in upstream.
        prefix = code[:declaration]
        assert prefix.count("{") - prefix.count("}") == 2
