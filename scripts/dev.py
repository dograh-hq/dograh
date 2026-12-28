#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = []
# ///
"""Dograh dev environment: one command to set up, one to run.

    uv run scripts/dev.py setup     # idempotent, never prompts
    uv run scripts/dev.py up        # infra + migrations + every process, logs here
    uv run scripts/dev.py up -d     # same, detached; returns once healthy
    uv run scripts/dev.py up --tunnel   # also public HTTPS/WSS URLs (telephony, remote browser)
    uv run scripts/dev.py status [--json] | logs [name] [-f] [--run ID] | down [--infra] | doctor | gc

Works the same in the main checkout and in any git worktree (VS Code, T3 Code,
Conductor, Codex, Claude Code ...). All worktrees share one infra stack
(Postgres, Redis, MinIO); each worktree gets its own database, Redis index,
bucket and ports, written into its gitignored env files.

Standard library only, so `uv run` needs nothing but a Python it can fetch.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import http.server
import json
import os
import platform
import re
import secrets
import shlex
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
IS_WIN = os.name == "nt"
VENV = ROOT / "venv"
VENV_BIN = VENV / ("Scripts" if IS_WIN else "bin")
VENV_PY = VENV_BIN / ("python.exe" if IS_WIN else "python")
STATE_DIR = ROOT / "run" / "dev"
STATE_FILE = STATE_DIR / "state.json"
LOG_DIR = ROOT / "logs" / "dev"
API_ENV = ROOT / "api" / ".env"
API_ENV_TEST = ROOT / "api" / ".env.test"
UI_ENV = ROOT / "ui" / ".env"
COMPOSE_FILE = ROOT / "docker-compose-local.yaml"
CACHE_DIR = (
    Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache")) / "dograh"
)

# One infra stack per machine, shared by every checkout and worktree. "dograh"
# matches the compose project an existing `docker compose -f
# docker-compose-local.yaml up` from a checkout named dograh/ already created,
# so existing data is reused.
# Override with DOGRAH_INFRA_PROJECT (remembered in api/.env).
INFRA_PROJECT = "dograh"

# service -> (container port, env var the compose file reads, preferred host port)
INFRA_PORTS = {
    "postgres": (5432, "DOGRAH_PG_PORT", 5432),
    "redis": (6379, "DOGRAH_REDIS_PORT", 6379),
    "minio": (9000, "DOGRAH_MINIO_PORT", 9000),
    "minio-console": (9001, "DOGRAH_MINIO_CONSOLE_PORT", 9001),
}
PG_USER = PG_PASSWORD = "postgres"
REDIS_PASSWORD = "redissecret"
REDIS_DATABASES = 64  # must match --databases in docker-compose-local.yaml

API_BASE_PORT = 8000
UI_BASE_PORT = 3000

# Keep in sync with scripts/setup_requirements.sh until that script is retired.
PIPECAT_EXTRAS = (
    "cartesia,deepgram,openai,elevenlabs,groq,google,azure,sarvam,soundfile,"
    "silero,webrtc,speechmatics,openrouter,camb,mcp,inworld,smallest,aws-nova-sonic"
)

DEV_EMAIL = "dev@example.com"
FFMPEG_HINT = (
    "agents that play recorded audio or background sound need it: "
    "`brew install ffmpeg`, `sudo apt install ffmpeg` or `winget install ffmpeg`"
)

# ---------------------------------------------------------------------------
# output
# ---------------------------------------------------------------------------

_TTY = sys.stdout.isatty() and not os.environ.get("NO_COLOR")


def _c(code: str, s: str) -> str:
    return f"\033[{code}m{s}\033[0m" if _TTY else s


def say(msg: str = "") -> None:
    print(msg, flush=True)


def step(msg: str) -> None:
    say(_c("1;34", "==> ") + msg)


def ok(msg: str) -> None:
    say(_c("32", "  ✓ ") + msg)


def warn(msg: str) -> None:
    say(_c("33", "  ! ") + msg)


class DevError(Exception):
    pass


def die(msg: str, hint: str | None = None) -> None:
    raise DevError(msg + (f"\n    → {hint}" if hint else ""))


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------


class _CheckoutLock:
    """One setup or `up` at a time per checkout. An editor's setup-on-open hook
    can race a manual `up`, and both write env files, create databases and
    migrate. Re-entrant within this process, since `up` runs setup inside it.
    The OS drops the lock if the process dies."""

    def __init__(self) -> None:
        self.depth = 0
        self.fh = None

    def _try(self) -> bool:
        try:
            if IS_WIN:
                import msvcrt

                self.fh.seek(0)
                msvcrt.locking(self.fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False

    def __enter__(self) -> _CheckoutLock:
        if self.depth == 0:
            STATE_DIR.mkdir(parents=True, exist_ok=True)
            self.fh = open(STATE_DIR / "lock", "a+")
            if not self._try():
                say("waiting for another setup or up in this checkout to finish…")
                while not self._try():
                    time.sleep(0.5)
        self.depth += 1
        return self

    def __exit__(self, *exc) -> None:
        self.depth -= 1
        if self.depth == 0:
            if IS_WIN:
                import msvcrt

                self.fh.seek(0)
                msvcrt.locking(self.fh.fileno(), msvcrt.LK_UNLCK, 1)
            self.fh.close()
            self.fh = None


CHECKOUT_LOCK = _CheckoutLock()


def run(cmd, *, cwd=ROOT, env=None, check=True, capture=False, quiet=False):
    """Run a command. Streams output unless capture/quiet."""
    kw = {"cwd": str(cwd), "env": env}
    if capture or quiet:
        kw.update(stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    p = subprocess.run([str(c) for c in cmd], **kw)
    if check and p.returncode != 0:
        tail = ""
        if capture or quiet:
            tail = "\n" + "\n".join((p.stdout or "").strip().splitlines()[-25:])
        die(f"command failed ({p.returncode}): {' '.join(map(str, cmd))}{tail}")
    return p


def out(cmd, *, cwd=ROOT) -> str:
    p = subprocess.run(
        [str(c) for c in cmd], cwd=str(cwd), capture_output=True, text=True
    )
    return p.stdout.strip() if p.returncode == 0 else ""


def sha(*parts: bytes | str) -> str:
    h = hashlib.sha256()
    for p in parts:
        h.update(p if isinstance(p, bytes) else p.encode())
    return h.hexdigest()[:16]


def file_hash(*paths: Path) -> str:
    return sha(*[(p.read_bytes() if p.exists() else b"") for p in paths])


def port_free(port: int) -> bool:
    try:
        socket.create_connection(("127.0.0.1", port), timeout=0.3).close()
        return False
    except OSError:
        pass
    for host in ("0.0.0.0", "127.0.0.1"):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if not IS_WIN:
            # Match what servers do, so connections lingering in TIME_WAIT
            # after a restart don't make our own port look taken.
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((host, port))
        except OSError:
            return False
        finally:
            s.close()
    return True


_TLS: ssl.SSLContext | None = None


def tls() -> ssl.SSLContext:
    """A verifying TLS context that works on a python.org Python for macOS,
    which has no CA certificates until its "Install Certificates" step runs:
    there, trust the system's root store instead."""
    global _TLS
    if _TLS is None:
        _TLS = ssl.create_default_context()
        if platform.system() == "Darwin" and not _TLS.cert_store_stats()["x509_ca"]:
            pem = out(
                [
                    "security",
                    "find-certificate",
                    "-a",
                    "-p",
                    "/System/Library/Keychains/SystemRootCertificates.keychain",
                ]
            )
            try:
                _TLS.load_verify_locations(cadata=pem)
            except (ssl.SSLError, ValueError):
                pass
    return _TLS


def http_ok(url: str, timeout: float = 2.0) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout, context=tls()) as r:
            return 200 <= r.status < 400
    except Exception:
        return False


def pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    if IS_WIN:
        return str(pid) in out(["tasklist", "/FI", f"PID eq {pid}", "/NH"])
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def is_remote_session() -> bool:
    return bool(
        os.environ.get("SSH_CONNECTION")
        or os.environ.get("CODESPACES")
        or os.environ.get("CLAUDE_CODE_REMOTE")
        or os.environ.get("GITPOD_WORKSPACE_ID")
    )


# ---------------------------------------------------------------------------
# env files (simple, bash-sourceable KEY=value)
# ---------------------------------------------------------------------------

_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")


def _unquote(v: str) -> str:
    v = v.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
        return v[1:-1]
    # strip trailing inline comment on unquoted values
    return re.split(r"\s+#", v, maxsplit=1)[0].strip()


def read_env(path: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    if not path.exists():
        return env
    for line in path.read_text().splitlines():
        m = _LINE.match(line)
        if m and not line.lstrip().startswith("#"):
            env[m.group(1)] = _unquote(m.group(2))
    return env


def _fmt(v: str) -> str:
    return (
        v
        if re.fullmatch(r"[A-Za-z0-9_./:@+,=-]*", v)
        else '"' + v.replace('"', '\\"') + '"'
    )


def write_env_keys(path: Path, updates: dict[str, str]) -> list[str]:
    """Set keys in place (last uncommented occurrence), append missing ones.
    Returns the keys whose value changed."""
    lines = path.read_text().splitlines() if path.exists() else []
    current = read_env(path)
    changed = []
    appended = False
    for key, val in updates.items():
        if current.get(key) == val:
            continue
        changed.append(key)
        idx = None
        for i, line in enumerate(lines):
            m = _LINE.match(line)
            if m and m.group(1) == key and not line.lstrip().startswith("#"):
                idx = i
        if idx is not None:
            lines[idx] = f"{key}={_fmt(val)}"
        else:
            if not appended:
                lines += [
                    "",
                    "# --- set by scripts/dev.py (per checkout; safe to edit other keys) ---",
                ]
                appended = True
            lines.append(f"{key}={_fmt(val)}")
    if changed:
        path.write_text("\n".join(lines) + "\n")
    return changed


def _is_local_url(v: str | None) -> bool:
    if not v:
        return True
    return bool(
        re.search(
            r"(localhost|127\.0\.0\.1|0\.0\.0\.0|@postgres[:/]|@redis[:/]|^minio:)", v
        )
    )


# ---------------------------------------------------------------------------
# container runtime
# ---------------------------------------------------------------------------


class Runtime:
    def __init__(self, cli: str, compose: list[str]):
        self.cli = cli
        self.compose = compose

    def __str__(self) -> str:
        return f"{self.cli} ({' '.join(self.compose)})"

    def compose_cmd(self, *args: str) -> list[str]:
        return [*self.compose, "-p", INFRA_PROJECT, "-f", str(COMPOSE_FILE), *args]

    def container(self, service: str) -> str | None:
        names = out(
            [
                self.cli,
                "ps",
                "-a",
                "--filter",
                f"label=com.docker.compose.project={INFRA_PROJECT}",
                "--filter",
                f"label=com.docker.compose.service={service}",
                "--format",
                "{{.Names}}",
            ]
        )
        return names.splitlines()[0] if names else None

    def running(self, name: str) -> bool:
        return out([self.cli, "inspect", "-f", "{{.State.Running}}", name]) == "true"

    def published(self, name: str, cport: int) -> int | None:
        txt = out([self.cli, "port", name, f"{cport}/tcp"])
        for line in txt.splitlines():
            m = re.search(r":(\d+)\s*$", line)
            if m:
                return int(m.group(1))
        return None


_RUNTIME: Runtime | None = None


def runtime() -> Runtime:
    global _RUNTIME
    if _RUNTIME:
        return _RUNTIME
    want = os.environ.get("DOGRAH_CONTAINER_CLI")
    problems = []
    for cli in [want] if want else ["docker", "podman"]:
        if not shutil.which(cli):
            continue
        info = subprocess.run([cli, "info"], capture_output=True, text=True)
        if info.returncode != 0:
            hint = (
                "start the Podman machine: `podman machine start`"
                if cli == "podman" and platform.system() != "Linux"
                else "start Docker Desktop (or the docker service)"
                if cli == "docker"
                else "check `podman info`"
            )
            problems.append(f"{cli} is installed but not reachable → {hint}")
            continue
        candidates = [[cli, "compose"]]
        if cli == "podman":
            candidates.append(["podman-compose"])
        if os.environ.get("DOGRAH_COMPOSE"):  # e.g. "podman-compose"
            candidates = [os.environ["DOGRAH_COMPOSE"].split()]
        for comp in candidates:
            if (
                shutil.which(comp[0])
                and subprocess.run([*comp, "version"], capture_output=True).returncode
                == 0
            ):
                _RUNTIME = Runtime(cli, comp)
                return _RUNTIME
        problems.append(f"{cli} works but no compose provider was found")
    die(
        "no usable container runtime (Docker or Podman with compose)",
        "; ".join(problems)
        or "install Docker Desktop, OrbStack, Rancher Desktop, or Podman + podman-compose",
    )
    raise AssertionError


# ---------------------------------------------------------------------------
# infra (shared per machine)
# ---------------------------------------------------------------------------


def infra_ports(rt: Runtime) -> dict[str, int] | None:
    """Published host ports of the running shared infra, or None if not up."""
    ports = {}
    for svc, (cport, _, _) in INFRA_PORTS.items():
        name = rt.container("minio" if svc == "minio-console" else svc)
        if not name or not rt.running(name):
            return None
        p = rt.published(name, cport)
        if p is None:
            return None
        ports[svc] = p
    return ports


def _wait_infra(rt: Runtime, ports: dict[str, int], timeout: int = 120) -> None:
    pg, rd = rt.container("postgres"), rt.container("redis")
    deadline = time.time() + timeout
    pending = {"postgres", "redis", "minio"}
    while pending and time.time() < deadline:
        if (
            "postgres" in pending
            and subprocess.run(
                [rt.cli, "exec", pg, "pg_isready", "-U", PG_USER], capture_output=True
            ).returncode
            == 0
        ):
            pending.discard("postgres")
        if "redis" in pending and "PONG" in out(
            [
                rt.cli,
                "exec",
                rd,
                "redis-cli",
                "-a",
                REDIS_PASSWORD,
                "--no-auth-warning",
                "ping",
            ]
        ):
            pending.discard("redis")
        if "minio" in pending and http_ok(
            f"http://127.0.0.1:{ports['minio']}/minio/health/live"
        ):
            pending.discard("minio")
        if pending:
            time.sleep(1)
    if pending:
        die(
            f"infra not healthy after {timeout}s: {', '.join(sorted(pending))}",
            f"inspect with `{' '.join(rt.compose_cmd('logs'))}`",
        )


def infra_up() -> dict[str, int]:
    rt = runtime()
    ports = infra_ports(rt)
    if ports:
        _wait_infra(rt, ports)
        return ports
    env = os.environ.copy()
    chosen = {}
    taken: set[int] = set()
    for svc, (cport, var, pref) in INFRA_PORTS.items():
        if os.environ.get(var):
            p = int(os.environ[var])
        else:
            name = rt.container("minio" if svc == "minio-console" else svc)
            p = (
                rt.published(name, cport) if name else None
            )  # stopped container keeps its config
            if not p:
                p = pref
                while p in taken or not port_free(p):
                    p = p + 10000 if p == pref else p + 1
        taken.add(p)
        env[var] = str(p)
        chosen[svc] = p
    moved = {s: p for s, p in chosen.items() if p != INFRA_PORTS[s][2]}
    if moved:
        warn(
            "default ports busy, using "
            + ", ".join(f"{s}:{p}" for s, p in moved.items())
        )
    step(f"Starting shared infra (project '{INFRA_PROJECT}', {rt})")
    p = run(rt.compose_cmd("up", "-d"), env=env, check=False, quiet=True)
    if p.returncode != 0:
        log = p.stdout or ""
        hint = None
        if "short-name" in log:
            hint = "Podman cannot resolve unqualified image names; use fully qualified images (docker.io/...)"
        elif "address already in use" in log or "port is already allocated" in log:
            hint = "a port is taken; set DOGRAH_PG_PORT / DOGRAH_REDIS_PORT / DOGRAH_MINIO_PORT"
        die(
            "infra failed to start:\n" + "\n".join(log.strip().splitlines()[-15:]), hint
        )
    ports = infra_ports(rt) or chosen
    _wait_infra(rt, ports)
    ok(
        "postgres :%d  redis :%d  minio :%d (console :%d)"
        % (ports["postgres"], ports["redis"], ports["minio"], ports["minio-console"])
    )
    return ports


def psql(sql: str, db: str = "postgres") -> str:
    """Run one statement and return its output rows.

    Only stdout is returned. The server can write a warning to stderr on every
    connection (a collation version mismatch once the postgres image moves to
    a newer glibc), and callers that parse rows would read it as one.
    """
    rt = runtime()
    pg = rt.container("postgres")
    if pg is None:
        die(
            f"no postgres container in the shared infra '{INFRA_PROJECT}'",
            "`uv run scripts/dev.py setup` creates it",
        )
    cmd = [rt.cli, "exec", pg, "psql", "-U", PG_USER, "-d", db, "-tAc", sql]
    p = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True)
    if p.returncode != 0:
        tail = "\n".join((p.stderr + p.stdout).strip().splitlines()[-25:])
        die(f"command failed ({p.returncode}): {' '.join(cmd)}\n{tail}")
    return p.stdout.strip()


def sql_str(s: str) -> str:
    """Quote s as an SQL string literal."""
    return "'" + s.replace("'", "''") + "'"


def redis_cli(*args: str) -> str:
    rt = runtime()
    return out(
        [
            rt.cli,
            "exec",
            rt.container("redis"),
            "redis-cli",
            "-a",
            REDIS_PASSWORD,
            "--no-auth-warning",
            *args,
        ]
    )


def redis_limit() -> int:
    """How many databases the running Redis has. A Redis started from an older
    docker-compose-local.yaml keeps its old limit (16) until it is recreated."""
    last = (redis_cli("CONFIG", "GET", "databases").splitlines() or [""])[-1]
    return int(last) if last.isdigit() else REDIS_DATABASES


# ---------------------------------------------------------------------------
# checkout identity + per-worktree allocation
# ---------------------------------------------------------------------------


def _slugify(s: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")
    return (s or "wt")[:40].strip("-")


def worktrees() -> list[Path]:
    paths = []
    for line in out(["git", "worktree", "list", "--porcelain"]).splitlines():
        if line.startswith("worktree "):
            paths.append(Path(line[9:]).resolve())
    return paths


def is_main_checkout() -> bool:
    gd = out(["git", "rev-parse", "--absolute-git-dir"])
    cd = out(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"])
    return not gd or Path(gd).resolve() == Path(cd).resolve()


def sibling_claims() -> dict[str, set]:
    claims: dict[str, set] = {"api": set(), "ui": set(), "redis": set(), "slug": set()}
    for wt in worktrees():
        if wt == ROOT.resolve():
            continue
        a, u = read_env(wt / "api" / ".env"), read_env(wt / "ui" / ".env")
        if a.get("DOGRAH_WORKTREE_ROOT") not in (None, str(wt)):
            continue  # copied file, not a real claim
        if a.get("UVICORN_PORT", "").isdigit():
            claims["api"].add(int(a["UVICORN_PORT"]))
        if u.get("UI_PORT", "").isdigit():
            claims["ui"].add(int(u["UI_PORT"]))
        m = re.search(r"/(\d+)$", a.get("REDIS_URL", ""))
        if m:
            claims["redis"].add(int(m.group(1)))
        if a.get("DOGRAH_WORKTREE_SLUG"):
            claims["slug"].add(a["DOGRAH_WORKTREE_SLUG"])
    return claims


def _pick_port(current: str | None, base: int, claimed: set, keep: bool) -> int:
    if current and current.isdigit():
        c = int(current)
        if c not in claimed and (keep or port_free(c)):
            return c
    p = base
    while p in claimed or not port_free(p):
        p += 1
    return p


def _current_db(api_env: dict[str, str]) -> str | None:
    m = re.search(r"/([A-Za-z0-9_]+)$", api_env.get("DATABASE_URL", ""))
    return m.group(1) if m and _is_local_url(api_env.get("DATABASE_URL")) else None


def identity(
    api_env: dict[str, str],
    test_env: dict[str, str],
    ui_env: dict[str, str],
    keep_ports: bool,
) -> dict:
    main = is_main_checkout()
    claims = sibling_claims()
    own = api_env.get("DOGRAH_WORKTREE_ROOT") == str(ROOT)
    slug = api_env.get("DOGRAH_WORKTREE_SLUG") if own else None
    if not slug:
        if main:
            slug = "main"
        else:
            branch = out(["git", "branch", "--show-current"])
            slug = _slugify(branch or ROOT.name)
            base, n = slug, 2
            while slug in claims["slug"] or slug == "main":
                slug, n = f"{base}-{n}", n + 1
    if os.environ.get("CONDUCTOR_PORT"):
        api_port, ui_port = (
            int(os.environ["CONDUCTOR_PORT"]),
            int(os.environ["CONDUCTOR_PORT"]) + 1,
        )
    else:
        api_port = _pick_port(
            api_env.get("UVICORN_PORT") if own else None,
            API_BASE_PORT if main else API_BASE_PORT + 1,
            claims["api"],
            keep_ports,
        )
        ui_port = _pick_port(
            ui_env.get("UI_PORT") if own else None,
            UI_BASE_PORT if main else UI_BASE_PORT + 1,
            claims["ui"] | {api_port},
            keep_ports,
        )
    limit = redis_limit()
    m = re.search(r"/(\d+)$", api_env.get("REDIS_URL", "")) if own else None
    redis_db = reserve_redis(
        int(m.group(1)) if m else None, main, limit, exclude=claims["redis"]
    )
    if redis_db is None:
        rt = runtime()
        die(
            f"no free Redis database in the shared Redis (it has {limit})",
            (
                "it was started before docker-compose-local.yaml raised --databases to "
                f"{REDIS_DATABASES}; recreate it (queued jobs are lost): "
                + " ".join(rt.compose_cmd("up", "-d", "--force-recreate", "redis"))
            )
            if limit < REDIS_DATABASES
            else "`uv run scripts/dev.py gc` frees the ones of deleted checkouts",
        )
    return {
        "main": main,
        "slug": slug,
        "db": _current_db(api_env)
        if own and _current_db(api_env)
        else ("postgres" if main else f"dograh_{slug.replace('-', '_')}"),
        "test_db": _current_db(test_env)
        if own and _current_db(test_env)
        else ("test_db" if main else f"test_db_{slug.replace('-', '_')}"),
        "redis_db": redis_db,
        "bucket": api_env.get("MINIO_BUCKET")
        if own and api_env.get("MINIO_BUCKET")
        else ("voice-audio" if main else f"voice-audio-{slug}"[:63]),
        "api_port": api_port,
        "ui_port": ui_port,
    }


# ---------------------------------------------------------------------------
# env file sync
# ---------------------------------------------------------------------------


def sync_env(
    infra: dict[str, int], keep_ports: bool = False, adopt: bool = False
) -> dict:
    created = []
    for dst, src in (
        (API_ENV, ROOT / "api/.env.example"),
        (API_ENV_TEST, ROOT / "api/.env.test.example"),
        (UI_ENV, ROOT / "ui/.env.example"),
    ):
        if not dst.exists():
            shutil.copyfile(src, dst)
            created.append(str(dst.relative_to(ROOT)))
    if created:
        ok("created " + ", ".join(created) + " from the examples")

    a, t, u = read_env(API_ENV), read_env(API_ENV_TEST), read_env(UI_ENV)
    ident = identity(a, t, u, keep_ports)
    # A DATABASE_URL pointing elsewhere (a remote or shared database) is the
    # user's: no local database is claimed for it, and cmd_setup migrates it
    # only with --adopt.
    ident["db_local"] = _is_local_url(a.get("DATABASE_URL"))
    claim_databases(
        ident,
        adopt,
        app_db=ident["db_local"],
        test_db=_is_local_url(t.get("DATABASE_URL")),
    )
    pg, rd, mn = infra["postgres"], infra["redis"], infra["minio"]
    api_url = f"http://localhost:{ident['api_port']}"
    ui_url = f"http://localhost:{ident['ui_port']}"

    upd: dict[str, str] = {
        "CLOUDFLARED_METRICS_URL": "",  # no compose cloudflared on the host; `up --tunnel` sets it
        "DOGRAH_WORKTREE_SLUG": ident["slug"],
        "DOGRAH_WORKTREE_ROOT": str(ROOT),
        "UVICORN_PORT": str(ident["api_port"]),
    }
    skipped = []

    def managed(key: str, val: str) -> None:
        if _is_local_url(a.get(key)):
            upd[key] = val
        else:
            skipped.append(key)

    managed(
        "DATABASE_URL",
        f"postgresql+asyncpg://{PG_USER}:{PG_PASSWORD}@localhost:{pg}/{ident['db']}",
    )
    managed(
        "REDIS_URL", f"redis://:{REDIS_PASSWORD}@localhost:{rd}/{ident['redis_db']}"
    )
    managed("MINIO_ENDPOINT", f"localhost:{mn}")
    managed("MINIO_PUBLIC_ENDPOINT", f"http://localhost:{mn}")
    managed("BACKEND_API_ENDPOINT", api_url)
    managed("UI_APP_URL", ui_url)
    if _is_local_url(a.get("MINIO_ENDPOINT")):
        upd["MINIO_BUCKET"] = ident["bucket"]
    cors = [
        o
        for o in a.get("CORS_ALLOWED_ORIGINS", "").split(",")
        if o and not _is_local_url(o)
    ]
    upd["CORS_ALLOWED_ORIGINS"] = ",".join(
        [ui_url, f"http://127.0.0.1:{ident['ui_port']}", *cors]
    )
    if INFRA_PROJECT != "dograh" or a.get("DOGRAH_INFRA_PROJECT"):
        upd["DOGRAH_INFRA_PROJECT"] = INFRA_PROJECT
    if not a.get("DOGRAH_DEV_PASSWORD"):
        upd["DOGRAH_DEV_PASSWORD"] = secrets.token_urlsafe(12)
    if a.get("DOGRAH_DEVOPS_SECRET", "").startswith("change-me"):
        upd["DOGRAH_DEVOPS_SECRET"] = secrets.token_urlsafe(24)
    # Unset, the API signs logins with a public default; anyone who can reach a
    # tunnel could then forge a token. Signs everyone out once.
    if (a.get("OSS_JWT_SECRET") or "change-me").startswith("change-me"):
        upd["OSS_JWT_SECRET"] = secrets.token_urlsafe(32)
    changed = write_env_keys(API_ENV, upd)

    tupd = {"UI_APP_URL": ui_url, "MINIO_PUBLIC_ENDPOINT": f"http://localhost:{mn}"}
    if _is_local_url(t.get("DATABASE_URL")):
        tupd["DATABASE_URL"] = (
            f"postgresql+asyncpg://{PG_USER}:{PG_PASSWORD}@localhost:{pg}/{ident['test_db']}"
        )
    if _is_local_url(t.get("REDIS_URL")):
        tupd["REDIS_URL"] = (
            f"redis://:{REDIS_PASSWORD}@localhost:{rd}/{ident['redis_db']}"
        )
    changed += write_env_keys(API_ENV_TEST, tupd)

    uupd = {"UI_PORT": str(ident["ui_port"])}
    if _is_local_url(u.get("BACKEND_URL")):
        uupd["BACKEND_URL"] = f"http://127.0.0.1:{ident['api_port']}"
    if _is_local_url(u.get("NEXT_PUBLIC_BACKEND_URL")) or "trycloudflare.com" in u.get(
        "NEXT_PUBLIC_BACKEND_URL", ""
    ):
        uupd["NEXT_PUBLIC_BACKEND_URL"] = api_url
    changed += write_env_keys(UI_ENV, uupd)

    if skipped:
        warn("left non-local values alone in api/.env: " + ", ".join(skipped))
    ident["changed"] = changed
    return ident


def load_api_env() -> dict[str, str]:
    env = os.environ.copy()
    env.update(read_env(API_ENV))
    env["PYTHONPATH"] = str(ROOT)  # never import another checkout's api/
    env["PYTHONUNBUFFERED"] = "1"
    env.pop("LOG_FILE_PATH", None)  # we capture stdout ourselves
    env["PATH"] = str(VENV_BIN) + os.pathsep + env.get("PATH", "")
    env["VIRTUAL_ENV"] = str(VENV)
    return env


# ---------------------------------------------------------------------------
# setup
# ---------------------------------------------------------------------------


def check_prereqs() -> None:
    missing = [t for t in ("git", "uv", "node", "npm") if not shutil.which(t)]
    if missing:
        hints = {
            "uv": "https://docs.astral.sh/uv/getting-started/installation/",
            "node": "Node 24 (see .nvmrc): https://nodejs.org or `nvm install`",
            "npm": "comes with Node",
            "git": "https://git-scm.com",
        }
        die(
            "missing tools: " + ", ".join(missing),
            "; ".join(f"{t}: {hints[t]}" for t in missing),
        )
    if not shutil.which("ffmpeg"):
        warn(f"ffmpeg not found; {FFMPEG_HINT}")
    want = (ROOT / ".nvmrc").read_text().strip().lstrip("v").split(".")[0]
    have = out(["node", "--version"]).lstrip("v").split(".")[0]
    if have != want:
        warn(f"Node {have} found, repo expects {want} (.nvmrc); continuing")


def local_pipecat() -> str:
    """Git directory of the original clone's pipecat, when this is a linked
    worktree and that clone has the full history to copy. Otherwise ""."""
    main = out(["git", "worktree", "list", "--porcelain"]).split("\n", 1)[0]
    src = Path(main.removeprefix("worktree ")) / "pipecat"
    # Without its own .git, git would answer for the enclosing dograh repo.
    if src == ROOT / "pipecat" or not (src / ".git").exists():
        return ""
    # Ask git: it may be a plain clone rather than live under .git/modules.
    gitdir = out(
        ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=src
    )
    shallow = out(["git", "rev-parse", "--is-shallow-repository"], cwd=src)
    partial = out(["git", "config", "--get-regexp", r"^remote\..*\.promisor$"], cwd=src)
    return gitdir if shallow == "false" and not partial else ""


def ensure_submodule() -> None:
    status = out(["git", "submodule", "status", "pipecat"])
    if status.startswith("-") or not (ROOT / "pipecat" / "pyproject.toml").exists():
        update = ["git", "submodule", "update", "--init", "--recursive"]
        source = local_pipecat()
        if source:
            step(
                "Copying the pipecat submodule from the clone this worktree belongs to"
            )
            # --dissociate: the copy must survive changes to the original clone.
            fast = ["--reference", source, "--dissociate"]
        else:
            step("Fetching the pipecat submodule")
            # All commits and tags; old file contents download when needed.
            fast = ["--filter=blob:none"]
        if run([*update, *fast, "--", "pipecat"], check=False).returncode != 0:
            # e.g. git older than 2.36 has no --filter here.
            warn("that did not work; fetching pipecat in full")
            run([*update, "--", "pipecat"])
    elif status.startswith("+"):
        warn(
            "pipecat is checked out at a different commit than this branch records (left as is)"
        )


def fetch_private_submodule(name: str) -> bool:
    """Check out a private submodule at its pin. False when the developer's git
    credentials cannot read it."""
    url = out(["git", "config", "-f", ".gitmodules", f"submodule.{name}.url"])
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    try:
        reachable = (
            bool(url)
            and subprocess.run(
                ["git", "ls-remote", "--exit-code", url, "HEAD"],
                cwd=str(ROOT),
                env=env,
                capture_output=True,
                timeout=20,
            ).returncode
            == 0
        )
    except subprocess.TimeoutExpired:
        reachable = False
    if not reachable:
        return False
    step(f"Fetching the private {name} submodule")
    # .gitmodules marks it `update = none` so public clones skip it;
    # --checkout is how to ask for it by name.
    run(["git", "submodule", "update", "--init", "--checkout", "--", name])
    return True


def stage_cloud_ui(enabled: bool) -> None:
    """Keep partial copies outside Next.js and preserve the last complete copy."""
    staged = ROOT / "ui" / "src" / "app" / "(cloud)"
    stub = ROOT / "ui" / "src" / "hosted.ts"
    if staged.exists() and not (staged / ".staged-by-dev").is_file():
        die(f"Refusing to overwrite {staged}. Keep Cloud UI sources in cloud/ui.")
    if not enabled and not staged.exists():
        stub.unlink(missing_ok=True)
        return

    scratch = ROOT / "run"
    scratch.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=scratch, prefix="cloud-ui-") as tmp:
        incoming = Path(tmp) / "incoming"
        landing = Path(tmp) / "hosted.ts"
        if enabled:
            shutil.copytree(ROOT / "cloud" / "ui", incoming)
            if (incoming / "_lib/landing.ts").is_file():
                landing.write_text(
                    'export { hostedLandingPage } from "./app/(cloud)/_lib/landing";\n'
                )
            (incoming / ".staged-by-dev").touch()
            staged.parent.mkdir(parents=True, exist_ok=True)
        # Move the old tree out intact so even interrupted cleanup is retryable.
        previous = Path(tmp) / "previous"
        try:
            if staged.exists():
                staged.rename(previous)
            if enabled:
                incoming.rename(staged)
            if landing.exists():
                landing.replace(stub)
            else:
                stub.unlink(missing_ok=True)
        except BaseException:
            if enabled and staged.exists() and not incoming.exists():
                staged.rename(incoming)
            if previous.exists():
                previous.rename(staged)
            raise


def ensure_cloud(edition: str) -> None:
    """Link the hosted Python package and stage private routes for SaaS only."""
    link = ROOT / "dograh_cloud"
    package = ROOT / "cloud" / "dograh_cloud"
    if edition == "community" or not (
        package.exists() or fetch_private_submodule("cloud")
    ):
        stage_cloud_ui(False)
        if link.is_symlink():
            link.unlink()
        return
    if out(["git", "submodule", "status", "--", "cloud"]).startswith("+"):
        warn(
            "cloud/ is not at the commit this checkout pins (left as is). "
            "`git submodule update --checkout -- cloud` moves it to the pin."
        )
    if link.is_symlink():
        link.unlink()
    link.symlink_to(Path("cloud") / "dograh_cloud", target_is_directory=True)
    stage_cloud_ui(
        (ROOT / "api" / "ee").is_symlink()
        and load_api_env().get("DEPLOYMENT_MODE") == "saas"
    )


def ensure_enterprise(edition: str) -> None:
    """Stage the private `ee/` submodule into the ignored paths core expects.

    "auto" uses Enterprise when the dograh-ee repo is readable with the
    developer's git credentials and otherwise does nothing (Community).
    Enterprise adds no dependencies of its own: it uses the API venv and ui/
    node_modules that setup installs.
    """
    api_link = ROOT / "api" / "ee"
    ui_stub = ROOT / "ui" / "src" / "ee.ts"
    staged = [
        (ROOT / "ee" / "ui" / "ee", ROOT / "ui" / "src" / "enterprise"),
        (ROOT / "ee" / "tests", ROOT / "api" / "tests" / "_enterprise"),
    ]
    if edition == "community":
        stage_cloud_ui(False)
        for p in (api_link, ui_stub):
            if p.is_symlink() or p.exists():
                p.unlink()
        for _, dst in staged:
            shutil.rmtree(dst, ignore_errors=True)
        return
    marker = ROOT / "ee" / "api" / "ee" / "__init__.py"
    if not marker.exists():
        if not fetch_private_submodule("ee"):
            if edition == "enterprise":
                die(
                    "the private ee/ repository is not readable with your git credentials"
                )
            # Community. An earlier Enterprise setup must not keep running
            # from what it staged.
            ensure_enterprise("community")
            return
    if out(["git", "submodule", "status", "--", "ee"]).startswith("+"):
        warn(
            "ee/ is not at the commit this checkout pins; staging what is checked out. "
            "`git submodule update --checkout -- ee` moves it to the pin."
        )
    step("Staging the Enterprise edition (--edition community to skip)")
    if api_link.is_symlink() or api_link.exists():
        api_link.unlink()
    api_link.symlink_to(Path("..") / "ee" / "api" / "ee")
    for src, dst in staged:
        shutil.rmtree(dst, ignore_errors=True)
        shutil.copytree(src, dst, ignore=shutil.ignore_patterns("__pycache__"))
    ui_stub.write_text('export * from "./enterprise/index";\n')


_VENV_PROBE = (
    "import platform, ssl, sys;"
    "print(platform.python_version(),"
    " ssl.create_default_context().cert_store_stats()['x509_ca'],"
    " sys.base_prefix)"
)


def venv_python() -> tuple[str, int, str]:
    """The venv's Python version, how many CA certificates its default TLS
    context trusts, and its base interpreter's prefix ("", 0, "" when there is
    no usable venv)."""
    if not VENV_PY.exists():
        return "", 0, ""
    parts = out([VENV_PY, "-c", _VENV_PROBE]).split(maxsplit=2)
    if len(parts) != 3 or not parts[1].isdigit():
        return "", 0, ""
    return parts[0], int(parts[1]), parts[2]


def ensure_python() -> None:
    want = (ROOT / ".python-version").read_text().strip()
    have, cas, base = venv_python()
    uv_pythons = out(["uv", "python", "dir"])
    managed = bool(uv_pythons) and Path(base).is_relative_to(uv_pythons)
    rebuild = ""
    if have.rsplit(".", 1)[0] != want.rsplit(".", 1)[0]:
        rebuild = f"Creating venv/ with Python {want} (uv downloads it if needed)"
    elif cas == 0 and not managed:
        # e.g. the python.org macOS installer's build before its "Install
        # Certificates" step: every outbound HTTPS call from the API fails.
        rebuild = "Rebuilding venv/ on uv's Python: it trusts no CA certificates"
    if rebuild:
        step(rebuild)
        # Start clean: packages built for another interpreter are not reused.
        shutil.rmtree(VENV, ignore_errors=True)
        # uv's own builds use the OS certificate store; a system interpreter
        # matching .python-version exactly may not.
        run(
            [
                *("uv", "venv", "--python-preference", "only-managed"),
                *("--python", want, VENV),
            ],
            quiet=True,
        )
        if venv_python()[1] == 0:
            warn(
                "venv/ Python still finds no CA certificates; outbound HTTPS from "
                "the API will fail until the OS CA bundle is installed"
            )
    stamp = VENV / ".dograh-deps"
    h = file_hash(
        ROOT / "api/requirements.txt",
        ROOT / "api/requirements.dev.txt",
        ROOT / "pipecat/pyproject.toml",
    ) + sha(PIPECAT_EXTRAS)
    if stamp.exists() and stamp.read_text() == h:
        ok("Python deps up to date")
        return
    step("Installing Python deps (uv; first run takes a few minutes)")
    t0 = time.time()
    uvp = ["uv", "pip", "install", "--python", VENV_PY]
    run(
        [*uvp, "-r", "api/requirements.txt", "-r", "api/requirements.dev.txt"],
        quiet=True,
    )
    run(
        [
            *uvp,
            "-e",
            f"./pipecat[{PIPECAT_EXTRAS}]",
            "--group",
            "pipecat/pyproject.toml:dev",
        ],
        quiet=True,
    )
    stamp.write_text(h)
    ok(f"Python deps installed in {time.time() - t0:.0f}s")


def ensure_node() -> None:
    npm = shutil.which("npm") or "npm"
    for d in (ROOT / "ui", ROOT / "api/mcp_server/ts_validator"):
        stamp = d / "node_modules" / ".dograh-lock"
        h = file_hash(d / "package-lock.json")
        if stamp.exists() and stamp.read_text() == h:
            continue
        step(f"npm ci in {d.relative_to(ROOT)}")
        t0 = time.time()
        run(
            [npm, "ci", "--no-audit", "--no-fund", "--loglevel=error"],
            cwd=d,
            quiet=True,
        )
        stamp.write_text(h)
        ok(f"done in {time.time() - t0:.0f}s")
    ok("node_modules up to date")


# Each app and test database dev.py creates carries its owning checkout as a
# COMMENT, so ownership lives with the data.
_OWNER = re.compile(r"^dograh-dev root=(.*)$", re.S)


def _owner(comment: str) -> str | None:
    """The checkout path in a dev.py ownership tag, else None."""
    m = _OWNER.match(comment or "")
    return m.group(1) if m else None


def _tag(db: str) -> None:
    psql(f'COMMENT ON DATABASE "{db}" IS {sql_str("dograh-dev root=" + str(ROOT))}')


def _create_database(db: str) -> None:
    # Postgres refuses to clone template1 after a glibc change on a retained
    # volume. The pristine template0 has no collation-dependent user objects.
    psql(f'CREATE DATABASE "{db}" TEMPLATE template0')


def _db_comments() -> dict[str, str]:
    rows = psql(
        "SELECT datname || '|' || coalesce(shobj_description(oid, 'pg_database'), '') "
        "FROM pg_database"
    ).splitlines()
    return dict(r.partition("|")[::2] for r in rows)


# Which checkout holds which Redis index, in a small database of the shared
# Postgres. A second clone is not a git worktree, so env files can't tell us;
# and the primary key makes a reservation atomic, so worktrees that run setup
# at the same moment can't pick the same index. Works whatever DATABASE_URL is.
REGISTRY_DB = "dograh_dev_registry"


def _registry(sql: str) -> str:
    return psql(sql, db=REGISTRY_DB)


def _ensure_registry() -> None:
    if not psql(f"SELECT 1 FROM pg_database WHERE datname='{REGISTRY_DB}'"):
        try:
            _create_database(REGISTRY_DB)
        except DevError:  # another checkout created it at the same moment
            if not psql(f"SELECT 1 FROM pg_database WHERE datname='{REGISTRY_DB}'"):
                raise
    _registry(
        "CREATE TABLE IF NOT EXISTS redis_index (idx int PRIMARY KEY, root text NOT NULL)"
    )


def _registry_rows() -> dict[int, str]:
    rows = _registry("SELECT idx || '|' || root FROM redis_index").splitlines()
    return {int(i): r for i, _, r in (x.partition("|") for x in rows) if i.isdigit()}


def reserve_redis(
    want: int | None, main: bool, limit: int, exclude: set[int]
) -> int | None:
    """Reserve a Redis index for this checkout: the one it has, else 0 for a
    main checkout, else the lowest free one. Indexes held by checkouts that no
    longer exist are taken over."""
    _ensure_registry()
    owners = _registry_rows()
    me = sql_str(str(ROOT))
    order = ([want] if want is not None else []) + ([0] if main else [])
    chosen = None
    for i in dict.fromkeys([*order, *range(1, limit)]):
        if i >= limit or i in exclude or (i == 0 and not main):
            continue
        owner = owners.get(i)
        if owner == str(ROOT):
            chosen = i
            break
        if owner is None:
            sql = f"INSERT INTO redis_index VALUES ({i}, {me}) ON CONFLICT DO NOTHING RETURNING idx"
        elif not Path(owner).exists():
            sql = (
                f"UPDATE redis_index SET root = {me} "
                f"WHERE idx = {i} AND root = {sql_str(owner)} RETURNING idx"
            )
        else:
            continue
        if (_registry(sql).splitlines() or [""])[0].strip() == str(i):
            chosen = i
            break
    if chosen is not None:
        _registry(f"DELETE FROM redis_index WHERE root = {me} AND idx <> {chosen}")
    return chosen


def _claim(db: str, adopt: bool) -> str:
    """Make `db` this checkout's.
    Returns created | owned | adopted | foreign | untagged-data."""
    row = psql(
        f"SELECT 'x' || coalesce(shobj_description(oid, 'pg_database'), '') "
        f"FROM pg_database WHERE datname='{db}'"
    )
    if not row:
        _create_database(db)
        _tag(db)
        return "created"
    owner = _owner(row[1:])
    if owner:
        if owner == str(ROOT):
            return "owned"
        if Path(owner).exists():
            return "foreign"
        _tag(db)  # its checkout was deleted
        return "adopted"
    tables = psql(
        "SELECT count(*) FROM information_schema.tables WHERE table_schema='public'",
        db=db,
    )
    if adopt or int(tables or 0) == 0:
        _tag(db)
        return "adopted"
    return "untagged-data"


def _own_name(name: str) -> str:
    """This checkout's variant of a name another checkout already uses."""
    return f"{name}_{sha(str(ROOT))[:6]}"


def claim_databases(ident: dict, adopt: bool, app_db: bool, test_db: bool) -> None:
    if app_db:
        db = ident["db"]
        res = _claim(db, adopt)
        if res == "foreign":
            # Another checkout (a second clone, say) owns it: never share data
            # between two working copies. Take a database and bucket of our own.
            db = _own_name(db if db != "postgres" else "dograh_main")
            warn(f"database {ident['db']} belongs to another checkout; using {db}")
            ident["db"] = db
            ident["bucket"] = f"{ident['bucket'][:56]}-{sha(str(ROOT))[:6]}"
            res = _claim(db, adopt)
        if res in ("untagged-data", "foreign"):
            die(
                f"database '{db}' in the shared infra '{INFRA_PROJECT}' already holds data that "
                "scripts/dev.py did not create (probably your existing dev setup)",
                "keep using it from this checkout: add --adopt (migrations then run on it). "
                "Or leave it alone: DOGRAH_INFRA_PROJECT=<name> gives this checkout separate infra",
            )
        if res in ("created", "adopted"):
            ok(f"database {db} {res} for this checkout")
    if test_db:
        tdb = ident["test_db"]
        res = _claim(tdb, adopt)
        if res in ("foreign", "untagged-data"):
            # Tests migrate and wipe their database: never point them at data
            # that belongs to another checkout or predates dev.py.
            tdb = _own_name(tdb)
            res = _claim(tdb, adopt)
            if res in ("foreign", "untagged-data"):
                die(f"test database '{tdb}' belongs to someone else")
            ident["test_db"] = tdb
        if res == "created":
            ok(f"test database {tdb} created")


def migrate(env: dict) -> None:
    p = run(
        [VENV_PY, "-m", "alembic", "-c", "api/alembic.ini", "upgrade", "head"],
        env=env,
        check=False,
        capture=True,
    )
    if p.returncode != 0:
        txt = p.stdout or ""
        hint = None
        if "Can't locate revision" in txt or "Multiple head" in txt:
            hint = (
                "this database was migrated by another branch; a worktree gets its own DB, "
                "so this usually means the main checkout's DB was migrated from a feature branch"
            )
        die("migrations failed:\n" + "\n".join(txt.strip().splitlines()[-12:]), hint)
    ok("database migrated to head")


SEED = r"""
import asyncio, sys
from fastapi import HTTPException
from api.db import db_client
from api.routes.auth import signup
from api.schemas.auth import SignupRequest
from api.utils.auth import verify_password
async def main():
    email, password = sys.argv[1], sys.argv[2]
    try:
        await signup(SignupRequest(email=email, password=password, name="Dev"))
        print("created")
    except HTTPException as e:
        if e.status_code != 409:
            print(f"error {e.status_code} {e.detail}")
            return
        user = await db_client.get_user_by_email(email)
        good = user and user.password_hash and verify_password(password, user.password_hash)
        print("exists" if good else "exists-other-password")
asyncio.run(main())
"""


def seed_login(env: dict) -> None:
    """Create the dev login. If the database already has one with another
    password (adopted or copied data), stop advertising ours."""
    env = dict(env, ENABLE_SIGNUP="true", POSTHOG_API_KEY="", LOG_LEVEL="WARNING")
    p = run(
        [VENV_PY, "-c", SEED, DEV_EMAIL, env["DOGRAH_DEV_PASSWORD"]],
        env=env,
        check=False,
        capture=True,
    )
    last = (p.stdout or "").strip().splitlines()[-1:] or [""]
    if last[0] == "created":
        ok(f"seeded login {DEV_EMAIL}")
    elif last[0] == "exists-other-password":
        write_env_keys(API_ENV, {"DOGRAH_DEV_PASSWORD": ""})
        warn(
            f"{DEV_EMAIL} already exists in this database with another password; "
            "log in with that one, or delete the user and rerun setup"
        )
    elif last[0] != "exists":
        warn(
            "could not seed the dev login: "
            + " ".join((p.stdout or "").strip().splitlines()[-3:])
        )


def cmd_setup(args) -> dict:
    with CHECKOUT_LOCK:
        return _setup(args)


def _setup(args) -> dict:
    t0 = time.time()
    check_prereqs()
    runtime()  # fail fast, before minutes of installs
    # Start (and on first run, pull) the shared infra while deps install.
    box: dict = {}

    def _infra():
        try:
            box["ports"] = infra_up()
        except BaseException as e:  # re-raised below
            box["err"] = e

    th = threading.Thread(target=_infra, daemon=True)
    th.start()
    ensure_submodule()
    edition = getattr(args, "edition", "auto")
    ensure_enterprise(edition)
    ensure_cloud(edition)
    ensure_python()
    ensure_node()
    th.join()
    if "err" in box:
        raise box["err"]
    infra = box["ports"]
    running = _state_running()
    adopt = getattr(args, "adopt", False)
    ident = sync_env(infra, keep_ports=bool(running), adopt=adopt)
    env = load_api_env()
    if ident["db_local"] or adopt:
        migrate(env)
        seed_login(env)
    else:
        host = re.search(r"@([^/:?]+)", env.get("DATABASE_URL", ""))
        write_env_keys(API_ENV, {"DOGRAH_DEV_PASSWORD": ""})
        warn(
            f"DATABASE_URL in api/.env points at {host.group(1) if host else 'another server'}, "
            "outside the local stack; setup does not migrate or seed it. Rerun with --adopt to "
            "migrate it, or run `alembic -c api/alembic.ini upgrade head` yourself"
        )
    say()
    ok(
        f"setup done in {time.time() - t0:.0f}s  (checkout '{ident['slug']}', "
        f"db {ident['db'] if ident['db_local'] else '(external)'}, "
        f"redis db {ident['redis_db']}, api :{ident['api_port']}, ui :{ident['ui_port']})"
    )
    if not getattr(args, "_from_up", False):
        say("    next: uv run scripts/dev.py up")
    ident["infra"] = infra
    return ident


# ---------------------------------------------------------------------------
# tunnels
# ---------------------------------------------------------------------------


def download(url: str, dst: Path) -> None:
    try:
        with urllib.request.urlopen(url, timeout=60, context=tls()) as r:
            with open(dst, "wb") as f:
                shutil.copyfileobj(r, f)
            want = r.headers.get("Content-Length")
        got = dst.stat().st_size
        if want is None or got == int(want):
            return
        # urllib returns a short body without error when the connection drops.
        reason = f"connection closed after {got} of {want} bytes"
    except (OSError, http.client.HTTPException) as e:
        reason = str(getattr(e, "reason", e))
    # Proxies, TLS interception and flaky connections: curl copes with more,
    # and fails outright on a short transfer.
    curl = shutil.which("curl")
    if not curl:
        dst.unlink(missing_ok=True)
        die(f"could not download {url}: {reason}")
    p = subprocess.run(
        [curl, "-fsSL", "-o", str(dst), url], capture_output=True, text=True
    )
    if p.returncode != 0:
        dst.unlink(missing_ok=True)
        die(f"could not download {url}: {reason}; curl: {p.stderr.strip()}")


def cloudflared() -> str:
    found = shutil.which("cloudflared")
    if found:
        return found
    sysname, arch = platform.system().lower(), platform.machine().lower()
    arch = {
        "x86_64": "amd64",
        "amd64": "amd64",
        "arm64": "arm64",
        "aarch64": "arm64",
    }.get(arch, arch)
    target = CACHE_DIR / ("cloudflared.exe" if IS_WIN else "cloudflared")
    if target.exists():
        return str(target)
    base = "https://github.com/cloudflare/cloudflared/releases/latest/download/"
    asset = {
        "darwin": f"cloudflared-darwin-{arch}.tgz",
        "linux": f"cloudflared-linux-{arch}",
        "windows": f"cloudflared-windows-{arch}.exe",
    }[sysname]
    step(f"Downloading cloudflared ({asset}) into {CACHE_DIR}")
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = CACHE_DIR / asset
    download(base + asset, tmp)
    if asset.endswith(".tgz"):
        with tarfile.open(tmp) as tf:
            member = next(m for m in tf.getmembers() if m.name.endswith("cloudflared"))
            member.name = target.name
            tf.extract(member, CACHE_DIR)
        tmp.unlink()
    else:
        tmp.rename(target)
    target.chmod(0o755)
    return str(target)


# ---------------------------------------------------------------------------
# process supervisor
# ---------------------------------------------------------------------------

COLORS = ["36", "35", "33", "32", "34", "31", "96", "95"]
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_DEBUG_LINE = re.compile(r"\|\s*DEBUG\s*\|")


class Proc:
    def __init__(self, name: str, cmd: list, cwd: Path, env: dict, color: str):
        self.name, self.cmd, self.cwd, self.env, self.color = name, cmd, cwd, env, color
        self.p: subprocess.Popen | None = None
        self.log = LOG_DIR / f"{name}.log"

    def start(self, show, verbose: bool, width: int, url_sink=None) -> None:
        kw = {}
        if IS_WIN:
            kw["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kw["start_new_session"] = True
        if self.log.exists():
            self.log.replace(self.log.with_suffix(".log.1"))
        self.p = subprocess.Popen(
            [str(c) for c in self.cmd],
            cwd=str(self.cwd),
            env=self.env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            **kw,
        )
        prefix = _c(self.color, f"{self.name:<{width}} │ ")

        def pump():
            with open(self.log, "ab", buffering=0) as f:
                for raw in iter(self.p.stdout.readline, b""):
                    f.write(raw)
                    line = raw.decode("utf-8", "replace").rstrip()
                    if url_sink:
                        url_sink(line)
                    if show and (
                        verbose or not _DEBUG_LINE.search(_ANSI.sub("", line))
                    ):
                        sys.stdout.write(prefix + line + "\n")
                        sys.stdout.flush()

        threading.Thread(target=pump, daemon=True).start()

    def stop(self) -> None:
        if not self.p or self.p.poll() is not None:
            return
        try:
            if IS_WIN:
                subprocess.run(
                    ["taskkill", "/T", "/F", "/PID", str(self.p.pid)],
                    capture_output=True,
                )
            else:
                os.killpg(self.p.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass


class _FilesRoute(http.server.BaseHTTPRequestHandler):
    """What `up --public` exposes of MinIO: the objects of this checkout's
    bucket, read and upload only, like the remote deployment's /voice-audio/
    route. No listing, deletes, other buckets, admin API or credentials: the
    Authorization header is dropped, so MinIO's root login is useless here."""

    protocol_version = "HTTP/1.1"
    bucket = ""
    upstream = 9000

    def _deny(self, code: int = 403) -> None:
        # A rejected upload can leave unread body bytes on the socket.
        self.close_connection = True
        self.send_response(code)
        self.send_header("Connection", "close")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _forward(self) -> None:
        path, _, query = self.path.partition("?")
        prefix = f"/{self.bucket}/"
        if query or not path.startswith(prefix) or ".." in path:
            return self._deny()
        # Signed form uploads POST to the bucket root. Never expose a
        # bucket listing or accept arbitrary object writes through the tunnel.
        if self.command == "POST":
            if (
                path != prefix
                or self.headers.get_content_type() != "multipart/form-data"
            ):
                return self._deny()
        elif path == prefix and self.command != "OPTIONS":
            return self._deny()
        if self.headers.get("Transfer-Encoding"):
            return self._deny(411)
        length = int(self.headers.get("Content-Length") or 0)

        def body():
            left = length
            while left > 0:
                chunk = self.rfile.read(min(left, 1 << 16))
                if not chunk:
                    return
                left -= len(chunk)
                yield chunk

        skip = {"authorization", "host", "connection", "x-amz-security-token"}
        headers = {k: v for k, v in self.headers.items() if k.lower() not in skip}
        conn = http.client.HTTPConnection("127.0.0.1", self.upstream, timeout=120)
        try:
            conn.request(
                self.command, path, body=body() if length else None, headers=headers
            )
            resp = conn.getresponse()
            data = None if resp.getheader("Content-Length") else resp.read()
            self.send_response(resp.status, resp.reason)
            for k, v in resp.getheaders():
                if k.lower() not in ("connection", "transfer-encoding"):
                    self.send_header(k, v)
            if data is not None:
                self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if self.command != "HEAD":
                if data is not None:
                    self.wfile.write(data)
                else:
                    shutil.copyfileobj(resp, self.wfile)
        except OSError:
            self.close_connection = True
            try:
                self._deny(502)
            except OSError:
                pass
        finally:
            conn.close()

    do_GET = do_HEAD = do_POST = do_OPTIONS = _forward

    def do_DELETE(self) -> None:
        self._deny()

    do_PUT = do_PATCH = do_DELETE

    def log_message(self, *_) -> None:
        pass


def files_route(bucket: str, minio_port: int) -> int:
    """Serve _FilesRoute on a free localhost port; returns the port."""
    handler = type(
        "FilesRoute", (_FilesRoute,), {"bucket": bucket, "upstream": minio_port}
    )
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv.server_address[1]


# Run under watchfiles, which restarts them on save. The watcher outlives a
# worker that crashes, so the supervisor checks for the worker itself.
WATCHED = ("arq", "campaigns", "ari")


def _cmdline(*parts: str) -> str:
    """A command string for watchfiles, which splits it with shlex (posix=False
    on Windows, where quotes would be kept literally, so none are added)."""
    return " ".join(str(x) if IS_WIN else shlex.quote(str(x)) for x in parts)


def build_procs(ident: dict, env: dict, ui_env_over: dict) -> list[Proc]:
    py = str(VENV_PY)
    watch = [py, "-m", "watchfiles", "--filter", "python"]
    # watchfiles splits its command string without quoting on Windows, so a
    # path with spaces would break there; the venv is first on PATH anyway.
    wpy = "python" if IS_WIN else py
    roots = ["api", "pipecat/src"]
    ui_env = os.environ.copy()
    ui_env.update({"UI_PORT": str(ident["ui_port"]), "PORT": str(ident["ui_port"])})
    ui_env.update(ui_env_over)
    procs = [
        Proc(
            "api",
            [
                py,
                "-m",
                "uvicorn",
                "api.app:app",
                "--host",
                "0.0.0.0",
                "--port",
                str(ident["api_port"]),
                "--reload",
                *sum((["--reload-dir", r] for r in roots), []),
            ],
            ROOT,
            env,
            COLORS[0],
        ),
        Proc(
            "arq",
            [
                *watch,
                _cmdline(
                    wpy,
                    "-m",
                    "arq",
                    "api.tasks.arq.WorkerSettings",
                    "--custom-log-dict",
                    "api.tasks.arq.LOG_CONFIG",
                ),
                *roots,
            ],
            ROOT,
            env,
            COLORS[1],
        ),
        Proc(
            "campaigns",
            [
                *watch,
                _cmdline(wpy, "-m", "api.services.campaign.campaign_orchestrator"),
                *roots,
            ],
            ROOT,
            env,
            COLORS[2],
        ),
        Proc(
            "ari",
            [*watch, _cmdline(wpy, "-m", "api.services.telephony.ari_manager"), *roots],
            ROOT,
            env,
            COLORS[3],
        ),
        Proc(
            "ui",
            [shutil.which("node") or "node", "scripts/dev-server.mjs"],
            ROOT / "ui",
            ui_env,
            COLORS[4],
        ),
    ]
    return procs


def _state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text())
    except Exception:
        return {}


def _state_running() -> dict | None:
    s = _state()
    return s if s and pid_alive(s.get("pid")) else None


def _write_state(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state, indent=2))


def _pids_with_children() -> set[int] | None:
    """Every PID with a live child process right now, or None where that can't
    be told cheaply (Windows). Zombies don't count: a watcher does not reap the
    worker it lost."""
    if IS_WIN:
        return None
    try:
        txt = subprocess.run(
            ["ps", "-A", "-o", "ppid=,stat="], capture_output=True, text=True, timeout=5
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    parents = set()
    for line in txt.splitlines():
        ppid, _, stat = line.strip().partition(" ")
        if ppid.isdigit() and not stat.strip().startswith("Z"):
            parents.add(int(ppid))
    return parents


def _banner(s: dict) -> None:
    say()
    say(
        _c("1;32", "Dograh is running")
        + f"  (checkout '{s['slug']}', supervisor pid {s['pid']})"
    )
    rows = [
        ("App", s["ui_url"]),
        ("API", f"{s['api_url']}   (docs: {s['api_url']}/docs)"),
        (
            "Login",
            f"{DEV_EMAIL} / {s['password']}"
            if s.get("password")
            else f"{DEV_EMAIL} (an existing account; use its own password)",
        ),
    ]
    if s.get("public_ui"):
        rows += [("Public app", s["public_ui"])]
    if s.get("public_api"):
        rows += [("Public API", s["public_api"] + "  ← telephony webhooks + WSS")]
    rows += [
        (
            "Logs",
            "logs/dev/<name>.log (all levels) · `uv run scripts/dev.py logs api -f`",
        ),
        (
            "Reload",
            "saving api/ or pipecat/src restarts api, arq, campaigns, ari; ui hot-reloads",
        ),
        (
            "Stop",
            ("`uv run scripts/dev.py down`" if s.get("detached") else "Ctrl-C")
            + " (infra keeps running)",
        ),
    ]
    for k, v in rows:
        say(f"  {k:<11} {v}")
    if s.get("public_api") and not s.get("public_ui"):
        say(
            "  Tunnel URLs change on every `up`; re-point inbound numbers, or use a fixed hostname."
        )
    if is_remote_session() and not s.get("public_ui"):
        say()
        warn(
            "This looks like a remote machine. Browsers only allow the microphone on https:// or localhost:"
        )
        say(
            f"      forward ports: ssh -L {s['ui_port']}:localhost:{s['ui_port']} -L {s['api_port']}:localhost:{s['api_port']} <host>"
        )
        say(
            "      (the ports must match: the app calls the API at the URL above), or run `up --public`"
        )
        say(
            "      for public HTTPS URLs. Browser test calls also need inbound UDP 32768-60999 to this"
        )
        say("      machine, or a TURN server (TURN_* in api/.env).")
    say()


def cmd_up(args) -> int:
    running = _state_running()
    if running:
        say(f"Already running for this checkout (pid {running['pid']}).")
        _banner(running)
        return 0
    if args.detach:
        return _up_detached(args)

    # Held until the processes are started and the state file names them, so a
    # concurrent setup or up in this checkout waits instead of racing.
    with CHECKOUT_LOCK:
        running = _state_running()
        if running:
            say(f"Already running for this checkout (pid {running['pid']}).")
            _banner(running)
            return 0
        args._from_up = True
        ident = cmd_setup(args)
        env = load_api_env()
        api_url, ui_url = (
            f"http://localhost:{ident['api_port']}",
            f"http://localhost:{ident['ui_port']}",
        )
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        STATE_DIR.mkdir(parents=True, exist_ok=True)

        tunnels: list[Proc] = []
        ui_over: dict[str, str] = {}
        public: dict[str, str] = {}
        if args.tunnel or args.public:
            if (env.get("OSS_JWT_SECRET") or "change-me").startswith("change-me"):
                die(
                    "OSS_JWT_SECRET in api/.env is empty or the default; a public URL would "
                    "accept forged logins",
                    "remove it from api/.env and rerun: setup generates one",
                )
            targets = [("tunnel-api", ident["api_port"])]
            if args.public:
                targets.append(("tunnel-ui", ident["ui_port"]))
                if _is_local_url(env.get("MINIO_ENDPOINT")):
                    # Upload and recording URLs point the browser at MinIO;
                    # expose only this checkout's objects, never MinIO itself.
                    targets.append(
                        (
                            "tunnel-files",
                            files_route(
                                env.get("MINIO_BUCKET") or ident["bucket"],
                                ident["infra"]["minio"],
                            ),
                        )
                    )
            step(
                "Opening Cloudflare quick tunnel(s): public HTTPS, random hostname, new on every run"
            )
            cf = cloudflared()
            metrics_port = _pick_port(None, 20241, set(), False)
            for name, port in targets:
                found: list[str] = []

                def sink(line: str, found: list[str] = found) -> None:
                    # cloudflared also logs its own API host; skip that one.
                    found.extend(
                        u
                        for u in re.findall(
                            r"https://[a-z0-9-]+\.trycloudflare\.com", line
                        )
                        if u != "https://api.trycloudflare.com"
                    )

                extra = (
                    ["--metrics", f"127.0.0.1:{metrics_port}"]
                    if name == "tunnel-api"
                    else []
                )
                t = Proc(
                    name,
                    [
                        cf,
                        "tunnel",
                        "--no-autoupdate",
                        *extra,
                        "--url",
                        f"http://127.0.0.1:{port}",
                    ],
                    ROOT,
                    os.environ.copy(),
                    "90",
                )
                t.start(show=False, verbose=False, width=0, url_sink=sink)
                deadline = time.time() + 45
                while not found and time.time() < deadline and t.p.poll() is None:
                    time.sleep(0.3)
                if not found:
                    for x in tunnels + [t]:
                        x.stop()
                    die("cloudflared did not report a tunnel URL", f"see {t.log}")
                public[name] = found[0]
                tunnels.append(t)
            # The API reads its public URL from cloudflared's metrics, the same way
            # the compose deployment does; webhooks and telephony use it.
            env["CLOUDFLARED_METRICS_URL"] = f"http://127.0.0.1:{metrics_port}/metrics"
            ok(f"api   → {public['tunnel-api']}  (telephony webhooks, WSS)")
            if args.public:
                # Remote browser: the app and every browser→API call go public.
                env.update(
                    {
                        "BACKEND_API_ENDPOINT": public["tunnel-api"],
                        "UI_APP_URL": public["tunnel-ui"],
                    }
                )
                ui_over["NEXT_PUBLIC_BACKEND_URL"] = public["tunnel-api"]
                ok(f"ui    → {public['tunnel-ui']}")
                if "tunnel-files" in public:
                    env["MINIO_PUBLIC_ENDPOINT"] = public["tunnel-files"]
                    ok(f"files → {public['tunnel-files']}  (uploads, recordings)")

        procs = build_procs(ident, env, ui_over)
        width = max(len(p.name) for p in procs)
        stopping = threading.Event()

        def shutdown(*_):
            if stopping.is_set():
                return
            stopping.set()
            say("\n" + _c("33", "stopping…"))
            for p in procs + tunnels:
                p.stop()
            deadline = time.time() + 8
            for p in procs + tunnels:
                while p.p and p.p.poll() is None and time.time() < deadline:
                    time.sleep(0.1)
                if p.p and p.p.poll() is None and not IS_WIN:
                    try:
                        os.killpg(p.p.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
            STATE_FILE.unlink(missing_ok=True)

        signal.signal(signal.SIGINT, shutdown)
        signal.signal(signal.SIGTERM, shutdown)
        if hasattr(signal, "SIGHUP"):
            signal.signal(signal.SIGHUP, shutdown)

        step("Starting api, arq, campaigns, ari, ui")
        for p in procs:
            p.start(show=not args._quiet, verbose=args.verbose, width=width)

        state = {
            "pid": os.getpid(),
            "slug": ident["slug"],
            "root": str(ROOT),
            "api_port": ident["api_port"],
            "ui_port": ident["ui_port"],
            "api_url": api_url,
            "ui_url": ui_url,
            "public_api": public.get("tunnel-api"),
            "public_ui": public.get("tunnel-ui"),
            "public_files": public.get("tunnel-files"),
            "password": env.get("DOGRAH_DEV_PASSWORD"),
            "healthy": False,
            "startup_error": None,
            "down": [],
            "procs": {p.name: p.p.pid for p in procs + tunnels},
            "logs": str(LOG_DIR),
            "started_at": time.time(),
            "detached": args._quiet,
        }
        _write_state(state)

    health = f"http://127.0.0.1:{ident['api_port']}/api/v1/health"
    misses: dict[str, int] = {}

    def down_procs() -> set[str]:
        """Supervised processes that are not running. A watched worker that
        crashed leaves its watcher alive with no child, so look for the child
        (three checks in a row, since a restart briefly has none)."""
        parents = _pids_with_children()
        gone = set()
        for p in procs:
            alive = p.p.poll() is None
            if alive and p.name in WATCHED and parents is not None:
                misses[p.name] = 0 if p.p.pid in parents else misses.get(p.name, 0) + 1
                alive = misses[p.name] < 3
            if not alive:
                gone.add(p.name)
        return gone

    deadline = time.time() + 180
    problem = None
    while not stopping.is_set():
        down = down_procs()
        if down:
            problem = f"{', '.join(sorted(down))} stopped during startup"
            break
        api_up, ui_up = http_ok(health), not port_free(ident["ui_port"])
        if api_up and ui_up:
            break
        if time.time() > deadline:
            problem = (
                "API not healthy"
                if not api_up
                else f"ui not listening on :{ident['ui_port']}"
            ) + " after 180s"
            break
        time.sleep(1)
    if not stopping.is_set():
        state.update(healthy=problem is None, startup_error=problem)
        _write_state(state)
        if problem is None:
            if public:
                pub_ok = any(
                    http_ok(public["tunnel-api"] + "/api/v1/health", timeout=5)
                    or time.sleep(2)
                    for _ in range(15)
                )
                (ok if pub_ok else warn)(
                    f"public API health {'reachable' if pub_ok else 'NOT reachable yet'}"
                )
            _banner(state)
        else:
            warn(
                f"not ready: {problem}. Read the lines above or logs/dev/<name>.log; "
                "saving a fix restarts api, arq, campaigns and ari"
            )

    reported: set[str] = set()
    while not stopping.is_set():
        down = down_procs()
        for name in sorted(down - reported):
            p = next(x for x in procs if x.name == name)
            code = p.p.poll()
            warn(
                f"{name} "
                + (
                    f"exited with code {code}"
                    if code is not None
                    else "crashed; save a fix to restart it"
                )
                + f" (log: {p.log})"
            )
        for name in sorted(reported - down):
            ok(f"{name} running again")
        if down != reported:
            reported = down
            state.update(
                down=sorted(down), healthy=not down
            )  # status probes the API live
            _write_state(state)
        if all(p.p.poll() is not None for p in procs):
            shutdown()
            return 1
        time.sleep(1)
    return 0


def _up_detached(args) -> int:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, str(Path(__file__).resolve()), "up", "--_quiet"]
    for flag in ("tunnel", "public", "verbose", "adopt"):
        if getattr(args, flag):
            cmd.append("--" + flag)
    cmd += ["--edition", getattr(args, "edition", "auto")]
    log = open(LOG_DIR / "supervisor.log", "wb")
    kw = (
        {"creationflags": 0x00000008 | 0x00000200}
        if IS_WIN
        else {"start_new_session": True}
    )
    p = subprocess.Popen(
        cmd,
        cwd=str(ROOT),
        stdin=subprocess.DEVNULL,
        stdout=log,
        stderr=subprocess.STDOUT,
        **kw,
    )
    say(
        f"Starting in the background (pid {p.pid}); setup output → logs/dev/supervisor.log"
    )
    deadline = time.time() + 1800  # first run includes installs
    last = 0
    while time.time() < deadline:
        if p.poll() is not None:
            other = _state_running()
            if p.returncode == 0 and other:  # another `up` got there first
                _banner(other)
                return 0
            tail = (
                (LOG_DIR / "supervisor.log")
                .read_text(errors="replace")
                .strip()
                .splitlines()[-20:]
            )
            die("background start failed:\n" + "\n".join(tail))
        s = _state()
        if s.get("pid") == p.pid and s.get("healthy"):
            _banner(s)
            return 0
        if s.get("pid") == p.pid and s.get("startup_error"):
            warn(f"started, but not ready: {s['startup_error']}")
            say(
                "    The processes keep running, so saving a fix can recover it. "
                "`uv run scripts/dev.py logs <name>` shows why; `down` stops them."
            )
            return 1
        lines = (LOG_DIR / "supervisor.log").read_text(errors="replace").splitlines()
        for line in lines[last:]:
            if line.startswith(("==>", "  ✓", "  !", "\033")):
                say(line)
        last = len(lines)
        time.sleep(1)
    die("timed out waiting for the background start")
    return 1


# ---------------------------------------------------------------------------
# down / status / logs / doctor / gc
# ---------------------------------------------------------------------------


def cmd_down(args) -> int:
    s = _state()
    if s and pid_alive(s.get("pid")):
        try:
            os.kill(s["pid"], signal.SIGTERM)
        except ProcessLookupError:
            pass
        deadline = time.time() + 15
        while pid_alive(s["pid"]) and time.time() < deadline:
            time.sleep(0.2)
        ok(f"stopped checkout '{s.get('slug')}'")
    else:
        for name, pid in (s.get("procs") or {}).items():
            if pid_alive(pid) and not IS_WIN:
                try:
                    os.killpg(pid, signal.SIGTERM)
                except Exception:
                    pass
        STATE_FILE.unlink(missing_ok=True)
        say("nothing running for this checkout")
    if args.infra:
        rt = runtime()
        others = [
            w
            for w in worktrees()
            if w != ROOT.resolve()
            and pid_alive(
                (
                    json.loads((w / "run/dev/state.json").read_text())
                    if (w / "run/dev/state.json").exists()
                    else {}
                ).get("pid")
            )
        ]
        if others and not args.force:
            die(
                "other worktrees are still running: " + ", ".join(map(str, others)),
                "stop them first or pass --force",
            )
        run(rt.compose_cmd("stop"), quiet=True)
        ok(f"stopped shared infra '{INFRA_PROJECT}' (data kept in volumes)")
    return 0


def cmd_status(args) -> int:
    s = _state_running() or {}
    a = read_env(API_ENV)
    info = {
        "root": str(ROOT),
        "slug": a.get("DOGRAH_WORKTREE_SLUG"),
        "running": bool(s),
        "healthy": bool(s)
        and not s.get("down")
        and http_ok(f"http://127.0.0.1:{s.get('api_port')}/api/v1/health")
        and not port_free(int(s.get("ui_port") or 0)),
        "ui_url": s.get("ui_url")
        or (
            f"http://localhost:{read_env(UI_ENV).get('UI_PORT')}"
            if UI_ENV.exists()
            else None
        ),
        "api_url": s.get("api_url") or a.get("BACKEND_API_ENDPOINT"),
        "public_api": s.get("public_api"),
        "public_ui": s.get("public_ui"),
        "public_files": s.get("public_files"),
        "startup_error": s.get("startup_error"),
        "login": {
            "email": DEV_EMAIL,
            "password": a.get("DOGRAH_DEV_PASSWORD") or None,
        },
        "database_url": a.get("DATABASE_URL"),
        "redis_url": a.get("REDIS_URL"),
        "processes": {
            n: pid_alive(p) and n not in (s.get("down") or [])
            for n, p in (s.get("procs") or {}).items()
        },
        "logs": str(LOG_DIR),
    }
    try:
        rt = runtime()
        info["infra"] = {
            "project": INFRA_PROJECT,
            "runtime": str(rt),
            "ports": infra_ports(rt),
        }
    except DevError as e:
        info["infra"] = {"error": str(e)}
    if args.json:
        say(json.dumps(info, indent=2))
    else:
        for k, v in info.items():
            say(f"{k:<13} {v}")
    return 0


def cmd_logs(args) -> int:
    files = sorted(LOG_DIR.glob("*.log"))
    if args.name:
        files = [f for f in files if f.stem == args.name]
        if not files:
            die(
                f"no log named {args.name}",
                "have: " + ", ".join(f.stem for f in sorted(LOG_DIR.glob("*.log"))),
            )
    if args.run:
        pat = f"run_id={args.run}]"
        for f in files:
            for line in f.read_text(errors="replace").splitlines():
                if pat in line:
                    say(f"{f.stem} │ {line}")
        return 0
    if not args.follow:
        for f in files:
            for line in f.read_text(errors="replace").splitlines()[-args.lines :]:
                say(f"{f.stem} │ {line}")
        return 0
    cursors: dict[Path, tuple[tuple[int, int] | None, int]] = {}
    for f in files:
        try:
            info = f.stat()
            cursors[f] = ((info.st_dev, info.st_ino), max(0, info.st_size - 4000))
        except FileNotFoundError:
            # A path observed by glob may already be in the rotation gap.
            cursors[f] = (None, 0)

    def emit(f: Path, chunk: bytes) -> None:
        for line in chunk.decode("utf-8", "replace").splitlines():
            say(f"{f.stem} │ {line}")

    def drain_rotated(f: Path) -> None:
        identity, offset = cursors[f]
        if identity is None:
            return
        # Proc.start keeps the previous log at .log.1. Reopen it briefly rather
        # than retaining a handle that could block the next rename on Windows.
        try:
            fh = f.with_suffix(".log.1").open("rb")
        except FileNotFoundError:
            return
        with fh:
            info = os.fstat(fh.fileno())
            if (info.st_dev, info.st_ino) != identity:
                return
            fh.seek(offset)
            chunk = fh.read()
            cursors[f] = (identity, fh.tell())
        emit(f, chunk)

    try:
        while True:
            for f in files:
                try:
                    fh = f.open("rb")
                except FileNotFoundError:
                    drain_rotated(f)
                    continue
                with fh:
                    info = os.fstat(fh.fileno())
                    identity = (info.st_dev, info.st_ino)
                    previous_identity, offset = cursors[f]
                    if identity != previous_identity:
                        drain_rotated(f)
                        offset = 0
                    elif info.st_size < offset:
                        offset = 0
                    fh.seek(offset)
                    chunk = fh.read()
                    cursors[f] = (identity, fh.tell())
                emit(f, chunk)
            time.sleep(0.5)
    except KeyboardInterrupt:
        return 0


def cmd_doctor(args) -> int:
    problems = 0

    def check(label: str, good: bool, hint: str = "") -> None:
        nonlocal problems
        if good:
            ok(label)
        else:
            problems += 1
            warn(label + (f"  → {hint}" if hint else ""))

    for t in ("git", "uv", "node", "npm"):
        check(f"{t} on PATH", bool(shutil.which(t)))
    check("ffmpeg on PATH", bool(shutil.which("ffmpeg")), FFMPEG_HINT)
    try:
        rt = runtime()
        check(f"container runtime: {rt}", True)
        ports = infra_ports(rt)
        check(
            f"shared infra '{INFRA_PROJECT}' running" + (f" {ports}" if ports else ""),
            bool(ports),
            "`uv run scripts/dev.py up` starts it",
        )
    except DevError as e:
        check("container runtime", False, str(e))
    check(
        "pipecat submodule",
        (ROOT / "pipecat/pyproject.toml").exists(),
        "`uv run scripts/dev.py setup`",
    )
    check("venv/", VENV_PY.exists(), "`uv run scripts/dev.py setup`")
    if VENV_PY.exists():
        check(
            "venv/ Python trusts CA certificates",
            venv_python()[1] > 0,
            "`uv run scripts/dev.py setup` rebuilds it on a uv-managed Python",
        )
    check(
        "env files",
        API_ENV.exists() and UI_ENV.exists(),
        "`uv run scripts/dev.py setup`",
    )
    s = _state_running()
    if s:
        check(
            f"api healthy on :{s['api_port']}",
            http_ok(f"http://127.0.0.1:{s['api_port']}/api/v1/health"),
        )
        if s.get("public_api"):
            check(
                f"public API reachable {s['public_api']}",
                http_ok(s["public_api"] + "/api/v1/health", 8),
            )
    else:
        say("  · not running (skip runtime checks)")
    if is_remote_session():
        warn(
            "remote session: open the app via SSH port-forwarding (localhost) or `up --tunnel`; "
            "plain http://<server-ip> blocks the microphone"
        )
    a = read_env(API_ENV)
    if a.get("ENABLE_COTURN", "false").lower() != "true":
        say(
            "  · no TURN configured: browser test calls need direct UDP to this machine"
        )
    return 1 if problems else 0


def cmd_gc(args) -> int:
    """Drop databases this tool created for checkouts that no longer exist.
    Untagged databases (anything you made by hand) are never touched."""
    infra_up()
    dead = []
    for name, comment in _db_comments().items():
        owner = _owner(comment)
        if owner and name != "postgres" and not Path(owner).exists():
            dead.append(name)
    _ensure_registry()
    dead_redis = {i: r for i, r in _registry_rows().items() if not Path(r).exists()}
    if not dead and not dead_redis:
        ok("nothing to collect")
        return 0
    for d in dead:
        if args.dry_run:
            say(f"  would drop {d}")
        else:
            psql(f'DROP DATABASE IF EXISTS "{d}" WITH (FORCE)')
            ok(f"dropped {d}")
    for i, r in sorted(dead_redis.items()):
        if args.dry_run:
            say(f"  would release Redis index {i}")
        else:
            _registry(
                f"DELETE FROM redis_index WHERE idx = {i} AND root = {sql_str(r)}"
            )
            ok(f"released Redis index {i}")
    return 0


# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="uv run scripts/dev.py", description=__doc__.split("\n\n")[0]
    )
    sub = ap.add_subparsers(dest="cmd", required=True)
    se = sub.add_parser(
        "setup",
        help="install deps, start infra, create this checkout's DB, write env files",
    )
    se.add_argument(
        "--adopt",
        action="store_true",
        help="use an existing database that holds data from before scripts/dev.py, "
        "or migrate a DATABASE_URL that points outside the local stack",
    )
    EDITION = dict(
        choices=["auto", "enterprise", "community"],
        default="auto",
        help="auto (default): Enterprise if the private ee/ repo is readable, "
        "else Community; community removes any staged Enterprise files",
    )
    se.add_argument("--edition", **EDITION)
    up = sub.add_parser(
        "up", help="setup + run every process (foreground, Ctrl-C stops)"
    )
    up.add_argument("--edition", **EDITION)
    up.add_argument(
        "-d",
        "--detach",
        action="store_true",
        help="run in the background, return once healthy",
    )
    up.add_argument(
        "--tunnel",
        action="store_true",
        help="public HTTPS/WSS URL for the API (telephony webhooks); app stays on localhost",
    )
    up.add_argument(
        "--public",
        action="store_true",
        help="public HTTPS URLs for the app and API (remote browser, phone); implies --tunnel",
    )
    up.add_argument("--adopt", action="store_true", help=argparse.SUPPRESS)
    up.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="show DEBUG lines too (files always have them)",
    )
    up.add_argument("--_quiet", action="store_true", help=argparse.SUPPRESS)
    dn = sub.add_parser("down", help="stop this checkout's processes")
    dn.add_argument(
        "--infra", action="store_true", help="also stop the shared infra containers"
    )
    dn.add_argument("--force", action="store_true")
    st = sub.add_parser("status", help="what is running, URLs, login, ports")
    st.add_argument("--json", action="store_true")
    lg = sub.add_parser("logs", help="show logs (all levels)")
    lg.add_argument(
        "name", nargs="?", help="api | arq | campaigns | ari | ui | tunnel-api ..."
    )
    lg.add_argument("-f", "--follow", action="store_true")
    lg.add_argument("-n", "--lines", type=int, default=50)
    lg.add_argument("--run", help="only lines for this workflow run id")
    sub.add_parser("doctor", help="check prerequisites and the running stack")
    gc = sub.add_parser("gc", help="drop databases of worktrees that no longer exist")
    gc.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    os.chdir(ROOT)
    global INFRA_PROJECT
    INFRA_PROJECT = (
        os.environ.get("DOGRAH_INFRA_PROJECT")
        or read_env(API_ENV).get("DOGRAH_INFRA_PROJECT")
        or "dograh"
    )
    try:
        return {
            "setup": lambda a: (cmd_setup(a), 0)[1],
            "up": cmd_up,
            "down": cmd_down,
            "status": cmd_status,
            "logs": cmd_logs,
            "doctor": cmd_doctor,
            "gc": cmd_gc,
        }[args.cmd](args)
    except DevError as e:
        say(_c("31", "✗ ") + str(e))
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
