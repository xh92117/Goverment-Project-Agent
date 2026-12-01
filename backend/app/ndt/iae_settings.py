"""IAE settings for the Windows SDK's complete parameter contract."""

import json

from app.ndt.software_inputs import FLOAT32_MAX, _oac3

FULL_SETTINGS_VERSION = "1.3.0"
SWITCH = ("off", "on")

# Order matches SetWaveAnaParams, which accepts all ten arguments at once.
# The profile only supplies missing arguments for explicit waveform overrides.
WAVEFORM_FIELDS = {
    "baseline_correction": ("选项", SWITCH, "off"),
    "wave_noise_treatment": ("选项", ("none", "bpf", "emd", "wavelet", "least_squares", "hamming"), "none"),
    "wave_smoothing_passes": ("次", "integer", 0),
    "wave_integration": ("选项", ("acceleration", "velocity", "displacement"), "acceleration"),
    "trigger_noise_factor": ("系数", "number", 0),
    "bandpass_upper": ("kHz", "number", 25),
    "bandpass_lower": ("kHz", "number", 0.5),
    "bandpass_transition": ("kHz", "number", 0.1),
    "emd_remove_order": ("阶", "integer", 1),
    "emd_skip_points": ("点", "integer", 1),
}

EVALUATION_FIELDS = {
    "mileage_start": ("m_fYmin", "m", "signed"),
    "point_interval": ("m_fDy", "m", "signed"),
    "impacts_per_point": ("m_iYNum", "次", "integer"),
    "detection_direction": ("m_sDetDirec", "选项", {"horizontal": "水平", "vertical": "垂直"}),
    "wave_speed": ("m_fIEVp", "km/s", "positive"),
    "auto_wave_speed_correction": ("m_bModVpStr", "选项", {"off": False, "on": True}),
    **{f"design_thickness_{i}": (f"m_fDesignThick{i}", "m", "number") for i in range(1, 9)},
    **{f"point_distance_{i}": (f"m_fDisPoint{i}", "m", "signed") for i in range(1, 9)},
}


def _number(name, value, kind):
    if type(value) not in (int, float) or not -FLOAT32_MAX <= value <= FLOAT32_MAX:
        raise ValueError(f"参数 {name} 须为有效数值。")
    if (kind != "signed" and value < 0) or (kind == "positive" and value == 0):
        raise ValueError(f"参数 {name} 超出取值范围。")
    if kind == "integer":
        if not 0 <= value < 2**31 or value != int(value):
            raise ValueError(f"参数 {name} 须为有效整数。")
        return int(value)
    return value


def resolve_extra_settings(values, settings, effective):
    if values.keys() & WAVEFORM_FIELDS.keys():
        waveform = {}
        for name, (unit, kind, default) in WAVEFORM_FIELDS.items():
            supplied = values.get(name, {"value": default, "unit": unit, "source": "waveform_profile"})
            value = supplied["value"]
            if supplied["unit"] != unit:
                raise ValueError(f"参数 {name} 的单位应为 {unit}。")
            if isinstance(kind, tuple):
                if value not in kind:
                    raise ValueError(f"参数 {name} 的取值不正确。")
                waveform[name] = kind.index(value)
            else:
                waveform[name] = _number(name, value, kind)
            effective[name] = supplied
        if waveform["wave_noise_treatment"] == 1 and not (
            waveform["bandpass_lower"] < waveform["bandpass_upper"] and waveform["bandpass_transition"] > 0
        ):
            raise ValueError("带通滤波上限须大于下限，过渡频率须为正。")
        settings["waveform"] = waveform

    evaluation = {}
    for name, (key, unit, kind) in EVALUATION_FIELDS.items():
        if name not in values:
            continue
        supplied = values[name]
        value = supplied["value"]
        if supplied["unit"] != unit:
            raise ValueError(f"参数 {name} 的单位应为 {unit}。")
        if isinstance(kind, dict):
            if value not in kind:
                raise ValueError(f"参数 {name} 的取值不正确。")
            evaluation[key] = kind[value]
        else:
            evaluation[key] = _number(name, value, kind)
            if name in ("point_interval", "impacts_per_point") and evaluation[key] == 0:
                raise ValueError(f"参数 {name} 须为非零值。")
        effective[name] = supplied
    if evaluation:
        settings["evaluation_oac3_overrides"] = evaluation


def evaluation_oac3(content, overrides):
    """AnaFile reloads these settings from its input companion."""
    document = _oac3(content)
    document["cObjSet"].update(overrides)
    staged = json.dumps(document, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    if len(staged) > 65536:
        raise ValueError("应用 IAE 评估参数后的 OAC3 超出大小限制。")
    return staged
