"""Executes the REAL skill helper `report-conflict.sh` with a stub `curl` on
PATH, so the script's actual runtime behaviour is tested without a live server:
config.env read, key resolution (key vs repo+branch), the python3 JSON build,
the optional-token header, and — the regression that motivated this file — the
`set -u` empty-array `${HDR[@]}` expansion that aborted the helper on bash 3.2
BEFORE it ever issued the request. `bash -n` could not catch that; running the
script does.
"""
import json
import os
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

HELPER = Path(__file__).resolve().parents[2] / "api/skill_template/scripts/report-conflict.sh"


def _setup(tmp_path, *, key=None, repo=None, branch=None, token=None):
    skill = tmp_path / "skill"
    (skill / "scripts").mkdir(parents=True)
    (skill / "scripts" / "report-conflict.sh").write_text(HELPER.read_text())
    cfg = ["PRELUDE_SOURCE=http://localhost:9999"]
    if key:
        cfg.append(f"PRELUDE_DEFAULT_KEY={key}")
    if repo:
        cfg.append(f"PRELUDE_REPO={repo}")
    if branch:
        cfg.append(f"PRELUDE_BRANCH={branch}")
    cfg.append("export PRELUDE_SOURCE PRELUDE_DEFAULT_KEY PRELUDE_REPO PRELUDE_BRANCH")
    (skill / "config.env").write_text("\n".join(cfg) + "\n")

    binp = tmp_path / "bin"
    binp.mkdir()
    log = tmp_path / "curl.log"
    # Stub curl: record argv (one per line) and emit an http_code on stdout,
    # mimicking `-o /dev/null -w '%{http_code}'`.
    (binp / "curl").write_text(
        '#!/usr/bin/env bash\nprintf "%s\\n" "$@" >> "$CURL_LOG"\necho 200\n')
    os.chmod(binp / "curl", 0o755)

    env = {**os.environ, "PATH": f"{binp}:{os.environ['PATH']}", "CURL_LOG": str(log)}
    # config.env carries identity; make sure the ambient env doesn't leak one in.
    for k in ("PRELUDE_DEFAULT_KEY", "PRELUDE_REPO", "PRELUDE_BRANCH",
              "PRELUDE_SOURCE", "PRELUDE_CONFLICT_TOKEN"):
        env.pop(k, None)
    if token:
        env["PRELUDE_CONFLICT_TOKEN"] = token
    return skill, log, env


def _run(skill, env, args):
    return subprocess.run(
        ["bash", str(skill / "scripts" / "report-conflict.sh"), *args],
        capture_output=True, text=True, env=env)


def _body(log: Path) -> dict:
    lines = log.read_text().splitlines()
    return json.loads(lines[lines.index("--data") + 1])


def test_helper_actually_issues_request_no_token(tmp_path):
    """Regression: with NO token the HDR array is empty; under `set -u` the
    helper must still reach curl (not abort on `${HDR[@]}`)."""
    skill, log, env = _setup(tmp_path, key="github__o__r__b-deadbeef__en")
    r = _run(skill, env, ["--page", "mod__page-1", "--claim", "wiki says X",
                          "--source-truth", "source shows Y",
                          "--source-ref", "A.java:5", "--note", "n"])
    assert r.returncode == 0, r.stderr
    assert "reported conflict" in r.stdout
    assert log.exists(), "curl was never invoked — helper aborted before the request"
    assert "/api/wiki/conflicts" in log.read_text()
    assert _body(log) == {
        "page_id": "mod__page-1", "wiki_claim": "wiki says X",
        "key": "github__o__r__b-deadbeef__en", "source_truth": "source shows Y",
        "source_ref": "A.java:5", "note": "n",
    }


def test_helper_repo_branch_fallback(tmp_path):
    skill, log, env = _setup(tmp_path, repo="r", branch="main")  # no key
    r = _run(skill, env, ["--page", "p", "--claim", "c"])
    assert r.returncode == 0, r.stderr
    b = _body(log)
    assert b.get("repo") == "r" and b.get("branch") == "main" and "key" not in b


def test_helper_includes_token_header_when_set(tmp_path):
    skill, log, env = _setup(tmp_path, key="github__o__r__b-deadbeef__en",
                             token="s3cret")
    r = _run(skill, env, ["--page", "p", "--claim", "c"])
    assert r.returncode == 0, r.stderr
    assert "X-Prelude-Conflict-Token: s3cret" in log.read_text()


def test_helper_skips_without_page_or_claim(tmp_path):
    skill, log, env = _setup(tmp_path, key="github__o__r__b-deadbeef__en")
    r = _run(skill, env, ["--claim", "c"])  # missing --page
    assert r.returncode == 0  # best-effort: never fails the caller
    assert not log.exists()    # and never issues a request


def test_helper_skips_without_any_identity(tmp_path):
    skill, log, env = _setup(tmp_path)  # no key, no repo/branch
    r = _run(skill, env, ["--page", "p", "--claim", "c"])
    assert r.returncode == 0
    assert not log.exists()
