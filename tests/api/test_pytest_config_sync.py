"""Guard: the two pytest configs must stay equivalent (test-arch Phase 3 P2).

pytest's ``testpaths`` is only honoured when the working directory equals the
rootdir, and the gate runs from ``api/`` while ad-hoc runs happen from the repo
root — so the config must exist in BOTH ``pytest.ini`` (root) and
``api/pyproject.toml`` (gate). This test fails collection-time-adjacent if they
ever drift, which is exactly the "one file edited without affecting the gate"
hazard the review flagged. Keep them equivalent instead of relying on memory.
"""
import configparser
import os
import re
import tomllib

import pytest

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_PYTEST_INI = os.path.join(_REPO_ROOT, "pytest.ini")
_API_PYPROJECT = os.path.join(_REPO_ROOT, "api", "pyproject.toml")


def _marker_names(entries):
    """Marker name from each 'name: description' entry (description may differ)."""
    return sorted(e.split(":", 1)[0].strip() for e in entries)


def _root_config():
    cp = configparser.ConfigParser()
    cp.read(_PYTEST_INI)
    sect = cp["pytest"]
    markers = [m for m in sect.get("markers", "").splitlines() if m.strip()]
    return {
        "asyncio_mode": sect.get("asyncio_mode", ""),
        "strict_markers": "--strict-markers" in sect.get("addopts", ""),
        "markers": _marker_names(markers),
    }


def _api_config():
    with open(_API_PYPROJECT, "rb") as fh:
        data = tomllib.load(fh)
    opts = data["tool"]["pytest"]["ini_options"]
    return {
        "asyncio_mode": opts.get("asyncio_mode", ""),
        "strict_markers": "--strict-markers" in opts.get("addopts", ""),
        "markers": _marker_names(opts.get("markers", [])),
    }


@pytest.mark.unit
def test_pytest_configs_are_equivalent():
    root, api = _root_config(), _api_config()
    assert root["markers"] == api["markers"], (
        "pytest.ini and api/pyproject.toml declare different markers — keep them "
        f"in sync.\n  root: {root['markers']}\n  api:  {api['markers']}"
    )
    assert root["asyncio_mode"] == api["asyncio_mode"], (
        "asyncio_mode differs between pytest.ini and api/pyproject.toml"
    )
    assert root["strict_markers"] and api["strict_markers"], (
        "both configs must enable --strict-markers so a marker typo fails "
        f"collection (root={root['strict_markers']}, api={api['strict_markers']})"
    )


@pytest.mark.unit
def test_api_pyproject_has_no_testpaths_drift():
    """testpaths must point both configs at the same tests/api tree."""
    cp = configparser.ConfigParser()
    cp.read(_PYTEST_INI)
    root_tp = cp["pytest"].get("testpaths", "").strip()
    with open(_API_PYPROJECT, "rb") as fh:
        api_tp = tomllib.load(fh)["tool"]["pytest"]["ini_options"].get("testpaths", [])
    # root "tests/api" (relative to repo root) == api "../tests/api" (relative to api/).
    root_abs = os.path.normpath(os.path.join(_REPO_ROOT, root_tp))
    api_abs = os.path.normpath(os.path.join(_REPO_ROOT, "api", api_tp[0]))
    assert root_abs == api_abs, (
        f"testpaths resolve to different dirs: root={root_abs} api={api_abs}"
    )
