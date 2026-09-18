"""Bounded input decoding only: no filtering, FFT or engineering calculations."""

from __future__ import annotations

import csv
import hashlib
import json
import math
import struct
from collections.abc import Iterator
from pathlib import Path

from app.ndt.dataset_schemas import WaveformFormat, WaveformMetadata

CSV_HEADER = ["record", "sample", "time_us", "sensor_1_v", "sensor_2_v"]
MAX_POINTS = 8192
MAX_RECORDS = 800
MAX_CSV_LINE = 256


def bin_metadata(spec: WaveformFormat) -> WaveformMetadata:
    if not spec.oac_text:
        raise ValueError("oac_required")

    def unique_keys(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate_oac_key")
            result[key] = value
        return result

    try:
        data = json.loads(spec.oac_text, object_pairs_hook=unique_keys)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise ValueError("invalid_oac_json") from exc
    if not isinstance(data, dict):
        raise ValueError("invalid_oac_object")
    # Freeze only the observed, cross-checked acquisition dialect. Unknown
    # hardware codes/layouts are not inferred from plausible float values.
    expected = {"SmpInfo_Scan": 8192, "SmpInfo_Channels": 2, "SmpInfo_SmpDatatype": 1351, "SmpInfo_dataformat": 0}
    for key, value in expected.items():
        if type(data.get(key)) is not int or data[key] != value:
            raise ValueError("unsupported_oac_" + key)
    clock = data.get("SmpInfo_SmpClk")
    if type(clock) not in (int, float) or clock != 4:
        raise ValueError("unsupported_sample_interval")
    records = data.get("SmpInfo_DetDataSaveCounter")
    if type(records) is not int or not 1 <= records <= MAX_RECORDS:
        raise ValueError("invalid_record_count")
    return WaveformMetadata(records=records, points_per_record=8192, sample_interval_us=4.0, source="OAC text SHA256:" + hashlib.sha256(spec.oac_text.encode("utf-8")).hexdigest() + "; us/V confirmed by user 2026-09-15")


def csv_rows(path: Path) -> Iterator[tuple[int, int, float, float, float]]:
    """Strict open exchange format. No formula evaluation or unbounded line read."""
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        if handle.readline(MAX_CSV_LINE + 1).rstrip("\r\n") != ",".join(CSV_HEADER):
            raise ValueError("invalid_waveform_csv_header")
        while line := handle.readline(MAX_CSV_LINE + 1):
            if len(line) > MAX_CSV_LINE:
                raise ValueError("csv_line_too_long")
            fields = next(csv.reader([line], strict=True))
            if len(fields) != 5:
                raise ValueError("invalid_csv_columns")
            try:
                record, sample = int(fields[0]), int(fields[1])
                time_us, first, second = map(float, fields[2:])
            except ValueError as exc:
                raise ValueError("invalid_csv_number") from exc
            if not all(math.isfinite(v) for v in (time_us, first, second)):
                raise ValueError("nonfinite_sample")
            if abs(first) > 3.4028234663852886e38 or abs(second) > 3.4028234663852886e38:
                raise ValueError("sample_outside_float_range")
            yield record, sample, time_us, first, second


def validate_waveform(path: Path, size: int, spec: WaveformFormat) -> tuple[WaveformMetadata | None, str, list[str]]:
    try:
        if spec.kind == "bin-oac-f32le-v1":
            if not spec.oac_text:
                return None, "needs_parameters", ["oac_required"]
            metadata = bin_metadata(spec)
            if size != metadata.records * metadata.points_per_record * 8:
                raise ValueError("bin_size_mismatch")
            with path.open("rb") as handle:
                while block := handle.read(65536):
                    if any(not math.isfinite(value) for pair in struct.iter_unpack("<ff", block) for value in pair):
                        raise ValueError("nonfinite_sample")
            return metadata, "valid", []
        if spec.oac_text is not None:
            raise ValueError("csv_does_not_use_oac")
        count = 0
        last_record = -1
        for record, sample, time_us, _, _ in csv_rows(path):
            expected_record, expected_sample = divmod(count, MAX_POINTS)
            if record != expected_record or sample != expected_sample:
                raise ValueError("csv_record_or_sample_sequence")
            if not math.isclose(time_us, sample * 4.0, rel_tol=0, abs_tol=1e-9):
                raise ValueError("csv_time_axis_mismatch")
            if record >= MAX_RECORDS:
                raise ValueError("record_limit_exceeded")
            last_record = record
            count += 1
        if not count or count % MAX_POINTS:
            raise ValueError("incomplete_csv_record")
        return WaveformMetadata(records=last_record + 1, points_per_record=MAX_POINTS, sample_interval_us=4.0, source="waveform-csv-v1 explicit time_us and sensor_*_v columns"), "valid", []
    except (ValueError, UnicodeError, csv.Error, struct.error) as exc:
        # Numeric/decoder exceptions can contain raw content; expose only known
        # parser error codes, never exception text or data-derived fields.
        code = str(exc)
        if not code or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_" for c in code):
            code = "malformed_waveform"
        return None, "invalid", [code]


def preview_points(path: Path, spec: WaveformFormat, metadata: WaveformMetadata, record: int, channel: int, limit: int) -> list[dict]:
    if not 0 <= record < metadata.records or channel not in (0, 1) or not 2 <= limit <= 2048:
        raise ValueError("preview_selection_out_of_range")
    # Sample-index decimation, explicitly a non-authoritative preview. Always
    # include both endpoints; never create interpolated or synthetic values.
    indexes = {i * (metadata.points_per_record - 1) // (limit - 1) for i in range(limit)}
    result = []
    if spec.kind == "bin-oac-f32le-v1":
        with path.open("rb") as handle:
            handle.seek(record * metadata.points_per_record * 8)
            block = handle.read(metadata.points_per_record * 8)
        for sample in sorted(indexes):
            value = struct.unpack_from("<ff", block, sample * 8)[channel]
            result.append({"sample": sample, "time_us": sample * metadata.sample_interval_us, "voltage": value})
    else:
        for rec, sample, time_us, first, second in csv_rows(path):
            if rec > record:
                break
            if rec == record and sample in indexes:
                result.append({"sample": sample, "time_us": time_us, "voltage": (first, second)[channel]})
    return result


def export_csv(path: Path, metadata: WaveformMetadata) -> Iterator[str]:
    """Stream a reversible float32 exchange, retaining every record and sample."""
    yield ",".join(CSV_HEADER) + "\n"
    with path.open("rb") as handle:
        for record in range(metadata.records):
            block = handle.read(metadata.points_per_record * 8)
            lines = []
            for sample, (first, second) in enumerate(struct.iter_unpack("<ff", block)):
                lines.append(f"{record},{sample},{sample * metadata.sample_interval_us!r},{first!r},{second!r}\n")
                if len(lines) == 256:
                    yield "".join(lines)
                    lines.clear()
            if lines:
                yield "".join(lines)
