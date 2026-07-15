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
import shlex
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
    # testpaths in an .ini is whitespace/newline-separated; resolve each to an
    # absolute path relative to the config's dir (repo root).
    tp = [os.path.normpath(os.path.join(_REPO_ROOT, p))
          for p in sect.get("testpaths", "").split()]
    return {
        "asyncio_mode": sect.get("asyncio_mode", ""),
        "addopts": sorted(shlex.split(sect.get("addopts", ""))),
        "markers": _marker_names(markers),
        "testpaths": sorted(tp),
    }


def _api_config():
    with open(_API_PYPROJECT, "rb") as fh:
        data = tomllib.load(fh)
    opts = data["tool"]["pytest"]["ini_options"]
    raw_tp = opts.get("testpaths", [])
    assert isinstance(raw_tp, list) and raw_tp, (
        f"api/pyproject.toml testpaths must be a non-empty list, got {raw_tp!r}"
    )
    # Each entry is relative to api/pyproject.toml's dir (the api/ dir).
    tp = [os.path.normpath(os.path.join(_REPO_ROOT, "api", p)) for p in raw_tp]
    addopts = opts.get("addopts", "")
    return {
        "asyncio_mode": opts.get("asyncio_mode", ""),
        "addopts": sorted(shlex.split(addopts if isinstance(addopts, str)
                                      else " ".join(addopts))),
        "markers": _marker_names(opts.get("markers", [])),
        "testpaths": sorted(tp),
    }


@pytest.mark.unit
def test_pytest_configs_are_equivalent():
    """Every selection-/behaviour-affecting field must match between the two
    configs, so editing one without the other can't diverge the gate (api/) run
    from a root-dir run. Compares the FULL addopts token list and ALL testpaths,
    not just --strict-markers / the first path."""
    root, api = _root_config(), _api_config()
    assert root["markers"] == api["markers"], (
        "pytest.ini and api/pyproject.toml declare different markers — keep them "
        f"in sync.\n  root: {root['markers']}\n  api:  {api['markers']}"
    )
    assert root["asyncio_mode"] == api["asyncio_mode"], (
        "asyncio_mode differs between pytest.ini and api/pyproject.toml"
    )
    assert root["addopts"] == api["addopts"], (
        "addopts differ between the two configs — any behaviour-changing option "
        f"must be in BOTH.\n  root: {root['addopts']}\n  api:  {api['addopts']}"
    )
    assert "--strict-markers" in root["addopts"], (
        "both configs must enable --strict-markers so a marker typo fails collection"
    )
    assert root["testpaths"] == api["testpaths"], (
        "testpaths resolve to different dir sets — root-dir and api/ runs would "
        f"select different tests.\n  root: {root['testpaths']}\n  api:  {api['testpaths']}"
    )
