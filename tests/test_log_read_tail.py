"""Offline tests for the shared log-tail reader in logger."""

import pyclashbot.utils.logger as logger


def test_missing_file_returns_none(tmp_path):
    assert logger.read_log_tail(str(tmp_path / "missing.txt"), 5) is None


def test_directory_returns_none(tmp_path):
    assert logger.read_log_tail(str(tmp_path), 5) is None


def test_non_positive_limit_returns_empty():
    assert logger.read_log_tail("unused.txt", 0) == []


def test_returns_last_lines(tmp_path):
    log_file = tmp_path / "session.txt"
    log_file.write_text("\n".join(f"line-{index}" for index in range(10)) + "\n", encoding="utf-8")

    assert logger.read_log_tail(str(log_file), 3) == ["line-7", "line-8", "line-9"]


def test_drops_partial_first_line_when_capped(tmp_path, monkeypatch):
    log_file = tmp_path / "session.txt"
    log_file.write_text("aaaa\nbbbb\ncccc\n", encoding="utf-8")
    monkeypatch.setattr(logger, "LOG_READ_MAX_BYTES", 10)

    # Reading the last 10 bytes starts mid-line; that partial line is dropped.
    assert logger.read_log_tail(str(log_file), 5) == ["cccc"]
