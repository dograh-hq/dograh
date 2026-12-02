import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def dev_cli(tmp_path, monkeypatch):
    script = Path(__file__).resolve().parents[2] / "scripts/dev.py"
    spec = importlib.util.spec_from_file_location("dev_cli", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "LOG_DIR", tmp_path)
    return module


@pytest.mark.parametrize("change", ["replace", "rename gap", "truncate"])
def test_follow_resumes_at_start_of_new_log(dev_cli, tmp_path, monkeypatch, change):
    log = tmp_path / "api.log"
    log.write_text("starting the original API process\n")
    lines = []
    monkeypatch.setattr(dev_cli, "say", lines.append)

    replacement = (
        "restarted\n" if change == "truncate" else "restarted\n" + "x" * 100 + "\n"
    )
    polls = iter(range(2 if change == "rename gap" else 1))

    def poll(_delay):
        step = next(polls, None)
        if step is None:
            raise KeyboardInterrupt
        if step == 0 and change != "truncate":
            log.rename(tmp_path / "api.log.1")
        if change != "rename gap" or step == 1:
            log.write_text(replacement)

    monkeypatch.setattr(dev_cli.time, "sleep", poll)
    assert dev_cli.cmd_logs(SimpleNamespace(name="api", run=None, follow=True)) == 0
    assert lines == ["api │ starting the original API process"] + [
        "api │ " + line for line in replacement.splitlines()
    ]


def test_follow_reads_new_appends_without_replaying_the_initial_tail(
    dev_cli, tmp_path, monkeypatch
):
    log = tmp_path / "api.log"
    log.write_text("old\n" + "x" * 3999 + "\n")
    lines = []
    monkeypatch.setattr(dev_cli, "say", lines.append)

    polls = iter([True])

    def poll(_delay):
        if not next(polls, False):
            raise KeyboardInterrupt
        with log.open("a") as writer:
            writer.write("append\n")

    monkeypatch.setattr(dev_cli.time, "sleep", poll)
    assert dev_cli.cmd_logs(SimpleNamespace(name="api", run=None, follow=True)) == 0
    assert lines == ["api │ " + "x" * 3999, "api │ append"]


@pytest.mark.parametrize("gap", [False, True])
def test_follow_drains_old_log_before_reading_replacement(
    dev_cli, tmp_path, monkeypatch, gap
):
    log = tmp_path / "api.log"
    log.write_text("started\n")
    lines = []
    monkeypatch.setattr(dev_cli, "say", lines.append)
    polls = iter(range(2 if gap else 1))

    def poll(_delay):
        step = next(polls, None)
        if step is None:
            raise KeyboardInterrupt
        if step == 0:
            with log.open("a") as writer:
                writer.write("last message before restart\n")
            log.rename(tmp_path / "api.log.1")
        if not gap or step == 1:
            log.write_text("restarted\n")

    monkeypatch.setattr(dev_cli.time, "sleep", poll)
    assert dev_cli.cmd_logs(SimpleNamespace(name="api", run=None, follow=True)) == 0
    assert lines == [
        "api │ started",
        "api │ last message before restart",
        "api │ restarted",
    ]


@pytest.mark.parametrize("gap", [False, True])
def test_follow_rotation_before_first_open(dev_cli, tmp_path, monkeypatch, gap):
    log = tmp_path / "api.log"
    log.write_text("original\n")
    replacement = "first replacement line\n" + "x" * 5000 + "\n"
    lines = []
    monkeypatch.setattr(dev_cli, "say", lines.append)
    original_open = Path.open
    rotated = False

    def open_log(path, *args, **kwargs):
        nonlocal rotated
        if path == log and args == ("rb",) and not rotated:
            rotated = True
            log.rename(tmp_path / "api.log.1")
            if not gap:
                log.write_text(replacement)
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_log)
    polls = iter([True] if gap else [])

    def poll(_delay):
        if not next(polls, False):
            raise KeyboardInterrupt
        log.write_text(replacement)

    monkeypatch.setattr(dev_cli.time, "sleep", poll)
    assert dev_cli.cmd_logs(SimpleNamespace(name="api", run=None, follow=True)) == 0
    assert "api │ first replacement line" in lines
    assert lines[-1] == "api │ " + "x" * 5000


def test_follow_keeps_services_separate_and_closes_files_between_polls(
    dev_cli, tmp_path, monkeypatch
):
    api_log = tmp_path / "api.log"
    ui_log = tmp_path / "ui.log"
    api_log.write_text("api started\n")
    ui_log.write_text("ui started\n")
    lines = []
    handles = []
    monkeypatch.setattr(dev_cli, "say", lines.append)
    original_open = Path.open

    def open_log(path, *args, **kwargs):
        handle = original_open(path, *args, **kwargs)
        handles.append(handle)
        return handle

    monkeypatch.setattr(Path, "open", open_log)
    polls = iter([True])

    def poll(_delay):
        assert all(handle.closed for handle in handles)
        if not next(polls, False):
            raise KeyboardInterrupt
        with api_log.open("a") as writer:
            writer.write("api stopped\n")
        api_log.rename(tmp_path / "api.log.1")
        api_log.write_text("api restarted\n")
        with ui_log.open("a") as writer:
            writer.write("ui still running\n")

    monkeypatch.setattr(dev_cli.time, "sleep", poll)
    assert dev_cli.cmd_logs(SimpleNamespace(name=None, run=None, follow=True)) == 0
    assert lines == [
        "api │ api started",
        "ui │ ui started",
        "api │ api stopped",
        "api │ api restarted",
        "ui │ ui still running",
    ]
    assert all(handle.closed for handle in handles)
