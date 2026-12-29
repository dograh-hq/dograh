"""The single seam between the open-source core and ``api.ee``.

Enterprise code lives under ``api/ee`` and is licensed separately. Core code
must not import it directly: it loads it here, once, and afterwards only sees
what the package registered (Cloud access or a licence provider, plus routers). When the
package is absent, as in an open-source-only build, nothing is registered and
every enterprise feature is simply off.
"""

from __future__ import annotations

import importlib
from collections.abc import Callable
from dataclasses import dataclass, field
from types import ModuleType
from typing import TYPE_CHECKING, Protocol

from fastapi import APIRouter
from loguru import logger

if TYPE_CHECKING:
    from pipecat.processors.frame_processor import FrameProcessor

    from api.services.entitlements import LicenseStatus
    from api.services.pipecat.audio_bridge import CallAudioBridge
    from api.services.pipecat.call_audio_buffer import CallAudioBufferProcessor
    from api.services.workflow.pipecat_engine import PipecatEngine

ENTERPRISE_PACKAGE = "api.ee"


class LicenseProvider(Protocol):
    async def status(self) -> LicenseStatus: ...


class CallObserver(Protocol):
    @property
    def input_gate(self) -> FrameProcessor: ...

    def start(
        self, workflow, workflow_run, feedback_observer
    ) -> Callable[[], None] | None: ...


@dataclass
class EnterpriseRegistry:
    license_provider: LicenseProvider | None = None
    routers: list[APIRouter] = field(default_factory=list)
    cloud_build: bool = False
    create_call_observer: (
        Callable[
            [CallAudioBridge, PipecatEngine, CallAudioBufferProcessor], CallObserver
        ]
        | None
    ) = None

    @property
    def installed(self) -> bool:
        return self.cloud_build or self.license_provider is not None

    def set_license_provider(self, provider: LicenseProvider) -> None:
        self.license_provider = provider

    def add_router(self, router: APIRouter) -> None:
        self.routers.append(router)


_registry: EnterpriseRegistry | None = None


def enterprise() -> EnterpriseRegistry:
    """Return the registry, loading ``api.ee`` the first time it is needed."""
    global _registry
    if _registry is not None:
        return _registry
    registry = EnterpriseRegistry()
    try:
        module = importlib.import_module(ENTERPRISE_PACKAGE)
    except ModuleNotFoundError as exc:
        # Only "the ee package itself is missing" means an open-source build.
        # A missing dependency *inside* ee is a real error and must surface.
        if exc.name != ENTERPRISE_PACKAGE:
            raise
        logger.info("Enterprise package not present; enterprise features are off")
    else:
        # A leftover ``api/ee`` directory with no ``__init__.py`` imports as an
        # empty namespace package. That is not the Enterprise package.
        if getattr(module, "__file__", None) is None:
            logger.info("Enterprise package not present; enterprise features are off")
        else:
            module.register(registry)
    _registry = registry
    return registry


def _hosted_package() -> ModuleType | None:
    """Only the stamped Cloud build mounts the pinned hosted package.

    A private checkout on disk or a deployment variable alone grants nothing.
    A missing or broken hosted package in a Cloud image is a startup error.
    """
    from api.constants import DEPLOYMENT_MODE

    if not enterprise().cloud_build or DEPLOYMENT_MODE != "saas":
        return None
    return importlib.import_module("dograh_cloud")


def hosted_routers() -> list[APIRouter]:
    package = _hosted_package()
    return package.routers() if package else []


def hosted_middleware() -> list[type]:
    package = _hosted_package()
    return package.middleware() if package else []
