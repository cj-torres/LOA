"""Verify the semantic tools share the standalone CLI's configured index."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from loa.core import Denied
from loa.family.common import Failure
from loa.family.semantic import _worker_error, semantic_root
from loa.workspace_policy import WorkspacePolicy, example
from test_family import call, family, finish, good


SOURCE = Path(__file__).resolve().parents[2]


def test_engine_installed_in_the_mcp_environment_is_discovered(tmp_path, monkeypatch):
    site = tmp_path / "site-packages"
    package = site / "semantic_engine"
    package.mkdir(parents=True)
    (package / "__init__.py").touch()
    (package / "semantic_ingest.py").touch()
    monkeypatch.delitem(sys.modules, "semantic_engine", raising=False)
    monkeypatch.syspath_prepend(str(site))
    assert semantic_root(tmp_path / "mcp-only-release") == site


def test_qdrant_worker_failure_omits_operator_connection_details():
    output = {"timeout": False, "truncated": False, "exit_code": 1,
              "stderr": "semantic-engine: Qdrant connection refused at sensitive-endpoint"}
    with pytest.raises(Failure) as exc:
        _worker_error(output, documents=True)
    assert exc.value.code == "semantic_qdrant_unavailable"
    assert "sensitive-endpoint" not in str(exc.value.reply())


def test_semantic_tools_use_the_registered_index(family):
    app, root, config = family
    arguments = {"collection": "notes", "model": "qwen3-0.6b", "idempotency_key": "create-notes"}
    missing = finish(app, call(app, "semantic_create_collection", **arguments))
    assert missing["status"] == "needs_input"
    assert "register-db" in missing["handoff"]["user_action"]
    assert "register-qdrant" in missing["handoff"]["user_action"]
    retried = call(app, "semantic_create_collection", **arguments)
    assert retried["operation"]["id"] == missing["operation"]["id"]
    conflict = call(app, "semantic_rebind_collection", **arguments)
    assert conflict["status"] == "conflict"
    denied = call(app, "semantic_list_collections", config=str(root / "other.ini"))
    assert denied["error"]["code"] == "invalid_arguments"

    semantic_config = config.with_name("semantic.ini")
    docs = finish(app, call(app, "semantic_search_passages", location="project", query="notes"))
    assert docs["status"] == "needs_input"
    assert "register-qdrant" in docs["handoff"]["user_action"]
    index = root / "test.sqlite3"
    subprocess.run(
        [sys.executable, "-IB", "-c", """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from semantic_engine.semantic_ingest import main
from semantic_engine.semantic_store import SemanticStore
assert main(["--config", sys.argv[2], "register-db", sys.argv[3]]) == 0
profile = {"model_id": "fixture", "vector_space_id": "fixture-space", "dimension": 2}
with SemanticStore(Path(sys.argv[3])) as store:
    store.create_collection("--notes", "fixture", profile)
    store.upsert_item("--notes", "first", "A test note", [1, 0], profile, tags=["test"])
""", str(SOURCE), str(semantic_config), str(index)],
        capture_output=True, check=True, timeout=15,
    )

    listed, = good(app, "semantic_list_collections")["collections"]
    assert listed["name"] == "--notes" and listed["item_count"] == 1
    shown = good(app, "semantic_show_collection", collection="--notes")["collection"]
    assert shown == listed
    item, = good(app, "semantic_list_items", collection="--notes")["items"]
    assert item["id"] == "first" and item["text"] == "A test note"
    renamed = good(
        app, "semantic_rename_collection", collection="--notes", new_name="archive",
    )["collection"]
    assert renamed["name"] == "archive" and renamed["collection_id"] == listed["collection_id"]
    assert good(
        app, "semantic_delete_item", collection="archive", item_id="first",
    )["item"] == item
    assert good(app, "semantic_list_items", collection="archive")["items"] == []
    good(app, "semantic_delete_collection", collection="archive")
    assert good(app, "semantic_list_collections")["collections"] == []


def test_semantic_configuration_is_protected_inside_a_managed_root(tmp_path):
    config = tmp_path / "workspace.json"
    config.write_text(json.dumps(example(tmp_path, tmp_path / "state")))
    config.chmod(0o600)
    path = config.with_name("semantic.ini")
    path.touch(mode=0o600)
    policy = WorkspacePolicy(config)
    with pytest.raises(Denied) as denied:
        policy.target("project", "semantic.ini", write=True)
    assert denied.value.code == "CONTROL_PATH_DENIED"
    alias = tmp_path / "settings-copy.ini"
    os.link(path, alias)
    with pytest.raises(Denied):
        policy.target("project", alias, write=True)
    path.write_text("unreadable optional registration")
    unrelated = tmp_path / "ordinary.md"
    unrelated.touch()
    assert policy.target("project", unrelated) == unrelated


def test_document_workers_limit_ranking_and_retained_pages_to_current_visible_sources(family):
    app, root, config = family
    # A disposable release exercises the normal independent worker, replacing only the model.
    release = config.parent / "release"
    shutil.copytree(app.source / "loa", release / "loa", ignore=shutil.ignore_patterns("__pycache__"))
    (release / "deploy").mkdir()
    shutil.copy(app.source / "deploy/run_family_worker.py", release / "deploy")
    (release / "docs").symlink_to(app.source / "docs", target_is_directory=True)
    backend = release / "semantic"
    shutil.copytree(SOURCE / "semantic_engine", backend / "semantic_engine", ignore=shutil.ignore_patterns("__pycache__"))
    (backend / "semantic_engine/semantic_embedding.py").write_text("""
DEFAULT_MODEL = "test-model"
class EmbeddingClient:
    max_tokens = 384
    profile = {"model_id": DEFAULT_MODEL, "vector_space_id": "local", "dimension": 2}
    def __init__(self, **_): pass
    def __enter__(self): return self
    def __exit__(self, *_): pass
    def count_tokens(self, text): return len(text.split())
    def embed(self, texts, purpose): return [[1, 0] if 'target' in text else [0, 1] for text in texts]
""")
    app.source = release
    def cli(*args):
        subprocess.run([sys.executable, "-m", "semantic_engine.semantic_ingest", "--config",
                        str(config.with_name("semantic.ini")), *map(str, args)],
                       cwd=backend, capture_output=True, check=True, timeout=15)

    def search(**args):
        return finish(app, call(app, "semantic_search_passages", location="project", query="target", **args))

    cli("register-db", config.parent / "documents.sqlite3")
    # Standalone ingestion legitimately includes files which this MCP must never disclose.
    private = config.parent / "outside.md"
    secret = root / ".env"
    private.write_text("target outside")
    secret.write_text("target excluded")
    cli("ingest", private)
    cli("ingest", secret)
    inside = root / "report.md"
    inside.write_text("A scoped result with a citation.")
    request = {"location": "project", "path": inside.name, "tags": ["research"],
               "passage_tags": ["1=methods"], "idempotency_key": "report-v1"}
    reply = finish(app, call(app, "semantic_ingest_document", **request))
    assert reply["status"] == "ok", reply
    document = reply["data"]["document"]
    assert document["document_backend"] == "sqlite" and "database" not in document
    assert document["path"] == inside.name and document["location"] == "project"
    assert document["passages"] == [{"ordinal": 1, "locator": "body"}]
    assert call(app, "semantic_ingest_document", **request)["operation"]["id"] == reply["operation"]["id"]
    forbidden = finish(app, call(app, "semantic_ingest_document", location="project", path=str(private)))
    assert forbidden["status"] == "failed"
    blocked = finish(app, call(app, "semantic_ingest_document", location="project", path=".env"))
    assert blocked["status"] == "failed"

    for filters in ([], ["research", "methods"]):
        found = search(limit=1, tags=filters)
        assert found["status"] == "ok", found
        hit, = found["data"]["passages"]
        assert (hit["location"], hit["path"], hit["sha256"]) == ("project", inside.name, document["sha256"])
        assert (hit["ordinal"], hit["locator"], hit["text"]) == (1, "body", inside.read_text())

    nested = root / "chapters" / "chapter.md"
    nested.parent.mkdir()
    nested.write_text("A selected subfolder.")
    cli("ingest", nested)
    scoped = search(limit=1, folder="chapters")
    assert scoped["status"] == "ok", scoped
    assert [hit["path"] for hit in scoped["data"]["passages"]] == ["chapters/chapter.md"]
    assert search(folder="../")["status"] == "failed"
    nested.unlink()

    first_search = found["operation"]["id"]
    inside.write_text("A new revision has a different digest.")
    assert search()["data"]["passages"] == []
    assert call(app, "semantic_operation_get", operation_id=first_search)["status"] == "conflict"
    inside.unlink()
    inside.symlink_to(private)
    assert search()["data"]["passages"] == []
    inside.unlink()
    inside.write_text(("evidence " * 350 + "\n\n") * 14)
    assert finish(app, call(app, "semantic_ingest_document", location="project", path=inside.name))["status"] == "ok"
    paged = search(limit=14)
    assert paged["status"] == "ok" and paged["continuation"]
    operation_id = paged["operation"]["id"]
    result_id = paged["data"]["operation_id"]
    # The user later selects a hard link to the indexed file as a Qdrant credential.
    registration = config.with_name("semantic.ini")
    previous = registration.read_text()
    key = root / "access.txt"
    os.link(inside, key)
    registration.write_text(previous.rstrip() + "\nqdrant_api_key_file = project/access.txt\n")
    for name in (key.name, inside.name):
        denied = call(app, "files_read", location="project", paths=[name])
        assert "CONTROL_PATH_DENIED" in json.dumps(denied) and "evidence " not in json.dumps(denied)
    for retained in (operation_id, result_id):
        denied = call(app, "semantic_operation_get", operation_id=retained)
        assert denied["status"] == "conflict" and "evidence " not in json.dumps(denied)
    registration.write_text(previous)
    key.unlink()
    inside.unlink()
    for args in ({"operation_id": operation_id}, {"operation_id": result_id},
                 {"operation_id": result_id, "cursor": paged["continuation"]["cursor"]}):
        stale = call(app, "semantic_operation_get", **args)
        assert stale["status"] == "conflict" and "evidence " not in json.dumps(stale)


def test_managed_data_directory_is_private_to_engine(family):
    app, root, config = family
    managed = root / "my search data"
    managed.mkdir()
    payload = managed / "snapshot.txt"
    payload.write_text("private index contents")
    key = managed / "tls-key.pem"
    key.write_text("test-only-key")
    alias = root / "alias.txt"
    os.link(key, alias)
    config.with_name("semantic.ini").write_text(f"[semantic]\nqdrant_managed_data = {managed}\n")
    for path in (payload, alias):
        with pytest.raises(Denied):
            app.policy.target("project", path)
    separate = root / "other installation"
    separate.mkdir()
    (separate / "personal-qdrant.json").write_text("{}")
    with pytest.raises(Denied):
        app.policy.target("project", separate / "storage")


def test_ridulian_candidate_filter_and_retained_directory_authority(family, monkeypatch, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    import hashlib
    import socket
    import struct
    import tempfile

    app, root, config = family
    folder = root / "docs"
    folder.mkdir()
    source = folder / "manual.txt"
    source.write_text("walnut timber")
    excluded = folder / ".env"
    excluded.write_text("not for the workspace")
    digest = lambda path: hashlib.sha256(path.read_bytes()).hexdigest()
    stamp = {"folder_identity": f"{folder.stat().st_dev}:{folder.stat().st_ino}",
             "ancestor_levels": 1, "table_identity": f"{root.stat().st_dev}:{root.stat().st_ino}"}
    hit = {"path": str(source), "sha256": digest(source), "text": source.read_text(), "ordinal": 1,
           "locator": "body", "tags": [], "document_tags": [], "passage_tags": [], "score": 1.0,
           "directory_scope": stamp, "profile": {"model_id": "fixture", "vector_space_id": "v", "dimension": 2}}

    def fixture(listener):
        conn, _ = listener.accept()
        conn.settimeout(10)
        with conn, conn.makefile("rb") as stream:
            def read():
                length, = struct.unpack("!I", stream.read(4))
                return json.loads(stream.read(length))

            def write(message):
                data = json.dumps(message).encode()
                conn.sendall(struct.pack("!I", len(data)) + data)

            request = read()
            assert request["folder"] == str(folder) and request["filter_candidates"]
            assert request["limit"] == 1
            for candidate, allowed in ((excluded, False), (source, True)):
                write({"candidate": [str(candidate), digest(candidate)]})
                assert read() == {"allow": allowed}
            # Recheck even if the service sent an extra forbidden candidate.
            write({"result": [{**hit, "path": str(excluded), "sha256": digest(excluded),
                               "text": excluded.read_text()}, hit]})

    with tempfile.TemporaryDirectory() as run, socket.socket(socket.AF_UNIX) as sock, ThreadPoolExecutor(1) as pool:
        path = str(Path(run) / "index.sock")
        sock.bind(path)
        sock.listen()
        sock.settimeout(12)
        monkeypatch.setenv("RIDULIAN_INDEX_SOCKET", path)
        ready = pool.submit(fixture, sock)
        args = {"location": "project", "folder": "docs", "query": "walnut", "source": "directory", "limit": 1}
        response = finish(app, call(app, "semantic_search_passages", **args))
        ready.result()
    assert not config.with_name("semantic.ini").exists()
    assert response["status"] == "ok", response
    one, = response["data"]["passages"]
    assert one["path"] == "docs/manual.txt" and one["directory_scope"] == {**stamp, "folder": "docs"}
    retained = response["operation"]["id"]
    # Known paths are still readable through x-only directories, but Ridulian
    # requires directory listing permission for each directory in the bound table.
    folder.chmod(0o100)
    try:
        denied = call(app, "semantic_operation_get", operation_id=retained)
        assert denied["status"] == "conflict" and source.read_text() not in json.dumps(denied)
    finally:
        folder.chmod(0o700)
    assert call(app, "semantic_operation_get", operation_id=retained)["status"] == "ok"
    folder.rename(root / "former")
    folder.mkdir()
    source.write_text("walnut timber")
    assert call(app, "semantic_operation_get", operation_id=retained)["status"] == "conflict"
    tagged = finish(app, call(app, "semantic_search_passages", tags=["methods"], **args))
    assert tagged["error"]["code"] == "invalid_arguments"
