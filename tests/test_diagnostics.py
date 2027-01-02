"""Offline tests for the support diagnostics report builder."""

import pyclashbot.utils.diagnostics as diag
from pyclashbot.interface.enums import UIField
from pyclashbot.utils.versioning import __version__


def _patch_paths(monkeypatch, tmp_path):
    app_data = tmp_path / "appdata"
    log_dir = tmp_path / "logs"
    recordings = tmp_path / "recordings"
    monkeypatch.setattr(diag, "get_app_data_dir", lambda app_name: str(app_data))
    monkeypatch.setattr(diag, "get_log_dir", lambda app_name: str(log_dir))
    monkeypatch.setattr(diag, "get_recordings_dir", lambda app_name, custom_path=None: str(recordings))
    return app_data, log_dir, recordings


def test_report_includes_version_platform_and_folders(monkeypatch, tmp_path):
    app_data, log_dir, recordings = _patch_paths(monkeypatch, tmp_path)

    report = diag.build_diagnostics_report(log_path=str(tmp_path / "missing.txt"))

    assert "py-clash-bot diagnostics" in report
    assert __version__ in report
    assert "platform" in report
    assert str(app_data) in report
    assert str(log_dir) in report
    assert str(recordings) in report


def test_report_includes_log_tail(monkeypatch, tmp_path):
    _patch_paths(monkeypatch, tmp_path)
    log_file = tmp_path / "session.txt"
    log_file.write_text("\n".join(f"line-{index}" for index in range(10)) + "\n", encoding="utf-8")

    report = diag.build_diagnostics_report(log_path=str(log_file), log_tail_lines=3)

    assert "line-9" in report
    assert "line-8" in report
    assert "line-7" in report
    assert "line-6" not in report


def test_report_handles_missing_log(monkeypatch, tmp_path):
    _patch_paths(monkeypatch, tmp_path)

    report = diag.build_diagnostics_report(log_path=str(tmp_path / "nope.txt"))

    assert "not found or unreadable" in report


def test_report_handles_unreadable_log_path(monkeypatch, tmp_path):
    _patch_paths(monkeypatch, tmp_path)

    # A directory can't be read as a log file; the builder must not raise.
    report = diag.build_diagnostics_report(log_path=str(tmp_path))

    assert "not found or unreadable" in report


def test_report_includes_selected_emulator_and_jobs(monkeypatch, tmp_path):
    _patch_paths(monkeypatch, tmp_path)

    report = diag.build_diagnostics_report(
        {
            UIField.BLUESTACKS_EMULATOR_TOGGLE.value: True,
            UIField.MEMU_EMULATOR_TOGGLE.value: False,
            UIField.CLASSIC_1V1_USER_TOGGLE.value: True,
            UIField.THEME_NAME.value: "darkly",
        },
        log_path=str(tmp_path / "missing.txt"),
    )

    assert "BlueStacks" in report
    assert "classic_1v1" in report
    assert "darkly" in report


def test_report_uses_custom_recordings_folder(monkeypatch, tmp_path):
    _patch_paths(monkeypatch, tmp_path)
    custom = tmp_path / "custom-recordings"
    captured: dict[str, str | None] = {}

    def fake_recordings_dir(app_name, custom_path=None):
        captured["path"] = custom_path
        return str(custom_path or tmp_path / "recordings")

    monkeypatch.setattr(diag, "get_recordings_dir", fake_recordings_dir)

    report = diag.build_diagnostics_report(
        {UIField.RECORDING_FOLDER_PATH.value: str(custom)},
        log_path=str(tmp_path / "missing.txt"),
    )

    assert captured["path"] == str(custom)
    assert str(custom) in report


def test_log_tail_lines_zero_skips_content(monkeypatch, tmp_path):
    _patch_paths(monkeypatch, tmp_path)
    log_file = tmp_path / "session.txt"
    log_file.write_text("only-line\n", encoding="utf-8")

    report = diag.build_diagnostics_report(log_path=str(log_file), log_tail_lines=0)

    assert "only-line" not in report
    assert "(log tail disabled)" in report
