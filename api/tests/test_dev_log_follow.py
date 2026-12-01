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

    polls = iter(range(2 if change == "rename gap" else 1))

    def poll(_delay):
        step = next(polls, None)
        if step is None:
            raise KeyboardInterrupt
        if step == 0 and change != "truncate":
            log.rename(tmp_path / "api.log.1")
        if change != "rename gap" or step == 1:
            log.write_text("restarted\n")

    monkeypatch.setattr(dev_cli.time, "sleep", poll)
    assert dev_cli.cmd_logs(SimpleNamespace(name="api", run=None, follow=True)) == 0
    assert lines == ["api │ starting the original API process", "api │ restarted"]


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
