import importlib.util
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

# What every connection prints once the postgres image moves to a newer glibc
# than the one the databases were created with.
WARNING = (
    'WARNING:  database "dograh_dev_registry" has a collation version mismatch\n'
    "DETAIL:  The database was created using collation version 2.36, "
    "but the operating system provides version 2.41.\n"
)


@pytest.fixture
def dev_cli(monkeypatch):
    script = Path(__file__).resolve().parents[2] / "scripts/dev.py"
    spec = importlib.util.spec_from_file_location("dev_cli", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(
        module, "runtime", lambda: SimpleNamespace(cli="docker", container=str)
    )
    return module


def fake_registry(monkeypatch, dev_cli, rows: dict[int, str]) -> None:
    """Serve the Redis index registry from `rows`, warning on every call."""

    def run(cmd, **kwargs):
        sql, out = cmd[-1], ""
        if m := re.match(r"INSERT INTO redis_index VALUES \((\d+), '(.*)'\)", sql):
            if int(m[1]) not in rows:
                rows[int(m[1])] = m[2]
                out = f"{m[1]}\nINSERT 0 1\n"
        elif m := re.match(
            r"DELETE FROM redis_index WHERE root = '(.*)' AND idx <> (\d+)", sql
        ):
            for i in [i for i, r in rows.items() if r == m[1] and i != int(m[2])]:
                del rows[i]
        elif sql.startswith("SELECT idx || '|' || root"):
            out = "".join(f"{i}|{r}\n" for i, r in rows.items())
        elif sql.startswith("SELECT 1 FROM pg_database"):
            out = "1\n"
        if kwargs.get("stderr") == subprocess.STDOUT:
            return subprocess.CompletedProcess(cmd, 0, WARNING + out, None)
        return subprocess.CompletedProcess(cmd, 0, out, WARNING)

    monkeypatch.setattr(dev_cli.subprocess, "run", run)


def test_reserve_redis_claims_one_index_when_postgres_warns(dev_cli, monkeypatch):
    rows: dict[int, str] = {}
    fake_registry(monkeypatch, dev_cli, rows)

    assert dev_cli.reserve_redis(None, main=False, limit=8, exclude=set()) == 1
    assert rows == {1: str(dev_cli.ROOT)}


def test_registry_and_worktree_databases_use_template0(dev_cli, monkeypatch):
    created = []

    def psql(sql, db="postgres"):
        if sql.startswith("CREATE DATABASE"):
            created.append(sql)
        return ""

    monkeypatch.setattr(dev_cli, "psql", psql)
    dev_cli._ensure_registry()
    assert dev_cli._claim("dograh_worktree", adopt=False) == "created"
    assert created == [
        f'CREATE DATABASE "{dev_cli.REGISTRY_DB}" TEMPLATE template0',
        'CREATE DATABASE "dograh_worktree" TEMPLATE template0',
    ]


def test_psql_failure_reports_stderr(dev_cli, monkeypatch):
    def run(cmd, **kwargs):
        return subprocess.CompletedProcess(
            cmd, 1, "", 'FATAL:  database "x" does not exist\n'
        )

    monkeypatch.setattr(dev_cli.subprocess, "run", run)
    with pytest.raises(dev_cli.DevError, match='database "x" does not exist'):
        dev_cli.psql("SELECT 1", db="x")


def test_psql_without_postgres_container_reports_it(dev_cli, monkeypatch):
    monkeypatch.setattr(
        dev_cli,
        "runtime",
        lambda: SimpleNamespace(cli="docker", container=lambda _: None),
    )
    with pytest.raises(dev_cli.DevError, match="no postgres container"):
        dev_cli.psql("SELECT 1")
