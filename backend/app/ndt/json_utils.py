"""Stable JSON bytes for NDT persisted identities and authority bindings."""

import hashlib
import json


def canonical_json(value):
    """Keep the existing JSON contract, including stdlib type/error behavior."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def canonical_json_hash(value):
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()
