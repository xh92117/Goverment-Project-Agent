"""Durable calculations for explicitly selected synthetic observation tables."""

from __future__ import annotations

import asyncio
import csv
import io
import re
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal, localcontext
from hashlib import sha256
from pathlib import Path
from typing import Literal

from pydantic import Field
from sqlalchemy import exists, select
from sqlalchemy.exc import IntegrityError

from app.ndt.datasets import DatasetIntegrityError, DatasetService, DatasetTooLargeError
from app.ndt.document_acceptance import visible_markdown_lines
from app.ndt.json_utils import canonical_json_hash
from app.ndt.models import NdtDeletedResourceRow, NdtDeliverableRow, NdtDeliverableVersionRow, NdtDemoResultRow
from app.ndt.services import NdtConflictError, NdtNotFoundError
from app.ndt.software import Digest, StrictModel

MAX_DEMO_BYTES = 128 * 1024
MAX_DEMO_ROWS = 100
DEMO_FORMULA = "round-trip-distance-v1"
DEMO_NOTICE = "演示计算，仅用于教学或流程验证。反射距离基于记录中的波速和往返时；不可据此判定实际桩长或质量。"

_HEADERS = {"specimen_id", "record_index", "wave_speed_m_s", "round_trip_ms", "data_origin"}
_DECIMAL = re.compile(r"\d{1,12}(?:\.\d{1,9})?", re.ASCII)
_KEY = re.compile(r"[^\W_][\w.\-]{0,79}")


class DemoObservationInput(StrictModel):
    dataset_id: str = Field(min_length=1, max_length=64)
    dataset_version: int = Field(ge=1)
    raw_sha256: Digest
    input_format: Literal["pile-round-trip-csv-v1"]


class DemoCalculateRequest(DemoObservationInput):
    source_plan_version_id: str | None = Field(default=None, min_length=1, max_length=64)


class DemoObservation(StrictModel):
    source_row: int
    specimen_id: str
    record_index: int
    wave_speed_m_s: str
    round_trip_ms: str | None
    distance_m: str | None
    missing_reason: Literal["round_trip_ms_missing"] | None


class DemoResultSummary(StrictModel):
    demo_result_id: str
    project_id: str
    dataset_id: str
    dataset_version: int
    dataset_filename: str
    raw_sha256: Digest
    source_plan_version_id: str | None
    input_format: Literal["pile-round-trip-csv-v1"]
    formula_version: Literal["round-trip-distance-v1"]
    calculation_method: Literal["low_strain"]
    data_origin: Literal["synthetic"]
    notice: str
    formula: str
    valid_count: int
    missing_count: int
    mean_distance_m: str | None
    content_sha256: Digest
    created_at: datetime


class DemoResultResponse(DemoResultSummary):
    rows: list[DemoObservation]


def _number(value: str, name: str, source_row: int) -> Decimal:
    if not _DECIMAL.fullmatch(value) or Decimal(value) <= 0:
        raise ValueError(f"第 {source_row} 行的 {name} 须为正数，单位由表头确定。")
    return Decimal(value)


def parse_observations(raw: bytes) -> dict:
    """Decode only the registered UTF-8 synthetic format and use decimal arithmetic."""
    if len(raw) > MAX_DEMO_BYTES:
        raise DatasetTooLargeError("演示读数表超过大小限制。")
    try:
        data = io.StringIO(raw.decode("utf-8-sig"), newline="")
    except UnicodeDecodeError as exc:
        raise ValueError("演示读数表须为 UTF-8 CSV。") from exc
    rows = []
    distances = []
    specimen_ids = set()
    record_indexes = set()
    try:
        records = csv.reader(data, strict=True)
        fields = next(records, [])
        if len(fields) != len(_HEADERS) or set(fields) != _HEADERS:
            raise ValueError("演示读数表须包含 specimen_id、record_index、wave_speed_m_s、round_trip_ms 和 data_origin 字段。")
        with localcontext() as context:
            context.prec = 50
            for cells in records:
                source_row = records.line_num
                if len(rows) >= MAX_DEMO_ROWS:
                    raise DatasetTooLargeError("演示读数表超过行数限制。")
                if len(cells) != len(fields) or any("\n" in item or "\r" in item for item in cells):
                    raise ValueError(f"第 {source_row} 行的列数或格式不正确。")
                record = dict(zip(fields, map(str.strip, cells), strict=True))
                specimen_id = record["specimen_id"]
                record_index_text = record["record_index"]
                if not _KEY.fullmatch(specimen_id) or not re.fullmatch(r"[0-9]{1,9}", record_index_text):
                    raise ValueError(f"第 {source_row} 行的试件编号或记录索引不合法。")
                record_index = int(record_index_text)
                if specimen_id in specimen_ids or record_index in record_indexes:
                    raise ValueError(f"第 {source_row} 行的试件编号或记录索引重复。")
                specimen_ids.add(specimen_id)
                record_indexes.add(record_index)
                if record["data_origin"] != "synthetic":
                    raise ValueError(f"第 {source_row} 行需声明 data_origin 为 synthetic。")
                speed = _number(record["wave_speed_m_s"], "wave_speed_m_s", source_row)
                time = _number(record["round_trip_ms"], "round_trip_ms", source_row) if record["round_trip_ms"] else None
                distance = speed * time / Decimal(2000) if time is not None else None
                if distance is not None:
                    distances.append(distance)
                rows.append(DemoObservation(
                    source_row=source_row,
                    specimen_id=specimen_id,
                    record_index=record_index,
                    wave_speed_m_s=format(speed, "f"),
                    round_trip_ms=format(time, "f") if time is not None else None,
                    distance_m=_distance_text(distance) if distance is not None else None,
                    missing_reason="round_trip_ms_missing" if distance is None else None,
                ).model_dump(mode="json"))
            if not rows:
                raise ValueError("演示读数表至少需要一条记录。")
            mean = _distance_text(sum(distances) / len(distances)) if distances else None
    except csv.Error as exc:
        raise ValueError("演示读数表的 CSV 结构不合法。") from exc
    return {"rows": rows, "valid_count": len(distances), "missing_count": len(rows) - len(distances), "mean_distance_m": mean}


def _distance_text(distance: Decimal) -> str:
    return format(distance.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f")


def demo_report_table_marker(result_id: str) -> str:
    return "{{ndt_demo_result:" + result_id + "}}"


def render_demo_result_table(snapshot: dict) -> str:
    """Use persisted fields to assemble the Markdown table and its scope note."""
    lines = [
        "| 试件编号 | 往返时间（ms） | 演示反射距离（m） |",
        "| --- | ---: | ---: |",
    ]
    for row in snapshot["rows"]:
        lines.append(f"| {row['specimen_id']} | {row['round_trip_ms'] or '缺测'} | {row['distance_m'] or '—'} |")
    mean = snapshot["mean_distance_m"]
    mean_text = f"{mean} m" if mean is not None else "无有效记录"
    lines.extend([
        "",
        f"合成读数共 {len(snapshot['rows'])} 条，有效 {snapshot['valid_count']} 条，缺测 {snapshot['missing_count']} 条。有效均值为 {mean_text}。",
        "",
        snapshot["notice"],
    ])
    return "\n".join(lines)


def demo_report_table_present(body: str, snapshot: dict) -> bool:
    """Check the authoritative table and notice in visible Markdown."""
    expected = [line.strip() for line in render_demo_result_table(snapshot).splitlines()]
    lines = [line.strip() for line in visible_markdown_lines(body)]
    return any(lines[index:index + len(expected)] == expected for index in range(len(lines)))


def _read_verified(path: Path, expected_sha256: str) -> bytes:
    # Validate the exact bytes parsed even if the file changed after the manifest check.
    with path.open("rb") as handle:
        raw = handle.read(MAX_DEMO_BYTES + 1)
    if len(raw) > MAX_DEMO_BYTES or sha256(raw).hexdigest() != expected_sha256:
        raise DatasetIntegrityError("演示读数表原件与数据集版本不一致。")
    return raw


class DemoResultService:
    def __init__(self, datasets: DatasetService):
        self.datasets = datasets
        self.owner = datasets.owner
        self._sf = datasets.repository._sf

    def _query(self, project_id: str):
        return select(NdtDemoResultRow).where(NdtDemoResultRow.owner_user_id == self.owner, NdtDemoResultRow.project_id == project_id)

    async def get(self, project_id: str, result_id: str) -> DemoResultResponse:
        await self.datasets.projects.get_project(project_id)
        async with self._sf() as session:
            row = await session.scalar(self._query(project_id).where(NdtDemoResultRow.result_id == result_id))
            if row is None:
                raise NdtNotFoundError("演示结果不存在。")
            return self._response(row)

    async def list(self, project_id: str, *, limit: int, offset: int = 0) -> list[DemoResultSummary]:
        await self.datasets.projects.get_project(project_id)
        async with self._sf() as session:
            rows = (await session.scalars(self._query(project_id).order_by(
                NdtDemoResultRow.created_at.desc(), NdtDemoResultRow.result_id,
            ).offset(offset).limit(limit))).all()
            return [DemoResultSummary.model_validate(self._response(row).model_dump(exclude={"rows"})) for row in rows]

    @staticmethod
    def _response(row: NdtDemoResultRow) -> DemoResultResponse:
        persisted = (row.project_id, row.dataset_id, row.dataset_version, row.source_plan_version_id)
        declared = tuple(row.snapshot.get(field) for field in ("project_id", "dataset_id", "dataset_version", "source_plan_version_id"))
        if (persisted != declared or canonical_json_hash(row.snapshot) != row.content_sha256
                or canonical_json_hash([row.owner_user_id, row.content_sha256]) != row.result_id):
            raise DatasetIntegrityError("演示结果摘要不一致。")
        return DemoResultResponse.model_validate({
            **row.snapshot, "demo_result_id": row.result_id, "content_sha256": row.content_sha256,
            "created_at": row.created_at.replace(tzinfo=UTC) if row.created_at.tzinfo is None else row.created_at,
        })

    async def _load_observations(self, project_id: str, request: DemoObservationInput):
        snapshot = await self.datasets.get(project_id, request.dataset_id, version=request.dataset_version)
        if snapshot.raw_sha256 != request.raw_sha256:
            raise NdtConflictError("演示读数表的原件摘要与所选版本不一致。")
        if snapshot.source_format != "unconfirmed" or snapshot.companion:
            raise ValueError("演示计算使用独立的合成读数表。请选择读数表附件。")
        if snapshot.size_bytes > MAX_DEMO_BYTES:
            raise DatasetTooLargeError("演示读数表超过大小限制。")
        path = await self.datasets.raw_path(snapshot)
        raw = await asyncio.to_thread(_read_verified, path, snapshot.raw_sha256)
        return snapshot, await asyncio.to_thread(parse_observations, raw)

    async def check_input(self, project_id: str, request: DemoObservationInput) -> dict:
        snapshot, parsed = await self._load_observations(project_id, request)
        return {**request.model_dump(mode="json"), "observation_count": len(parsed["rows"]), "data_origin": "synthetic",
                "size_bytes": snapshot.size_bytes, "valid_count": parsed["valid_count"], "missing_count": parsed["missing_count"]}

    async def calculate(self, project_id: str, request: DemoCalculateRequest) -> DemoResultResponse:
        snapshot, parsed = await self._load_observations(project_id, request)
        payload = {
            "project_id": project_id, "dataset_id": request.dataset_id, "dataset_version": request.dataset_version,
            "dataset_filename": snapshot.filename, "raw_sha256": snapshot.raw_sha256,
            "source_plan_version_id": request.source_plan_version_id, "input_format": request.input_format,
            "formula_version": DEMO_FORMULA, "formula": "distance_m = wave_speed_m_s × round_trip_ms / 2000",
            "calculation_method": "low_strain", "notice": DEMO_NOTICE, "data_origin": "synthetic", **parsed,
        }
        digest = canonical_json_hash(payload)
        result_id = canonical_json_hash([self.owner, digest])
        try:
            async with self._sf.begin() as session:
                existing = await session.scalar(self._query(project_id).where(NdtDemoResultRow.result_id == result_id))
                if existing is not None:
                    return self._response(existing)
                if request.source_plan_version_id is not None:
                    plan_exists = await session.scalar(select(NdtDeliverableVersionRow.deliverable_version_id).join(
                        NdtDeliverableRow, NdtDeliverableVersionRow.deliverable_id == NdtDeliverableRow.deliverable_id,
                    ).where(
                        NdtDeliverableVersionRow.owner_user_id == self.owner, NdtDeliverableVersionRow.project_id == project_id,
                        NdtDeliverableVersionRow.deliverable_version_id == request.source_plan_version_id,
                        NdtDeliverableRow.owner_user_id == self.owner, NdtDeliverableRow.project_id == project_id,
                        NdtDeliverableRow.deliverable_type == "plan",
                        ~exists().where(
                            NdtDeletedResourceRow.owner_user_id == self.owner,
                            NdtDeletedResourceRow.kind == "deliverable",
                            NdtDeletedResourceRow.resource_id == NdtDeliverableRow.deliverable_id,
                        ),
                    ))
                    if plan_exists is None:
                        raise NdtNotFoundError("指定项目内的方案版本不存在。")
                row = NdtDemoResultRow(
                    result_id=result_id, owner_user_id=self.owner, project_id=project_id, dataset_id=request.dataset_id,
                    dataset_version=request.dataset_version, source_plan_version_id=request.source_plan_version_id,
                    content_sha256=digest, snapshot=payload, created_at=datetime.now(UTC),
                )
                session.add(row)
                return self._response(row)
        except IntegrityError:
            # A concurrent calculation of the same immutable input can win the insert.
            async with self._sf() as session:
                existing = await session.scalar(self._query(project_id).where(NdtDemoResultRow.result_id == result_id))
                if existing is not None:
                    return self._response(existing)
            raise
