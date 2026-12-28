import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "protocol.file.allow=always", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def repos(tmp_path, monkeypatch):
    """A dograh clone with pipecat checked out, and a linked worktree without."""
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "t")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "t@example.com")
    # Submodule clones run in child processes, which refuse file URLs by default.
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "protocol.file.allow")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "always")

    upstream = tmp_path / "upstream"
    upstream.mkdir()
    git(upstream, "init", "-q", "-b", "main")
    (upstream / "pyproject.toml").write_text("")
    git(upstream, "add", ".")
    git(upstream, "commit", "-qm", "one")

    main = tmp_path / "any name"
    main.mkdir()
    git(main, "init", "-q", "-b", "main")
    git(main, "submodule", "add", "-q", upstream.as_uri(), "pipecat")
    git(main, "commit", "-qm", "add pipecat")
    worktree = tmp_path / "elsewhere" / "wt"
    git(main, "worktree", "add", "-q", "-b", "wt", str(worktree))
    return upstream, main, worktree


@pytest.fixture
def dev_cli(monkeypatch):
    script = Path(__file__).resolve().parents[2] / "scripts/dev.py"
    spec = importlib.util.spec_from_file_location("dev_cli", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    def at(root: Path):
        # run() and out() bind ROOT as their default cwd at import.
        monkeypatch.setattr(module, "ROOT", root)
        for fn in (module.run, module.out):
            monkeypatch.setitem(fn.__kwdefaults__, "cwd", root)
        return module

    return at


def test_worktree_copies_pipecat_and_stays_independent(repos, dev_cli):
    _, main, worktree = repos
    dev = dev_cli(worktree)
    source = dev.local_pipecat()
    assert Path(source).samefile(main / ".git/modules/pipecat")

    dev.ensure_submodule()

    assert (worktree / "pipecat/pyproject.toml").exists()
    gitdir = Path(git(worktree / "pipecat", "rev-parse", "--absolute-git-dir"))
    assert not (gitdir / "objects/info/alternates").exists()


def test_worktree_gets_a_pin_the_main_checkout_lacks(repos, dev_cli):
    upstream, _, worktree = repos
    git(upstream, "commit", "-q", "--allow-empty", "-m", "two")
    pin = git(upstream, "rev-parse", "HEAD")
    git(worktree, "update-index", "--cacheinfo", f"160000,{pin},pipecat")

    dev_cli(worktree).ensure_submodule()

    assert git(worktree / "pipecat", "rev-parse", "HEAD") == pin


def test_nothing_to_copy_from(repos, dev_cli):
    _, main, worktree = repos
    # The main checkout itself never copies from itself.
    assert dev_cli(main).local_pipecat() == ""

    # A partial clone lacks file contents, so a copy of it would be broken.
    git(main / "pipecat", "config", "remote.origin.promisor", "true")
    assert dev_cli(worktree).local_pipecat() == ""

    git(main, "submodule", "deinit", "-f", "pipecat")
    assert dev_cli(worktree).local_pipecat() == ""


def test_fresh_clone_fetches_the_pin_without_old_file_contents(repos, dev_cli):
    upstream, main, _ = repos
    git(upstream, "config", "uploadpack.allowFilter", "true")
    old_blob = git(upstream, "rev-parse", "HEAD:pyproject.toml")
    (upstream / "pyproject.toml").write_text("# new")
    git(upstream, "commit", "-qam", "two")
    pin = git(upstream, "rev-parse", "HEAD")
    fresh = main.parent / "fresh"
    git(main.parent, "clone", "-q", str(main), str(fresh))
    git(fresh, "update-index", "--cacheinfo", f"160000,{pin},pipecat")

    dev_cli(fresh).ensure_submodule()

    pipecat = fresh / "pipecat"
    assert git(pipecat, "rev-parse", "HEAD") == pin
    assert (pipecat / "pyproject.toml").read_text() == "# new"
    assert git(pipecat, "config", "remote.origin.promisor") == "true"
    missing = git(pipecat, "rev-list", "--objects", "--all", "--missing=print")
    assert f"?{old_blob}" in missing.splitlines()


def test_falls_back_to_a_plain_fetch(repos, dev_cli, monkeypatch):
    _, _, worktree = repos
    dev = dev_cli(worktree)
    monkeypatch.setattr(dev, "local_pipecat", lambda: str(worktree / "missing"))

    dev.ensure_submodule()

    assert (worktree / "pipecat/pyproject.toml").exists()


def test_cloud_is_skipped_without_access(repos, dev_cli):
    _, _, worktree = repos
    git(
        worktree,
        "config",
        "-f",
        ".gitmodules",
        "submodule.cloud.url",
        (worktree / "no-access").as_uri(),
    )
    dev = dev_cli(worktree)
    assert dev.fetch_private_submodule("cloud") is False
    dev.ensure_cloud("auto")
    assert not (worktree / "cloud").exists()


def test_cloud_is_fetched_and_linked_until_community(repos, dev_cli, monkeypatch):
    _, main, worktree = repos
    upstream = main.parent / "cloud-upstream"
    (upstream / "dograh_cloud").mkdir(parents=True)
    (upstream / "dograh_cloud/__init__.py").write_text("")
    (upstream / "ui").mkdir()
    (upstream / "ui/page.tsx").write_text("hosted")
    git(upstream, "init", "-q", "-b", "main")
    git(upstream, "add", ".")
    git(upstream, "commit", "-qm", "one")
    pin = git(upstream, "rev-parse", "HEAD")
    for key, value in (
        ("path", "cloud"),
        ("url", upstream.as_uri()),
        ("update", "none"),
    ):
        git(worktree, "config", "-f", ".gitmodules", f"submodule.cloud.{key}", value)
    git(worktree, "update-index", "--add", "--cacheinfo", f"160000,{pin},cloud")
    dev = dev_cli(worktree)
    monkeypatch.setattr(dev, "API_ENV", worktree / "api/.env")
    monkeypatch.setenv("DEPLOYMENT_MODE", "oss")
    dev.ensure_cloud("auto")
    page = worktree / "ui/src/app/(cloud)/page.tsx"
    assert not page.exists()
    monkeypatch.setenv("DEPLOYMENT_MODE", "saas")
    dev.ensure_cloud("auto")
    assert not page.exists()
    (worktree / "api").mkdir(exist_ok=True)
    (worktree / "api/ee").symlink_to(worktree / "ee")
    dev.ensure_cloud("auto")
    dev.ensure_cloud("auto")  # setup is rerun on every folder open
    assert page.read_text() == "hosted"

    assert git(worktree / "cloud", "rev-parse", "HEAD") == pin
    subprocess.run(
        [sys.executable, "-c", "import dograh_cloud"], cwd=worktree, check=True
    )

    dev.ensure_cloud("community")
    assert not page.exists()

    assert not (worktree / "dograh_cloud").is_symlink()
    assert (worktree / "cloud/dograh_cloud/__init__.py").exists()


@pytest.mark.parametrize("failure", ["copy", "marker", "rename"])
def test_interrupted_cloud_staging_keeps_last_good_ui_and_retries(
    tmp_path, dev_cli, monkeypatch, failure
):
    dev = dev_cli(tmp_path)
    source = tmp_path / "cloud/ui/page.tsx"
    source.parent.mkdir(parents=True)
    source.write_text("original")
    dev.stage_cloud_ui(True)
    staged = tmp_path / "ui/src/app/(cloud)/page.tsx"
    source.write_text("updated")

    def interrupt_copy(src, dst):
        dst.mkdir(parents=True)
        (dst / "page.tsx").write_text("partial")
        raise KeyboardInterrupt

    def fail_marker(path):
        raise OSError("disk full")

    rename = Path.rename

    def fail_install(path, destination):
        if path.name == "incoming":
            raise OSError("cannot install new UI")
        return rename(path, destination)

    with monkeypatch.context() as patch:
        if failure == "copy":
            patch.setattr(dev.shutil, "copytree", interrupt_copy)
        elif failure == "marker":
            patch.setattr(Path, "touch", fail_marker)
        else:
            patch.setattr(Path, "rename", fail_install)
        with pytest.raises(KeyboardInterrupt if failure == "copy" else OSError):
            dev.stage_cloud_ui(True)

    assert staged.read_text() == "original"
    dev.stage_cloud_ui(True)
    assert staged.read_text() == "updated"


def test_hosted_ui_is_removed_when_switching_editions(tmp_path, dev_cli):
    dev = dev_cli(tmp_path)
    source = tmp_path / "cloud/ui"
    ui = tmp_path / "ui/src"
    (ui / "app").mkdir(parents=True)
    for name in ("_lib/landing.ts", "_client/sdk.gen.ts", "example/page.tsx"):
        (source / name).parent.mkdir(parents=True, exist_ok=True)
        (source / name).write_text("example")
    dev.stage_cloud_ui(True)
    assert "app/(cloud)/_lib/landing" in (ui / "hosted.ts").read_text()
    route = ui / "app/(cloud)/example/page.tsx"
    assert route.read_text() == "example"
    (source / "example/page.tsx").unlink()
    dev.stage_cloud_ui(True)
    assert not route.exists()
    dev.ensure_enterprise("community")
    assert not (ui / "app/(cloud)").exists()
    assert not (ui / "hosted.ts").exists()
    assert (source / "_lib/landing.ts").exists()


def test_failed_landing_page_install_restores_previous_routes(
    tmp_path, dev_cli, monkeypatch
):
    dev = dev_cli(tmp_path)
    source = tmp_path / "cloud/ui/_lib/landing.ts"
    source.parent.mkdir(parents=True)
    source.write_text("original")
    dev.stage_cloud_ui(True)
    source.write_text("updated")
    ui = tmp_path / "ui/src"
    previous = (ui / "hosted.ts").read_text()

    def interrupt_replace(path, destination):
        raise OSError("cannot install new landing page")

    monkeypatch.setattr(Path, "replace", interrupt_replace)
    with pytest.raises(OSError):
        dev.stage_cloud_ui(True)
    assert (ui / "hosted.ts").read_text() == previous
    assert (ui / "app/(cloud)/_lib/landing.ts").read_text() == "original"
