"""Regression: analyze_callgraph must detect cross-package edges in plain
Java code, not just Spring-annotated services.

Bug history (user-reported, 2026-04-30): for nacos-cli (a Java CLI module
without Spring DI), `analyze_callgraph` returned 0 packages with
cross-references, so Round 3 (cross-module relations) was skipped for
all 14 pages. The pre-fix regex only matched `@Autowired`/`private final
...Service` patterns and packages whose path ended in `.entity/.dto/
.service`.

Fix: import-based detection layer. For any Java/Kotlin file, scan
`import a.b.c.SomeClass;` lines. If SomeClass is in our class_to_pkg
index AND lives in a different package, record a calls/called_by edge.
Framework-agnostic — works for Spring, plain Java, CLI tools alike.
"""
from __future__ import annotations

from pathlib import Path

import pytest


pytestmark = pytest.mark.unit


def _write(p: Path, body: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(body, encoding="utf-8")


def test_callgraph_detects_plain_import_cross_package(tmp_path):
    """No Spring annotations, no .entity/.dto/.service path conventions —
    just plain `import` lines. The fixed analyzer must still find edges."""
    from api.wiki_analysis import analyze_callgraph

    repo = tmp_path
    # Two packages, each with one class. PkgA's class imports PkgB's class.
    _write(repo / "pkga" / "Caller.java", """
package com.example.pkga;

import com.example.pkgb.Helper;

public class Caller {
    public void doWork() {
        Helper h = new Helper();
        h.run();
    }
}
""")
    _write(repo / "pkgb" / "Helper.java", """
package com.example.pkgb;

public class Helper {
    public void run() { /* ... */ }
}
""")

    packages_data = {
        "pkga": {
            "all_files": ["pkga/Caller.java"],
            "services": [], "controllers": [], "configs": [],
            "entities": [], "enums": [], "dtos": [],
        },
        "pkgb": {
            "all_files": ["pkgb/Helper.java"],
            "services": [], "controllers": [], "configs": [],
            "entities": [], "enums": [], "dtos": [],
        },
    }

    cg = analyze_callgraph(str(repo), packages_data)

    # Both packages should appear with the right edge direction.
    assert "pkga" in cg, f"pkga missing from callgraph: {cg}"
    assert "pkgb" in cg, f"pkgb missing from callgraph: {cg}"
    assert "pkgb" in cg["pkga"]["calls"], f"pkga should call pkgb: {cg['pkga']}"
    assert "pkga" in cg["pkgb"]["called_by"], f"pkgb should be called_by pkga: {cg['pkgb']}"


def test_callgraph_ignores_intra_package_imports(tmp_path):
    """Imports within the same package shouldn't produce self-edges."""
    from api.wiki_analysis import analyze_callgraph

    repo = tmp_path
    _write(repo / "pkg" / "A.java", """
package com.example.pkg;
import com.example.pkg.B;
public class A { B b; }
""")
    _write(repo / "pkg" / "B.java", """
package com.example.pkg;
public class B {}
""")
    packages_data = {
        "pkg": {
            "all_files": ["pkg/A.java", "pkg/B.java"],
            "services": [], "controllers": [], "configs": [],
            "entities": [], "enums": [], "dtos": [],
        },
    }
    cg = analyze_callgraph(str(repo), packages_data)
    # No cross-pkg edges → package omitted from result.
    assert cg == {}, f"unexpected self-edges: {cg}"


def test_callgraph_ignores_wildcard_imports(tmp_path):
    """`import com.foo.*` should not crash and should not add edges."""
    from api.wiki_analysis import analyze_callgraph

    repo = tmp_path
    _write(repo / "pkga" / "X.java", """
package com.example.pkga;
import com.example.pkgb.*;
public class X {}
""")
    _write(repo / "pkgb" / "Y.java", """
package com.example.pkgb;
public class Y {}
""")
    packages_data = {
        "pkga": {
            "all_files": ["pkga/X.java"],
            "services": [], "controllers": [], "configs": [],
            "entities": [], "enums": [], "dtos": [],
        },
        "pkgb": {
            "all_files": ["pkgb/Y.java"],
            "services": [], "controllers": [], "configs": [],
            "entities": [], "enums": [], "dtos": [],
        },
    }
    cg = analyze_callgraph(str(repo), packages_data)
    # No specific class imported → no edge.
    assert cg == {}


def test_callgraph_tags_shared_entities(tmp_path):
    """Imports of `*Entity` / `*Dto` classes should populate the
    shared_entities set on both endpoints — informs R3's prompt."""
    from api.wiki_analysis import analyze_callgraph

    repo = tmp_path
    _write(repo / "consumer" / "Reader.java", """
package com.example.consumer;
import com.example.shared.UserEntity;
public class Reader { UserEntity u; }
""")
    _write(repo / "shared" / "UserEntity.java", """
package com.example.shared;
public class UserEntity {}
""")
    packages_data = {
        "consumer": {
            "all_files": ["consumer/Reader.java"],
            "services": [], "controllers": [], "configs": [],
            "entities": [], "enums": [], "dtos": [],
        },
        "shared": {
            "all_files": ["shared/UserEntity.java"],
            "services": [], "controllers": [], "configs": [],
            "entities": [], "enums": [], "dtos": [],
        },
    }
    cg = analyze_callgraph(str(repo), packages_data)
    assert "UserEntity" in cg["consumer"]["shared_entities"]
    assert "UserEntity" in cg["shared"]["shared_entities"]
