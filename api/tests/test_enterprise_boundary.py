"""The open-source core must not import the enterprise package.

``api/ee`` is licensed separately and has to stay removable: an open-source
build without it must still import and run. Core code reaches it only through
``api.services.enterprise``, which loads it by name at runtime.
"""

import ast
from pathlib import Path

API_ROOT = Path(__file__).resolve().parents[1]
ENTERPRISE = "api.ee"
# Tests may exercise enterprise code directly.
EXEMPT = {API_ROOT / "ee", API_ROOT / "tests", API_ROOT / "alembic"}


def _imports(tree: ast.AST):
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            yield node.module
            # ``from api import ee`` names the package without ``api.ee``.
            yield from (f"{node.module}.{alias.name}" for alias in node.names)


def test_core_does_not_import_the_enterprise_package():
    offenders = []
    for path in API_ROOT.rglob("*.py"):
        if any(root in path.parents for root in EXEMPT) or "venv" in path.parts:
            continue
        tree = ast.parse(path.read_text(), filename=str(path))
        if any(
            name == ENTERPRISE or name.startswith(ENTERPRISE + ".")
            for name in _imports(tree)
        ):
            offenders.append(str(path.relative_to(API_ROOT)))
    assert not offenders, (
        "These files import api.ee directly. Register what they need through "
        f"api.services.enterprise instead: {offenders}"
    )


async def test_core_works_without_the_enterprise_package(monkeypatch):
    """With api.ee missing, nothing is registered and no feature is on."""
    import importlib

    from api.services import enterprise as seam

    def missing(name):
        if name == seam.ENTERPRISE_PACKAGE:
            raise ModuleNotFoundError(f"No module named {name!r}", name=name)
        return importlib.import_module(name)

    monkeypatch.setattr(seam, "_registry", None)
    monkeypatch.setattr(seam.importlib, "import_module", missing)

    registry = seam.enterprise()

    assert registry.license_provider is None
    assert registry.routers == []

    from api.services import entitlements

    monkeypatch.setattr(entitlements, "DEPLOYMENT_MODE", "saas")
    assert await entitlements.enabled_features() == frozenset()


def test_a_broken_enterprise_package_is_not_mistaken_for_a_missing_one(monkeypatch):
    from api.services import enterprise as seam

    def broken(name):
        raise ModuleNotFoundError(
            "No module named 'some_dependency'", name="some_dependency"
        )

    monkeypatch.setattr(seam, "_registry", None)
    monkeypatch.setattr(seam.importlib, "import_module", broken)

    try:
        seam.enterprise()
    except ModuleNotFoundError as exc:
        assert exc.name == "some_dependency"
    else:
        raise AssertionError("a missing dependency inside api.ee must surface")
