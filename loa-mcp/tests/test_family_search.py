from pathlib import Path

import pytest

from test_family import call, family, finish, good


def remaining_pages(app, page):
    matches = list(page["matches"])
    while page["cursor"]:
        page = good(app, "search_next", query_id=page["query_id"], cursor=page["cursor"], limit=2)
        matches.extend(page["matches"])
    return matches, page


@pytest.mark.parametrize("mode", ["name", "metadata"])
def test_filename_regex_and_invalid_expression(family, mode):
    app, root, _ = family
    for name in ("README.md", "notes.MD", "readme.md.old", "two\nlines.md"):
        (root / name).touch()
    args = {"locations": ["project"], "mode": mode, "regex": True}
    query = r"^(readme|notes)[.]md$"
    insensitive = good(app, "search_find", **args, query=query, case_sensitive=False)
    assert sorted(Path(m["path"]).name for m in insensitive["matches"]) == ["README.md", "notes.MD"]
    assert good(app, "search_find", **args, query=query, case_sensitive=True)["matches"] == []
    newline = good(app, "search_find", **args, query=r"^two\nlines[.]md$")
    assert [Path(m["path"]).name for m in newline["matches"]] == ["two\nlines.md"]
    error = call(app, "search_find", **args, query="[")
    assert error["status"] == "failed" and error["error"]["code"] == "regex_failed"


def test_index_prioritizes_scoped_matches_and_live_scan_finds_changes(family):
    app, root, _ = family
    directory = root / "indexed"
    directory.mkdir()
    nested = directory / "nested"
    nested.mkdir()
    cached = nested / "cached.txt"
    cached.write_text("tiny")
    removed = nested / "gone.txt"
    removed.touch()
    generated = nested / "node_modules"
    generated.mkdir()
    (generated / "generated.txt").write_text("hidden")
    (root / "elsewhere.txt").touch()
    refresh = finish(app, call(app, "search_index_refresh", location="project", paths=["indexed"]))
    assert refresh["status"] == "ok", refresh
    removed.unlink()
    cached.write_text("now larger than eight bytes")
    (nested / "new.txt").write_text("created after refresh")
    args = {"locations": ["project"], "path": "indexed/nested", "mode": "metadata", "query": r"\.txt$",
            "regex": True, "filters": {"min_bytes": 8}}
    first = good(app, "search_find", **args, limit=1)
    assert first["index"]["project"]["generation"] == refresh["data"]["generation"]
    assert [m["path"] for m in first["matches"]] == [str(cached)]
    assert first["matches"][0]["size"] == cached.stat().st_size
    assert not first["coverage_complete"]
    hits, final = remaining_pages(app, first)
    assert [Path(m["path"]).name for m in hits] == ["cached.txt", "new.txt"]
    assert final["coverage_complete"]
    uncached = good(app, "search_find", **args, use_index=False)
    assert "index" not in uncached
    assert {m["path"] for m in uncached["matches"]} == {m["path"] for m in hits}
    assert "index" not in good(app, "search_find", locations=["project"], path="elsewhere.txt", mode="name")
    # Internal files_list also uses search and must keep its live depth limit.
    listing = good(app, "files_list", location="project", path="indexed", depth=1)
    assert {m["path"] for m in listing["entries"]} == {str(directory), str(nested)}


def test_index_revalidates_policy_and_handles_legacy_records(family):
    app, root, _ = family
    good_file = root / "allowed.log"
    good_file.touch()
    hidden = root / ".ssh"
    hidden.mkdir()
    denied_file = hidden / "denied.log"
    denied_file.touch()
    # Earlier releases stored an entry list and a generation without a scope hash.
    app.state.put("lexical_index:project", {"available": True, "generation": "old", "paths": ["."],
                                           "observed_at": "2026-01-01T00:00:00Z"})
    app.state.put("lexical_index_data:project", [{"path": str(p)} for p in (good_file, denied_file)])
    found = good(app, "search_find", locations=["project"], mode="name", query=".log", limit=1)
    hits, final = remaining_pages(app, found)
    assert [m["path"] for m in hits] == [str(good_file)]
    assert final["scan_complete"] and not final["coverage_complete"]


def test_index_continuation_respects_revoked_directory_listing(family):
    app, root, _ = family
    folder = root / "records"
    folder.mkdir()
    for name in ("a.log", "b.log"):
        (folder / name).touch()
    refresh = finish(app, call(app, "search_index_refresh", location="project"))
    assert refresh["status"] == "ok"
    first = good(app, "search_find", locations=["project"], mode="name", query=".log", limit=1)
    assert first["matches"][0]["source"] == "index"
    folder.chmod(0o100)
    try:
        hits, last = remaining_pages(app, first)
        assert hits == first["matches"]
        assert last["scan_complete"] and not last["coverage_complete"]
    finally:
        folder.chmod(0o700)


def test_refresh_between_index_pages_finishes_live(family, monkeypatch):
    from loa.family import search

    monkeypatch.setattr(search, "INDEX_PAGE_SIZE", 1)
    app, root, _ = family
    for name in ("a.log", "b.log"):
        (root / name).touch()
    refresh = finish(app, call(app, "search_index_refresh", location="project"))
    first = good(app, "search_find", locations=["project"], mode="name", query=".log", limit=1)
    assert first["matches"][0]["path"] == str(root / "a.log")
    (root / "b.log").rename(root / "z.log")
    second_generation = finish(app, call(app, "search_index_refresh", location="project"))
    assert refresh["data"]["generation"] != second_generation["data"]["generation"]
    hits, last = remaining_pages(app, first)
    assert [Path(m["path"]).name for m in hits] == ["a.log", "z.log"]
    assert last["coverage_complete"]
