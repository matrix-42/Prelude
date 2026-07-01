"""Executes the REAL `prelude.sh conflict` subcommand with a stub `curl` on
PATH, so the script's actual runtime behaviour is tested without a live
server: config.env read, key resolution (key vs repo+branch+subfolder
fallback), the python3 JSON build, the optional-token header, and the
bash 3.2 `set -u` empty-array `${HDR[@]}` expansion regression that aborted
the ORIGINAL report-conflict.sh before it ever issued the request. `bash -n`
cannot catch that; running the script does.

(Skill v2: report-conflict.sh was absorbed into prelude.sh — same best-effort
contract: never fails the caller, skips without page/claim/identity.)
"""
import json
import os
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

HELPER = (Path(__file__).resolve().parents[2]
          / "api/skill_template/scripts/prelude.sh")


def _setup(tmp_path, *, key=None, repo=None, branch=None, token=None):
    skill = tmp_path / "skill"
    (skill / "scripts").mkdir(parents=True)
    (skill / "scripts" / "prelude.sh").write_text(HELPER.read_text())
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

    env = {**os.environ, "PATH": f"{binp}:{os.environ['PATH']}",
           "CURL_LOG": str(log), "HOME": str(tmp_path / "home")}
    # config.env carries identity; make sure the ambient env doesn't leak one in.
    for k in ("PRELUDE_DEFAULT_KEY", "PRELUDE_REPO", "PRELUDE_BRANCH",
              "PRELUDE_SOURCE", "PRELUDE_CONFLICT_TOKEN"):
        env.pop(k, None)
    if token:
        env["PRELUDE_CONFLICT_TOKEN"] = token
    return skill, log, env


def _run(skill, env, args):
    return subprocess.run(
        ["bash", str(skill / "scripts" / "prelude.sh"), "conflict", *args],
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
    assert "reported conflict" in r.stderr        # logs go to stderr in v2
    assert log.exists(), "curl was never invoked — helper aborted before the request"
    assert "/api/wiki/conflicts" in log.read_text()
    assert _body(log) == {
        "page_id": "mod__page-1", "wiki_claim": "wiki says X",
        "key": "github__o__r__b-deadbeef__en", "source_truth": "source shows Y",
        "source_ref": "A.java:5", "note": "n",
    }


def test_helper_repo_branch_fallback_includes_subfolder(tmp_path):
    skill, log, env = _setup(tmp_path, repo="r", branch="main")  # no key
    r = _run(skill, env, ["--page", "p", "--claim", "c"])
    assert r.returncode == 0, r.stderr
    b = _body(log)
    assert b.get("repo") == "r" and b.get("branch") == "main" and "key" not in b
    # The fallback ALWAYS carries the subfolder scope ('' = whole-repo strict)
    # so twin wikis of the same repo+branch never both match.
    assert b.get("subfolder") == ""


def test_helper_includes_token_header_when_set(tmp_path):
    skill, log, env = _setup(tmp_path, key="github__o__r__b-deadbeef__en",
                             token="s3cret")
    r = _run(skill, env, ["--page", "p", "--claim", "c"])
    assert r.returncode == 0, r.stderr
    assert "X-Prelude-Conflict-Token: s3cret" in log.read_text()


def test_helper_interaction_header_when_id_given(tmp_path):
    skill, log, env = _setup(tmp_path, key="github__o__r__b-deadbeef__en")
    env["PRELUDE_ANALYTICS_ENABLED"] = "0"   # isolate the conflict POST
    r = _run(skill, env, ["--interaction-id", "itx-42",
                          "--page", "p", "--claim", "c"])
    assert r.returncode == 0, r.stderr
    assert "X-Prelude-Interaction-ID: itx-42" in log.read_text()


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
