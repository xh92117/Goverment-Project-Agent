"""Structural checks for original vendor files, without guessing waveform units."""

import json
import math
import struct
from pathlib import Path


def telegraphpole_metadata(content: bytes, bin_size: int) -> dict:
    if not 0 < len(content) <= 65536:
        raise ValueError("OAC3 文件应为 1–65536 字节。")

    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("OAC3 含重复字段。")
            result[key] = value
        return result

    def reject_constant(_):
        raise ValueError("OAC3 含非有限数值。")

    try:
        data = json.loads(content.decode("utf-8-sig"), object_pairs_hook=unique, parse_constant=reject_constant)
    except (UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ValueError("OAC3 必须是有效的 UTF-8 JSON。") from exc
    if not isinstance(data, dict) or not isinstance(data.get("CDC"), dict) or not isinstance(data.get("cObjSet"), dict):
        raise ValueError("OAC3 缺少 CDC 或 cObjSet 对象。")
    cdc, pole = data["CDC"], data["cObjSet"]
    records, points, channels = cdc.get("wv_itol"), cdc.get("iScan"), cdc.get("iChlNu")
    if type(records) is not int or not 1 <= records <= 800 or type(points) is not int or points != 8192 or type(channels) is not int or channels != 2:
        raise ValueError("当前 OAC3 结构校验支持 1–800 组、每组 8192 点、2 通道。")
    if bin_size != records * points * channels * 4:
        raise ValueError("BIN 大小与 OAC3 声明的记录数、点数和通道数不符。")
    values = {}

    def finite_number(value):
        if type(value) not in (float, int):
            return False
        try:
            return math.isfinite(value)
        except OverflowError:
            return False

    for key in ("fHDesign", "fHOutLen", "fHMark3", "fV"):
        value = pole.get(key)
        if value is not None:
            if not finite_number(value):
                raise ValueError("OAC3 电杆参数须为有限数值。")
            values[key] = value
    clock = cdc.get("fSmpClk")
    if not finite_number(clock) or clock <= 0:
        raise ValueError("OAC3 缺少有效 fSmpClk。")
    return {
        "records": records,
        "points_per_record": points,
        "channels": channels,
        "declared_sample_clock": clock,
        "sample_clock_unit": None,
        "pole_values": values,
        "has_points": bool(cdc.get("Points")),
        "validation_scope": "structure_only",
    }


def telegraphpole_preview(path: Path, metadata: dict, record: int, channel: int, limit: int) -> list[dict]:
    """SDK BIN layout: record/sample/channel, float32 LE; units unconfirmed.

    Confirmed against TelegraphPole.dll ecf49af7…: OpenFile calls the BIN
    loader (RVA 0x33f0), whose fread loops use wv_itol/iScan/iChlNu.
    Min/max buckets preserve narrow extrema when reducing a full record.
    """
    count, channels = metadata["points_per_record"], metadata["channels"]
    if not 0 <= record < metadata["records"] or not 0 <= channel < channels or not 4 <= limit <= 2048:
        raise ValueError("记录、通道或预览点数超出范围。")
    with path.open("rb") as handle:
        handle.seek(record * count * channels * 4)
        content = handle.read(count * channels * 4)
    if len(content) != count * channels * 4:
        raise ValueError("BIN 记录不完整。")
    values = [row[channel] for row in struct.iter_unpack("<" + "f" * channels, content)]
    if any(not math.isfinite(value) for value in values):
        raise ValueError("此记录含非有限幅值，无法绘制波形。")
    indices = {0, count - 1}
    if count <= limit:
        indices.update(range(count))
    else:
        buckets = (limit - 2) // 2
        for bucket in range(buckets):
            start = 1 + bucket * (count - 2) // buckets
            end = 1 + (bucket + 1) * (count - 2) // buckets
            indices.add(min(range(start, end), key=values.__getitem__))
            indices.add(max(range(start, end), key=values.__getitem__))
    return [{"sample": i, "value": values[i]} for i in sorted(indices)]
