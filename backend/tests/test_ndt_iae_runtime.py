"""Admission and native CLI contract before a vendor license is present."""

import json
from hashlib import sha256
from pathlib import Path
from threading import Event

import pytest
from PIL import Image
from test_ndt_iae_inputs import IAE_META

from app.ndt import iae_runtime
from app.ndt.iae_settings import WAVEFORM_FIELDS, evaluation_oac3
from app.ndt.software import SoftwareCatalog


def test_iae_catalog_resolves_versioned_defaults_without_disturbing_pole(monkeypatch, tmp_path):
    monkeypatch.setenv("NDT_SOFTWARE_PLUGIN_DEPLOYMENTS_DIR", str(tmp_path))
    monkeypatch.delenv("NDT_IAE_RUNNER_SHA256", raising=False)
    packages = {package["software_id"]: package for package in SoftwareCatalog().list()}
    (operation,) = packages["iae"]["operations"]
    assert operation["recipe_id"] == iae_runtime.RECIPE_ID
    assert operation["result_kind"] == "vendor_image_unreviewed"
    assert operation["default_profile"] == {"version": iae_runtime.PROFILE_VERSION, "parameters": {"image_width": 500, "image_height": 500}}
    assert not operation["runtime"]["can_execute"]
    assert "default_profile" not in packages["telegraphpole"]["operations"][0]


def test_dimension_resolution_preserves_defaults_and_explicit_source():
    default = iae_runtime.resolve_parameters({})
    assert default["sdk_settings"] == {}
    assert default["effective_parameters"]["image_width"] == {"value": 500, "source": "sdk_default", "unit": "像素"}

    override = {"value": 640.0, "source": "用户指定", "unit": "像素"}
    resolution = iae_runtime.resolve_parameters({"image_width": override})
    assert resolution["effective_parameters"] == {
        "image_width": {**override, "value": 640},
        "image_height": default["effective_parameters"]["image_height"],
    }
    assert resolution["sdk_settings"] == {"image_size": {"width": 640, "height": 500}}
    assert resolution["algorithm_source"] == "sdk_default_or_oac3"


def test_spectrum_is_only_overridden_when_requested():
    spectrum = json.loads(IAE_META)["cSpec"]
    original = dict(spectrum)
    default = iae_runtime.resolve_parameters({}, spectrum=spectrum)
    assert default["effective_parameters"]["analysis_method"]["value"] == "sdk_default"
    assert default["sdk_settings"] == {}
    chosen = {"value": "fft", "unit": "选项", "source": "用户指定"}
    frequency = {"value": 0.05, "unit": "SDK 频率单位", "source": "用户指定"}
    explicit = iae_runtime.resolve_parameters({"analysis_method": chosen, "frequency_end": frequency}, spectrum=spectrum)
    assert explicit["effective_parameters"]["analysis_method"] == chosen
    assert explicit["sdk_settings"]["spectrum"]["m_iSpecAnaType"] == 0
    assert explicit["sdk_settings"]["spectrum"]["fxFinal"] == 0.05
    assert explicit["sdk_settings"]["spectrum"]["m_iNORML"] == spectrum["m_iNORML"]
    assert "mem_mode" not in explicit["effective_parameters"]
    assert spectrum == original
    with pytest.raises(ValueError, match="不.*使用"):
        iae_runtime.resolve_parameters({"frequency_end": frequency}, spectrum=spectrum)


def test_full_settings_resolve_waveform_and_edit_only_the_evaluation_copy():
    source = json.loads(IAE_META)
    source["cObjSet"]["m_fDesignThick1"] = 0.5
    original = json.dumps(source).encode()
    params = {
        name: {"value": value, "unit": unit, "source": "user"}
        for name, value, unit in (
            ("spectrum_display", "power", "选项"),
            ("wave_noise_treatment", "bpf", "选项"),
            ("mileage_start", 12, "m"),
            ("wave_speed", 3.5, "km/s"),
            ("detection_direction", "vertical", "选项"),
            ("point_distance_8", -2, "m"),
        )
    }
    resolved = iae_runtime.resolve_parameters(params, spectrum=source["cSpec"], full_settings=True)
    assert resolved["sdk_settings"]["spectrum"]["m_iDspSpec"] == 2
    waveform = resolved["sdk_settings"]["waveform"]
    assert tuple(waveform) == tuple(WAVEFORM_FIELDS) and waveform["wave_noise_treatment"] == 1
    assert resolved["effective_parameters"]["bandpass_lower"]["source"] == "waveform_profile"
    modified = json.loads(evaluation_oac3(original, resolved["sdk_settings"]["evaluation_oac3_overrides"]))
    assert modified["CDC"] == source["CDC"] and modified["cSpec"] == source["cSpec"]
    assert modified["cObjSet"] == {
        **source["cObjSet"], "m_fYmin": 12, "m_fIEVp": 3.5, "m_sDetDirec": "垂直", "m_fDisPoint8": -2,
    }
    with pytest.raises(ValueError, match="带通滤波"):
        iae_runtime.resolve_parameters({
            **params, "bandpass_lower": {"value": 30, "unit": "kHz", "source": "user"},
        }, spectrum=source["cSpec"], full_settings=True)


@pytest.mark.parametrize(
    "values",
    [
        {"algorithm": {"value": "MEM", "unit": "选项", "source": "用户"}},
        {"image_width": {"value": 2049, "unit": "像素", "source": "用户"}},
        {"image_height": {"value": 10.5, "unit": "像素", "source": "用户"}},
        {"image_height": {"value": 500, "unit": "厘米", "source": "用户"}},
    ],
)
def test_parameter_validation_blocks_unimplemented_or_invalid_values(values):
    with pytest.raises(ValueError):
        iae_runtime.resolve_parameters(values)


@pytest.fixture
def configured_runtime(tmp_path, monkeypatch):
    root = tmp_path / "runtime"
    root.mkdir()
    monkeypatch.setattr(iae_runtime.software_runtime, "runtime_platform", lambda: "windows")
    monkeypatch.setattr(iae_runtime.platform, "machine", lambda: "AMD64")
    monkeypatch.setattr(iae_runtime, "runtime_directory", lambda *, data_enabled=False: root.with_name("windows-data") if data_enabled else root)
    for name in (iae_runtime.RUNNER, iae_runtime.LIBRARY, iae_runtime.LICENSE):
        (root / name).write_bytes(name.encode())
    monkeypatch.setenv("NDT_IAE_RUNNER_SHA256", sha256(iae_runtime.RUNNER.encode()).hexdigest())
    monkeypatch.setattr(iae_runtime, "LIBRARY_SHA256", sha256(iae_runtime.LIBRARY.encode()).hexdigest())
    return root


def test_runtime_requires_pins_and_actual_vendor_license_check(configured_runtime, monkeypatch):
    calls = []

    def check(root, arguments, stop, timeout, **_options):
        calls.append((root, arguments, timeout))
        return 3

    monkeypatch.setattr(iae_runtime, "_run", check)
    assert not iae_runtime.runtime_status()["can_execute"]
    assert calls == [(configured_runtime, ["--check-license"], 5)]

    monkeypatch.setattr(iae_runtime, "_run", lambda *_, **_options: 0)
    assert iae_runtime.runtime_status()["can_execute"]
    (configured_runtime / iae_runtime.RUNNER).write_bytes(b"unconfigured runner")
    assert not iae_runtime.runtime_status()["can_execute"]


@pytest.fixture
def input_pair(tmp_path):
    raw, metadata = tmp_path / "data.bin", tmp_path / "data.oac3"
    raw.write_bytes(b"raw data")
    metadata.write_bytes(b"metadata")
    snapshot = {"raw_sha256": sha256(raw.read_bytes()).hexdigest(), "companion": {"sha256": sha256(metadata.read_bytes()).hexdigest()}}
    return raw, metadata, snapshot


@pytest.mark.parametrize("width", [None, 640])
def test_execute_stages_pair_and_passes_only_selected_settings(configured_runtime, input_pair, tmp_path, monkeypatch, width):
    work = tmp_path / "attempt" / "native"

    def run(root, arguments, _stop, _timeout, *, working_directory, **_options):
        assert root == configured_runtime
        assert working_directory == work
        assert arguments[:4] == ["--input-stem", str(work / "result"), "--output-stem", str(work / "result")]
        assert (work / "result.bin").read_bytes() == input_pair[0].read_bytes()
        assert (work / "result.oac3").read_bytes() == input_pair[1].read_bytes()
        assert arguments[4:] == (["--width", str(width), "--height", "500"] if width else [])
        Image.new("RGB", (width or 500, 500)).save(Path(arguments[3] + ".bmp"))
        return 0

    monkeypatch.setattr(iae_runtime, "_run", run)
    settings = {"image_width": {"value": width, "unit": "像素", "source": "用户"}} if width else {}
    receipt = iae_runtime.execute(work, *input_pair, Event(), settings)
    assert receipt["outcome"] == "succeeded"
    assert receipt["image_bmp"] == "result.bmp"
    assert receipt["vendor_result"] is None


@pytest.mark.parametrize(("exit_code", "expected"), [(3, "license_invalid"), (4, "vendor_process_failed"), (0, "invalid_vendor_result")])
def test_execute_keeps_failure_receipts_free_of_images(configured_runtime, input_pair, tmp_path, monkeypatch, exit_code, expected):
    monkeypatch.setattr(iae_runtime, "_run", lambda *_, **_options: exit_code)
    receipt = iae_runtime.execute(tmp_path / "native", *input_pair, Event(), {})
    assert receipt["outcome"] == "failed" and receipt["error_code"] == expected
    assert "image_bmp" not in receipt


def test_execute_rejects_changed_pair_and_cancelled_work(configured_runtime, input_pair, tmp_path, monkeypatch):
    monkeypatch.setattr(iae_runtime, "_run", lambda *_: pytest.fail("Changed or cancelled work reached the runner."))
    input_pair[1].write_bytes(b"changed companion")
    receipt = iae_runtime.execute(tmp_path / "changed", *input_pair, Event(), {})
    assert receipt["error_code"] == "input_changed"
    stop = Event()
    stop.set()
    receipt = iae_runtime.execute(tmp_path / "cancelled", *input_pair, stop, {})
    assert receipt["outcome"] == "cancelled"
    assert not (tmp_path / "cancelled").exists()


@pytest.mark.parametrize(("start", "step", "last", "method"), [(720, 0.5, 721, "mem"), (721, -0.5, 720, "fft")])
def test_data_execution_keeps_mileage_points_separate_from_sdk_axis(
    configured_runtime, input_pair, tmp_path, monkeypatch, start, step, last, method,
):
    data_root = configured_runtime.with_name("windows-data")
    configured_runtime.rename(data_root)
    monkeypatch.setenv("NDT_IAE_DATA_RUNNER_SHA256", sha256(iae_runtime.RUNNER.encode()).hexdigest())
    monkeypatch.setattr(iae_runtime, "DATA_LIBRARY_SHA256", sha256(iae_runtime.LIBRARY.encode()).hexdigest())
    snapshot = {
        **input_pair[2], "filename": f"检测线+{start}-{last}.bin",
        "software_metadata": {"records": 3, "spectrum_values": json.loads(IAE_META)["cSpec"]},
    }
    payload = {
        "coordinates": {"x_start": 0.125, "x_end": 0.75, "y_start": start, "y_end": last + step},
        "mileage_start_m": start, "point_interval_m": step, "impacts_per_point": 1,
        "wave_speed_km_s": 4.1, "auto_wave_speed_correction": False,
        "direction_utf8_hex": "水平".encode().hex(),
        "design_thickness_m": [0.5] * 8, "point_distances_m": [0.0] * 8,
    }

    def run(root, arguments, _stop, _timeout, *, working_directory, **_options):
        assert root == data_root and "--result-data" in arguments
        Image.new("RGB", (500, 500)).save(working_directory / "result.bmp")
        (working_directory / "result.iae.json").write_text(json.dumps(payload), encoding="utf-8")
        return 0

    monkeypatch.setattr(iae_runtime, "_run", run)
    settings = {"analysis_method": {"value": method, "unit": "选项", "source": "用户"}}
    options = {"spectrum_enabled": True, "data_enabled": True}
    result = iae_runtime.execute(tmp_path / "native", *input_pair[:2], snapshot, Event(), settings, **options)
    assert result["outcome"] == "succeeded"
    data = result["iae_result"]
    assert data["axes"]["x_quantity"] == ("frequency" if method == "fft" else "depth")
    assert data["axes"]["y_end"] == last + step
    assert data["mileage"] == {"records": 3, "last_point_m": last, "filename_range_m": [start, last], "filename_matches_points": True}
    assert data["evaluation"]["direction"] == "水平"

    # Non-finite SDK output must never be admitted with an otherwise valid bitmap.
    payload["coordinates"]["x_end"] = float("inf")
    invalid = iae_runtime.execute(tmp_path / "invalid", *input_pair[:2], snapshot, Event(), settings, **options)
    assert invalid["error_code"] == "invalid_vendor_result" and "image_bmp" not in invalid


def test_linux_iae_preflight_checks_the_linux_runner_and_vendor_license(tmp_path, monkeypatch):
    linux = tmp_path / "iae" / "linux"
    linux.mkdir(parents=True)
    monkeypatch.setenv("NDT_SOFTWARE_RUNTIME_ROOT", str(tmp_path))
    monkeypatch.setattr(iae_runtime.software_runtime, "runtime_platform", lambda: "linux")
    monkeypatch.setattr(iae_runtime.platform, "machine", lambda: "x86_64")
    for name in (iae_runtime.LINUX_RUNNER, iae_runtime.LINUX_LIBRARY, iae_runtime.LICENSE):
        (linux / name).write_bytes(name.encode())
    (linux / iae_runtime.LINUX_RUNNER).chmod(0o755)
    library_sha = sha256(iae_runtime.LINUX_LIBRARY.encode()).hexdigest()
    runner_sha = sha256(iae_runtime.LINUX_RUNNER.encode()).hexdigest()
    monkeypatch.setattr(iae_runtime, "LINUX_LIBRARY_SHA256", library_sha)
    monkeypatch.setattr(iae_runtime, "LINUX_RUNNER_SHA256", runner_sha)
    monkeypatch.delenv("NDT_IAE_DATA_RUNNER_SHA256", raising=False)
    assert iae_runtime.runtime_binary_hashes(data_enabled=True) == {
        iae_runtime.LINUX_LIBRARY: library_sha, iae_runtime.LINUX_RUNNER: runner_sha,
    }

    def check(root, arguments, _stop, _timeout, *, parent_process_group):
        assert root == linux and arguments == ["--check-license"] and parent_process_group
        return 3

    monkeypatch.setattr(iae_runtime, "_run", check)
    preflight = iae_runtime.runtime_status(data_enabled=True, parent_process_group=True)
    assert not preflight["can_execute"] and "拒绝当前授权" in preflight["blockers"][0]
