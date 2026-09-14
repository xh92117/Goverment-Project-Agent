"""Inactive NDT domain boundary: importing this package performs no I/O."""

from app.ndt.schemas import SCHEMA_VERSION, ContractHeader

__all__ = ["SCHEMA_VERSION", "ContractHeader"]
