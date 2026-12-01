"""Structural checks for original vendor files, without guessing waveform units."""

import json
import math
import struct
from pathlib import Path

from app.ndt.dataset_schemas import MAX_RAW_PREVIEW_POINTS, PairSoftwareId, PairSourceFormat, PairValidatorVersion

POLE_VALUES = ("fHDesign", "fHOutLen", "fHMark3", "fV")
IAE_IMPACT_FLOATS = ("m_fIEVp", "m_fDy", "m_fYmin")
IAE_SPECTRUM_ENUMS = {
    "m_iSpecAnaType": range(3),
    "m_iDspSpec": range(3),
    "m_iFFTType": range(2),
    "m_iMEMMode": range(3),
}
IAE_SPECTRUM_SWITCHES = ("m_iMODPULSE", "m_iNORML", "m_iSMOOTHFFT", "m_iMODSENRESN")
IAE_SPECTRUM_FLOATS = ("m_fSENDOMFRQ", "m_fSENDAMPRATIO", "fTmax", "fTmin", "fTint", "fxStart", "fxFinal")
FLOAT32_MAX = 3.4028234663852886e38


def _oac3(content: bytes) -> dict:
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
    return data


def _finite_number(value) -> bool:
    if type(value) not in (float, int):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _float32_number(value) -> bool:
    return _finite_number(value) and abs(value) <= FLOAT32_MAX


def _int32(value) -> bool:
    return type(value) is int and -(2**31) <= value < 2**31


def _telegraphpole_metadata(data: dict, bin_size: int) -> dict:
    cdc, pole = data["CDC"], data["cObjSet"]
    records, points, channels = cdc.get("wv_itol"), cdc.get("iScan"), cdc.get("iChlNu")
    if type(records) is not int or not 1 <= records <= 800 or type(points) is not int or points != 8192 or type(channels) is not int or channels != 2:
        raise ValueError("当前 OAC3 结构校验支持 1–800 组、每组 8192 点、2 通道。")
    if bin_size != records * points * channels * 4:
        raise ValueError("BIN 大小与 OAC3 声明的记录数、点数和通道数不符。")
    values = {}

    for key in POLE_VALUES:
        value = pole.get(key)
        if value is not None:
            if not _finite_number(value):
                raise ValueError("OAC3 电杆参数须为有限数值。")
            values[key] = value
    clock = cdc.get("fSmpClk")
    if not _finite_number(clock) or clock <= 0:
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


def telegraphpole_metadata(content: bytes, bin_size: int) -> dict:
    return _telegraphpole_metadata(_oac3(content), bin_size)


def _iae_metadata(data: dict, bin_size: int) -> dict:
    cdc, impact, spectrum = data["CDC"], data["cObjSet"], data.get("cSpec")
    if not isinstance(spectrum, dict):
        raise ValueError("IAE OAC3 缺少 cSpec 频谱参数对象。")
    records, points, channels = cdc.get("wv_itol"), cdc.get("iScan"), cdc.get("iChlNu")
    if type(records) is not int or records < 1 or type(points) is not int or points != 8192 or type(channels) is not int or channels != 1:
        raise ValueError("当前 IAE OAC3 结构校验支持每组 8192 点、单通道的记录。")
    if bin_size != records * points * channels * 4:
        raise ValueError("BIN 大小与 IAE OAC3 声明的记录数、点数和通道数不符。")
    clock = cdc.get("fSmpClk")
    if not _float32_number(clock) or clock <= 0:
        raise ValueError("IAE OAC3 缺少有效 fSmpClk。")
    rows = cdc.get("Points")
    if not isinstance(rows, dict) or len(rows) != records:
        raise ValueError("IAE OAC3 的 CDC.Points 数量必须与记录数一致。")
    for index in range(records):
        row = rows.get(str(index))
        if not isinstance(row, list) or len(row) != 5 or not all(_float32_number(value) for value in row):
            raise ValueError("IAE OAC3 的 CDC.Points 须按记录从 0 编号且每条含 5 个有限数值。")
    for name in IAE_IMPACT_FLOATS:
        if not _float32_number(impact.get(name)):
            raise ValueError(f"IAE OAC3 缺少有效 cObjSet.{name}。")
    line_count = impact.get("m_iYNum")
    if not _int32(line_count) or line_count < 1:
        raise ValueError("IAE OAC3 缺少有效 cObjSet.m_iYNum。")
    for name, allowed in IAE_SPECTRUM_ENUMS.items():
        value = spectrum.get(name)
        if type(value) is not int or value not in allowed:
            raise ValueError(f"IAE OAC3 缺少有效 cSpec.{name}。")
    for name in IAE_SPECTRUM_SWITCHES:
        if not _int32(spectrum.get(name)):
            raise ValueError(f"IAE OAC3 缺少有效 cSpec.{name}。")
    for name in IAE_SPECTRUM_FLOATS:
        if not _float32_number(spectrum.get(name)):
            raise ValueError(f"IAE OAC3 缺少有效 cSpec.{name}。")
    return {
        "records": records,
        "points_per_record": points,
        "channels": channels,
        "declared_sample_clock": clock,
        "sample_clock_unit": None,
        "impact_values": {name: impact[name] for name in (*IAE_IMPACT_FLOATS, "m_iYNum")},
        "spectrum_values": {name: spectrum[name] for name in (*IAE_SPECTRUM_ENUMS, *IAE_SPECTRUM_SWITCHES, *IAE_SPECTRUM_FLOATS)},
        "has_points": True,
        "validation_scope": "structure_only",
    }


def iae_metadata(content: bytes, bin_size: int) -> dict:
    return _iae_metadata(_oac3(content), bin_size)


def pair_metadata(content: bytes, bin_size: int, *, software_id: PairSoftwareId | None = None) -> tuple[PairSourceFormat, PairValidatorVersion, dict]:
    data = _oac3(content)
    obj = data["cObjSet"]
    impact_markers = any(name in obj for name in (*IAE_IMPACT_FLOATS, "m_iYNum"))
    pole_markers = any(name in obj for name in POLE_VALUES)
    if impact_markers and pole_markers:
        raise ValueError("OAC3 同时包含 IAE 和电杆的特征字段，请核对并上传对应软件的原件。")
    if software_id == "iae" and pole_markers:
        raise ValueError("OAC3 含电杆参数，请核对所选 IAE 软件和原件。")
    if software_id == "iae" or (software_id is None and impact_markers):
        return "iae-oac3-bin-v1", "iae-structure-v1", _iae_metadata(data, bin_size)
    if software_id not in (None, "telegraphpole"):
        raise ValueError("成对原件应选择 IAE 或电杆软件。")
    if impact_markers:
        raise ValueError("OAC3 含 IAE 冲击回波参数，请核对所选电杆软件和原件。")
    return "telegraphpole-oac3-bin-v1", "telegraphpole-structure-v1", _telegraphpole_metadata(data, bin_size)


def paired_waveform_preview(
    path: Path, metadata: dict, record: int, channel: int, limit: int,
    *, start_sample: int = 0, end_sample: int | None = None,
) -> list[dict]:
    """Preview the validated vendor layout as raw float32 LE sample values.

    TelegraphPole uses interleaved channels. The validated IAE layout is single-channel.
    Min/max buckets preserve narrow extrema when reducing a full record.
    """
    record_size, channels = metadata["points_per_record"], metadata["channels"]
    if not 0 <= record < metadata["records"] or not 0 <= channel < channels or not 4 <= limit <= MAX_RAW_PREVIEW_POINTS:
        raise ValueError("记录、通道或预览点数超出范围。")
    end_sample = record_size if end_sample is None else end_sample
    if not 0 <= start_sample < end_sample <= record_size:
        raise ValueError("采样窗口超出记录范围。")
    count = end_sample - start_sample
    with path.open("rb") as handle:
        handle.seek((record * record_size + start_sample) * channels * 4)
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
    return [{"sample": start_sample + i, "value": values[i]} for i in sorted(indices)]
