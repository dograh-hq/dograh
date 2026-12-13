"""Every place that installs pipecat must ask for the same extras.

The list is copied into the production image, the devcontainer image, the
setup_requirements scripts and scripts/dev.py. When the copies drift, a dev
environment silently lacks a provider that production has (the devcontainer
once missed aws-nova-sonic).
"""

import importlib.util
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
INSTALL_SITES = [
    "api/Dockerfile",
    ".devcontainer/Dockerfile",
    "scripts/setup_requirements.sh",
    "scripts/setup_requirements.ps1",
]
EXTRAS = re.compile(r"pipecat\[([a-z0-9,_-]+)\]")


def _extras_in(path: str) -> set[frozenset[str]]:
    found = set()
    for line in (ROOT / path).read_text().splitlines():
        if line.lstrip().startswith("#"):
            continue  # comments mention single extras, e.g. pipecat[webrtc]
        found |= {frozenset(m.split(",")) for m in EXTRAS.findall(line)}
    assert found, f"no pipecat[...] install found in {path}"
    return found


def _dev_py_extras() -> frozenset[str]:
    spec = importlib.util.spec_from_file_location("dev_cli", ROOT / "scripts/dev.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return frozenset(module.PIPECAT_EXTRAS.split(","))


def test_pipecat_extras_match_everywhere():
    expected = _dev_py_extras()
    for path in INSTALL_SITES:
        for extras in _extras_in(path):
            assert extras == expected, (
                f"{path} installs a different pipecat extras list than scripts/dev.py: "
                f"missing {sorted(expected - extras)}, extra {sorted(extras - expected)}"
            )
