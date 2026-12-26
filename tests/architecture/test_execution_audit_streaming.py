"""Regression witnesses for bounded execution-audit aggregation."""

import ast
import json
import weakref
from pathlib import Path

from scripts.ci import execution_dependency_audit as audit


def test_scan_preserves_cross_file_evidence_and_releases_asts(monkeypatch, tmp_path):
    root = tmp_path
    monkeypatch.setattr(audit, "ROOT", root)
    a, b, invalid = (root / "services" / "test" / n for n in ("a.py", "b.py", "invalid.py"))
    a.parent.mkdir(parents=True)
    source = "def same(x):\n    y = x + 1\n    z = y * 2\n    return z + 12345\n"
    a.write_text(
        "from fastapi import FastAPI\napp = FastAPI()\n"
        "@app.get('/foo')\ndef foo():\n    return same(1)\n" + source,
        encoding="utf-8",
    )
    b.write_text(source.replace("same", "other") + "\nfoo()\n", encoding="utf-8")
    invalid.write_text("def broken(", encoding="utf-8")
    files = [a, b, invalid]
    monkeypatch.setattr(audit, "files", lambda: iter(files))

    old_parsed = {
        a: ast.parse(a.read_text(encoding="utf-8")),
        b: ast.parse(b.read_text(encoding="utf-8")),
    }
    defs, refs, routes, _, calls = audit.symbol_index(old_parsed)
    expected = (2, defs, refs, routes, calls, audit.duplicate_blocks(old_parsed))
    assert expected[-1]  # fixture really has cross-file duplicate function evidence
    assert refs["foo"] and refs["same"]

    parsed_refs = []
    real_parse = audit.parse

    def watched_parse(p: Path):
        assert all(ref() is None for ref in parsed_refs), "retained an earlier file AST"
        tree = real_parse(p)
        if tree is not None:
            parsed_refs.append(weakref.ref(tree))
        return tree

    monkeypatch.setattr(audit, "parse", watched_parse)
    assert audit._scan() == expected
    assert all(ref() is None for ref in parsed_refs)

    payload = audit.generate(tmp_path / "out")
    assert payload["summary"]["python_files_parsed"] == 2
    assert payload["duplicate_function_groups"] == expected[-1]
    assert (tmp_path / "out" / "execution_dependency_audit.json").read_text(encoding="utf-8") == (
        json.dumps(payload, indent=0, ensure_ascii=False, separators=(",", ":")) + "\n"
    )
