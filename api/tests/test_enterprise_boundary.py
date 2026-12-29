"""The open-source core must not import either private package directly.

``api/ee`` is licensed separately and has to stay removable: an open-source
build without it must still import and run. Core code reaches it only through
``api.services.enterprise``, which loads it by name at runtime.
"""

import ast
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

API_ROOT = Path(__file__).resolve().parents[1]
PRIVATE_PACKAGES = ("api.ee", "dograh_cloud")
# Tests may exercise enterprise code directly.
EXEMPT = {API_ROOT / "ee", API_ROOT / "tests"}


def _imports(tree: ast.AST, package: str):
    """Absolute names of everything a module imports. ``package`` is the
    module's own package, used to resolve relative imports."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                parent = package.split(".")[: len(package.split(".")) - node.level + 1]
                base = ".".join([*parent, base] if base else parent)
            if not base:
                continue
            yield base
            # ``from api import ee`` names the package without ``api.ee``.
            yield from (f"{base}.{alias.name}" for alias in node.names)


def test_core_does_not_import_private_packages():
    offenders = []
    for path in API_ROOT.rglob("*.py"):
        if any(root in path.parents for root in EXEMPT) or "venv" in path.parts:
            continue
        tree = ast.parse(path.read_text(), filename=str(path))
        if any(
            name == package or name.startswith(package + ".")
            for name in _imports(
                tree, ".".join(("api", *path.relative_to(API_ROOT).parent.parts))
            )
            for package in PRIVATE_PACKAGES
        ):
            offenders.append(str(path.relative_to(API_ROOT)))
    assert not offenders, (
        "These files import private packages directly. Register what they need through "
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
    assert registry.contacts is None
    assert registry.outbound_policy is None
    assert registry.worker_functions == []
    assert registry.cron_jobs == []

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


@pytest.mark.parametrize(
    "cloud, mode", [(False, "oss"), (False, "saas"), (True, "oss")]
)
def test_customer_builds_never_load_hosted_routes(monkeypatch, cloud, mode):
    from api import constants
    from api.services import enterprise as seam

    monkeypatch.setattr(seam, "_registry", seam.EnterpriseRegistry(cloud_build=cloud))
    monkeypatch.setattr(constants, "DEPLOYMENT_MODE", mode)
    load = Mock(side_effect=AssertionError("hosted code imported"))
    monkeypatch.setattr(seam.importlib, "import_module", load)
    assert seam.hosted_routers() == []
    assert seam.hosted_middleware() == []
    load.assert_not_called()


def test_hosted_build_requires_the_pinned_package(monkeypatch):
    from api import constants
    from api.services import enterprise as seam

    monkeypatch.setattr(seam, "_registry", seam.EnterpriseRegistry(cloud_build=True))
    monkeypatch.setattr(constants, "DEPLOYMENT_MODE", "saas")
    router = object()
    middleware = object()
    load = Mock(
        return_value=SimpleNamespace(
            routers=lambda: [router], middleware=lambda: [middleware]
        )
    )
    monkeypatch.setattr(seam.importlib, "import_module", load)
    assert seam.hosted_routers() == [router]
    assert seam.hosted_middleware() == [middleware]
    assert load.call_args_list == [call("dograh_cloud")] * 2
    load.side_effect = ModuleNotFoundError(name="dograh_cloud")
    with pytest.raises(ModuleNotFoundError):
        seam.hosted_routers()


def test_community_spec_omits_hosted_and_enterprise_routes(monkeypatch):
    from fastapi import FastAPI

    from scripts import dump_docs_openapi

    app = FastAPI()
    for module in ("api.routes.user", "api.ee.example", "dograh_cloud.example"):

        def handler():
            return {}

        handler.__module__ = module
        app.get(f"/{module}")(handler)
    monkeypatch.setattr(dump_docs_openapi, "app", app)
    assert set(dump_docs_openapi.community_spec()["paths"]) == {"/api.routes.user"}


async def test_community_skips_contact_hooks_and_places_calls_without_a_policy(
    monkeypatch,
):
    from unittest.mock import AsyncMock

    from api.services import contacts
    from api.services import enterprise as seam
    from api.services.telephony.base import CallInitiationResult
    from api.services.telephony.outbound_call import OutboundAttempt

    monkeypatch.setattr(seam, "_registry", seam.EnterpriseRegistry())
    access = AsyncMock(
        side_effect=AssertionError("No contact licence lookup in Community")
    )
    monkeypatch.setattr(contacts, "has_feature", access)
    phone = "+12025550143"
    assert await contacts.contact_directory(1) is None
    assert await contacts.inbound_lead_context(1, 2, phone) == {}
    access.assert_not_awaited()
    provider = SimpleNamespace(
        initiate_call=AsyncMock(return_value=CallInitiationResult("id", "queued"))
    )
    await OutboundAttempt().place_interactive(
        AsyncMock(),
        provider,
        config_id=3,
        workflow_run_id=4,
        organization_id=1,
        to_number=phone,
    )
    provider.initiate_call.assert_awaited_once()


async def test_contact_lookup_is_optional_even_when_installed(monkeypatch):
    from unittest.mock import AsyncMock

    from api.services import contacts
    from api.services import enterprise as seam

    directory = SimpleNamespace(lookup=AsyncMock(side_effect=TimeoutError))
    monkeypatch.setattr(seam, "_registry", seam.EnterpriseRegistry(contacts=directory))
    access = AsyncMock(return_value=False)
    monkeypatch.setattr(contacts, "has_feature", access)
    assert await contacts.inbound_lead_context(1, 2, "+12025550143") == {}
    directory.lookup.assert_not_awaited()
    access.return_value = True
    assert await contacts.inbound_lead_context(1, 2, "+12025550143") == {}
    directory.lookup.assert_awaited_once_with(1, 2, "+12025550143")
    access.side_effect = TimeoutError
    assert await contacts.contact_directory(1) is None
