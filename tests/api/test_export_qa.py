"""[NOW] /export/wiki — TEST_COVERAGE.md §3.7.

POST returns a downloadable file in markdown or json format.
"""
from __future__ import annotations

import json

import pytest

pytestmark = pytest.mark.api


PAGE_FIXTURE = {
    "id": "intro",
    "title": "Intro",
    "content": "# Intro\n\nWelcome to the wiki.",
    "filePaths": ["README.md"],
    "importance": "high",
    "relatedPages": ["arch"],
}


async def test_export_markdown_returns_attachment(client):
    resp = await client.post("/export/wiki", json={
        "repo_url": "https://github.com/alice/myrepo",
        "pages": [PAGE_FIXTURE],
        "format": "markdown",
    })
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/markdown")
    cd = resp.headers.get("content-disposition", "")
    assert "attachment" in cd
    assert ".md" in cd
    body = resp.text
    assert "# Intro" in body
    # Page anchor + title.
    assert "intro" in body
    assert "Intro" in body


async def test_export_json_returns_attachment(client):
    resp = await client.post("/export/wiki", json={
        "repo_url": "https://github.com/alice/myrepo",
        "pages": [PAGE_FIXTURE],
        "format": "json",
    })
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("application/json")
    body = json.loads(resp.text)
    assert body["metadata"]["repository"] == "https://github.com/alice/myrepo"
    assert body["metadata"]["page_count"] == 1
    assert body["pages"][0]["id"] == "intro"


async def test_export_invalid_format_returns_422(client):
    resp = await client.post("/export/wiki", json={
        "repo_url": "https://x",
        "pages": [PAGE_FIXTURE],
        "format": "csv",  # not allowed
    })
    assert resp.status_code == 422


async def test_export_missing_required_field_returns_422(client):
    resp = await client.post("/export/wiki", json={"format": "markdown"})
    assert resp.status_code == 422
