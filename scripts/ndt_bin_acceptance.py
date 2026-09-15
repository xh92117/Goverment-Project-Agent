"""Explicit local, disposable-state BIN/OAC acceptance; never copies inputs to Git."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import struct
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "backend"), str(ROOT / "backend/packages/harness")]


def read_oac(path: Path) -> str:
    raw = path.read_bytes()
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ValueError("Unsupported OAC text encoding")


async def run(source: Path) -> dict:
    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.gateway.project_store import ProjectStore
    from app.ndt.dataset_schemas import DatasetValidationRequest, WaveformFormat
    from app.ndt.datasets import DatasetService
    from app.ndt.migrations import upgrade_schema
    from app.ndt.repositories import NdtRepository
    from app.ndt.schemas import NdtProjectCreateRequest, NdtProjectMetadata
    from app.ndt.services import NdtProjectService
    from app.ndt.waveforms import csv_rows, export_csv
    from deerflow.config.paths import Paths

    report = {"source": str(source), "kind": "file_format_acceptance_only", "files": [], "user_confirmed": {"sample_interval_us": 4, "channels": 2, "amplitude_unit": "V"}}
    with tempfile.TemporaryDirectory(prefix="ndt-bin-acceptance-") as temporary:
        root = Path(temporary)
        engine = create_async_engine(f"sqlite+aiosqlite:///{root / 'ndt.db'}")

        @event.listens_for(engine.sync_engine, "connect")
        def foreign_keys(connection, _record):
            connection.execute("PRAGMA foreign_keys=ON")

        try:
            await upgrade_schema(engine)
            repository = NdtRepository(async_sessionmaker(engine, expire_on_commit=False))
            paths = Paths(root)
            projects = NdtProjectService(owner_user_id="acceptance", repository=repository, project_store=ProjectStore(owner_id="acceptance", paths=paths, strict_user_context=False, workspace_root_factory=lambda: root / "workspace"))
            await projects.create_project(NdtProjectCreateRequest(name="Format acceptance", project_id="format", metadata=NdtProjectMetadata(schema_version="1.0.0", method="impact_echo")), idempotency_key="project")
            service = DatasetService(owner="acceptance", repository=repository, projects=projects, paths=paths, max_file_bytes=50 * 1024 * 1024)

            async def chunks(path):
                with path.open("rb") as handle:
                    while block := handle.read(65536):
                        yield block

            for index, path in enumerate(sorted(source.glob("*.bin"))):
                companion = path.with_suffix(".OAC")
                spec = WaveformFormat(kind="bin-oac-f32le-v1", oac_text=read_oac(companion))
                imported = await service.import_raw("format", filename=path.name, chunks=chunks(path), key=path.name)
                validated = await service.validate("format", imported.dataset_id, DatasetValidationRequest(expected_version=1, waveform_format=spec), key=path.name)
                assert validated.validation_status == "valid", (path.name, validated.errors)
                assert validated.waveform is not None
                actual = await service.raw_path(validated)
                with path.open("rb") as handle:
                    original_hash = hashlib.file_digest(handle, "sha256").hexdigest()
                assert validated.raw_sha256 == original_hash
                for channel in (0, 1):
                    preview = await service.preview("format", validated.dataset_id, record=validated.waveform.records - 1, channel=channel, limit=2048)
                    assert preview.status == "ready" and len(preview.points) <= 2048 and len(preview.model_dump_json().encode()) <= 128 * 1024
                    assert preview.points[0].sample == 0 and preview.points[-1].sample == 8191
                    with path.open("rb") as handle:
                        for point in preview.points:
                            handle.seek(((validated.waveform.records - 1) * 8192 + point.sample) * 8)
                            assert point.voltage == struct.unpack("<ff", handle.read(8))[channel]
                            assert point.time_us == point.sample * 4
                report["files"].append(
                    {"filename": path.name, "raw_sha256": original_hash, "oac_sha256": hashlib.sha256(companion.read_bytes()).hexdigest(), "bytes": path.stat().st_size, "records": validated.waveform.records, "status": "valid"}
                )
                if index == 0:
                    exchange = root / "exchange.csv"
                    with exchange.open("w", encoding="utf-8", newline="") as handle:
                        handle.writelines(export_csv(actual, validated.waveform))
                    csv_dataset = await service.import_raw("format", filename="exchange.csv", chunks=chunks(exchange), key="exchange")
                    csv_validated = await service.validate("format", csv_dataset.dataset_id, DatasetValidationRequest(expected_version=1, waveform_format=WaveformFormat(kind="waveform-csv-v1")), key="exchange")
                    assert csv_validated.validation_status == "valid"
                    restored_hash = hashlib.sha256()
                    for _, _, _, first, second in csv_rows(exchange):
                        restored_hash.update(struct.pack("<ff", first, second))
                    assert restored_hash.hexdigest() == original_hash
                    report["exchange_roundtrip"] = {"source": path.name, "restored_sha256": restored_hash.hexdigest(), "pass": True}
                    corrupted = root / "truncated.bin"
                    corrupted.write_bytes(path.read_bytes()[:-1])
                    invalid = await service.import_raw("format", filename="truncated.bin", chunks=chunks(corrupted), key="truncated")
                    checked = await service.validate("format", invalid.dataset_id, DatasetValidationRequest(expected_version=1, waveform_format=spec), key="truncated")
                    assert checked.validation_status == "invalid" and checked.errors == ["bin_size_mismatch"]
                    report["truncated_real_copy_rejected"] = True
                if (index + 1) % 20 == 0:
                    print(f"Validated {index + 1} BIN/OAC pairs", flush=True)
            assert report["files"], "No BIN inputs found"
        finally:
            await engine.dispose()
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.suffix != ".json" or args.output.resolve().is_relative_to(args.source.resolve()):
        parser.error("Write a JSON report outside the original input directory.")
    from ndt_baseline import isolated_environment

    with tempfile.TemporaryDirectory(prefix="ndt-bin-config-") as environment:
        clean_environment = isolated_environment(Path(environment))
        os.environ.clear()
        os.environ.update(clean_environment)
        output = asyncio.run(run(args.source.resolve()))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"PASS: {len(output['files'])} real BIN/OAC pairs; reversible CSV exchange; truncated copy rejected")
