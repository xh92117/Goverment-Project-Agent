"""Structured coordinate and evaluation data from the IAE Windows SDK."""

import math
import re
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

_NUMBER = r"[0-9]{1,9}(?:\.[0-9]{1,6})?"
_MILEAGE_SUFFIX = re.compile(rf"(?:^|[+_\s]|(?<![\d.])[-–—])({_NUMBER})\s*[-–—]\s*({_NUMBER})$")
_EightValues = Annotated[list[float], Field(min_length=8, max_length=8)]


class _ResultModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class IaeAxes(_ResultModel):
    # In the vendor bitmap these endpoints run left to right and bottom to top.
    x_start: float
    x_end: float
    y_start: float
    y_end: float
    x_quantity: Literal["depth", "frequency"]
    x_unit: Literal["m", "sdk_frequency"]
    y_unit: Literal["m"] = "m"


class IaeEvaluation(_ResultModel):
    mileage_start_m: float
    point_interval_m: float
    impacts_per_point: int
    direction: str = Field(max_length=128)
    wave_speed_km_s: float
    auto_wave_speed_correction: bool
    design_thickness_m: _EightValues
    point_distances_m: _EightValues


class IaeMileage(_ResultModel):
    records: int = Field(ge=1)
    last_point_m: float | None
    filename_range_m: tuple[float, float] | None
    filename_matches_points: bool | None


class IaeResult(_ResultModel):
    schema_version: Literal["iae-result-v1"] = "iae-result-v1"
    axes: IaeAxes
    evaluation: IaeEvaluation
    mileage: IaeMileage


def parse_sdk_result(data: dict, *, filename: str, records: int, method: str) -> IaeResult:
    values = dict(data)
    coordinates = values.pop("coordinates")
    direction = bytes.fromhex(values.pop("direction_utf8_hex")).decode("utf-8")
    evaluation = IaeEvaluation.model_validate({**values, "direction": direction})
    # For the pinned SDK, default and FFTms use the depth axis, as does explicit MEM.
    frequency_axis = method == "fft"
    axes = IaeAxes.model_validate({
        **coordinates,
        "x_quantity": "frequency" if frequency_axis else "depth",
        "x_unit": "sdk_frequency" if frequency_axis else "m",
    })
    start, step = evaluation.mileage_start_m, evaluation.point_interval_m

    def same_coordinate(left: float, right: float) -> bool:
        # Allow for GetAxis returning single-precision coordinates.
        return math.isclose(left, right, rel_tol=2e-7, abs_tol=2e-5)

    # The bitmap includes one interval past the last record in this layout.
    last = None
    if (
        evaluation.impacts_per_point == 1
        and step != 0
        and same_coordinate(axes.y_start, start)
        and same_coordinate(axes.y_end, start + records * step)
    ):
        last = start + (records - 1) * step
    suffix = _MILEAGE_SUFFIX.search(Path(filename).stem)
    filename_range = (float(suffix[1]), float(suffix[2])) if suffix else None
    matches = (
        same_coordinate(filename_range[0], start) and same_coordinate(filename_range[1], last)
        if filename_range is not None and last is not None else None
    )
    return IaeResult(
        axes=axes,
        evaluation=evaluation,
        mileage=IaeMileage(
            records=records, last_point_m=last, filename_range_m=filename_range, filename_matches_points=matches,
        ),
    )
