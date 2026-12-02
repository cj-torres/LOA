"""Public-contract, recovery and ordinary-user integration tests for the family."""

import asyncio
import importlib.util
import json
import os
from pathlib import Path
import select
import signal
import sqlite3
import subprocess
import sys
from textwrap import dedent
import time
import uuid
import zipfile
import pytest
from jsonschema import Draft202012Validator
from loa.family.app import Family, MODULES
from loa.family.common import Failure, CANCEL, run, digest, revision, process_identity
from loa.workspace_policy import example


@pytest.fixture
def family(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    cfg = tmp_path / "workspace.json"
    cfg.write_text(json.dumps(example(root, tmp_path / "state")))
    cfg.chmod(0o600)
    app = Family(cfg)
    yield app, root, cfg
    app.close()


def call(app, tool, **args):
    r = app.call("loa_" + tool, args)
    errors = list(
        Draft202012Validator(app.catalog["loa_" + tool]["outputSchema"]).iter_errors(r)
    )
    assert not errors, [(list(e.path), e.message) for e in errors]
    return r


def good(app, tool, **args):
    r = call(app, tool, **args)
    assert r["status"] in ("ok", "partial"), r
    return r["data"]


def finish(app, r, timeout=30):
    end = time.monotonic() + timeout
    while r["status"] == "running" and time.monotonic() < end:
        time.sleep(0.05)
        r = call(
            app,
            r["operation"]["owner"] + "_operation_get",
            operation_id=r["operation"]["id"],
        )
    assert r["status"] != "running", r
    return r


def ref(path):
    return {"location": "project", "path": path}


def key():
    return str(uuid.uuid4())


def test_optional_inference_components_use_configured_manager_and_durable_worker(family):
    app, root, cfg = family
    cli = root / "component-manager"
    cli.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "if 'bad-model' in sys.argv:\n"
        "    print(json.dumps({'error': {'code': 'NEEDS_ADAPTER', 'message': 'missing runtime'}})); sys.exit(1)\n"
        "print(json.dumps({'argv': sys.argv[1:]}))\n"
    )
    cli.chmod(0o700)
    settings = {"inference": {"components_cli": str(cli), "socket": "/test/inference.sock"}}
    sidecar = cfg.with_name("family.json")
    sidecar.write_text(json.dumps(settings))
    sidecar.chmod(0o600)
    app.settings = settings
    assert good(app, "inference_component_catalog")["catalog"] == {"argv": ["list"]}
    args = {"kind": "model", "id": "test-model", "device": "gpu", "idempotency_key": key()}
    reply = finish(app, call(app, "inference_component_install", **args))
    assert reply["status"] == "ok", reply
    assert reply["data"]["installation"]["argv"] == [
        "--socket", "/test/inference.sock", "install-model", "test-model", "--device", "gpu",
    ]
    again = call(app, "inference_component_install", **args)
    assert again["operation"]["id"] == reply["operation"]["id"]
    def install(**overrides):
        values = {"kind": "component", "id": "llama-cpp", "idempotency_key": key(), **overrides}
        return finish(app, call(app, "inference_component_install", **values))
    assert install()["data"]["installation"]["argv"] == ["install", "llama-cpp"]
    assert install(device="cpu")["data"]["installation"]["argv"] == ["install", "llama-cpp", "--device", "cpu"]
    assert install(id="--socket")["error"]["code"] == "invalid_arguments"
    failure = install(kind="model", id="bad-model")
    assert failure["status"] == "unavailable"
    assert failure["error"]["code"] == "NEEDS_ADAPTER"
    assert failure["error"]["message"] == "missing runtime"
    app.settings["inference"]["components_cli"] = str(root / "absent")
    assert call(app, "inference_component_catalog")["error"]["code"] == "component_manager_missing"


def test_discovery_complete_and_help_continuation(family):
    app, root, cfg = family
    assert len(app.catalog) == 163 and {
        t["owner"] for t in app.catalog.values()
    } == set(MODULES)
    seen = []
    r = call(app, "core_help")
    while True:
        seen.extend(x["name"] for x in r["data"]["entries"])
        if not r.get("continuation"):
            break
        r = call(app, "core_help", topic="cursor:" + r["continuation"]["cursor"])
    assert set(seen) == set(app.catalog)
    assert (
        call(app, "core_preferences_set", key="usage_enabled", value=False)["status"]
        == "ok"
    )
    assert good(app, "core_preferences_get")["values"]["usage_enabled"] is False
    assert "loa_semantic_create_collection" in app.catalog
    assert "semantic" not in good(app, "core_capabilities")["deferred"]


def test_session_readiness_uses_reachable_backends(family, monkeypatch):
    from loa.family import display_diagnostics

    app, _, _ = family
    monkeypatch.setenv("DISPLAY", ":91")
    monkeypatch.setenv("XDG_SESSION_TYPE", "x11")
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    def fake_run(argv, **kwargs):
        reachable = argv[0] == "busctl"
        return {"exit_code": 0 if reachable else 1, "timeout": False,
                "stderr": "" if reachable else "connection refused"}
    monkeypatch.setattr(display_diagnostics, "run", fake_run)
    modules = {m["name"]: m for m in good(app, "core_capabilities")["modules"]}
    desktop = modules["desktop"]["availability"]["session"]
    assert desktop["DISPLAY"] == ":91" and not desktop["display_layout_available"]
    assert not desktop["x11"]["reachable"] and not desktop["wayland"]["reachable"]
    assert desktop["user_bus"]["reachable"] and not desktop["user_manager"]["reachable"]
    assert modules["daemons"]["availability"]["session"]["user_bus"] == desktop["user_bus"]
    assert good(app, "desktop_snapshot", areas=["session"])["session"]["x11"] == desktop["x11"]


def test_monitor_history_reports_transitions_and_source_limits(family, tmp_path, monkeypatch):
    app, _, _ = family
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    xorg = tmp_path / "xorg"
    xorg.mkdir()
    (xorg / "Xorg.2.log.old").write_text(
        "[12.1] (--) NVIDIA(GPU-0): Lenovo monitor (DFP-0): connected\n"
        "[12.2] (--) NVIDIA(GPU-0): Lenovo monitor (DFP-0): connected\n"
        "[15.3] (--) NVIDIA(GPU-0): DFP-0: disconnected\n"
        "[16.4] (--) NVIDIA(GPU-0): Lenovo monitor (DFP-0): connected\n")
    args = dict(source="xorg", previous=True, display_number=2)
    rows = good(app, "desktop_display_events", **args)["entries"]
    assert [(r["state"], r["observation"]) for r in rows] == [
        ("connected", "initial"), ("disconnected", "transition"), ("connected", "transition")]
    assert [r["monotonic_seconds"] for r in rows] == [12.1, 15.3, 16.4]
    page = call(app, "desktop_display_events", **args, limit=1)
    assert page["status"] == "partial" and page["data"]["entries"] == rows[-1:]
    missing = call(app, "desktop_display_events", source="xorg", display_number=63)
    assert missing["status"] == "unavailable"


def test_monitor_journal_keeps_connector_records_and_orders_by_time(family, monkeypatch):
    from loa.family import display_diagnostics

    app, _, _ = family
    def fake_run(argv, **kwargs):
        assert argv[0] == "journalctl" and "-1" in argv
        lines = [json.dumps({"__REALTIME_TIMESTAMP": str(t), "MESSAGE": msg, "_COMM": "kernel"})
                 for t, msg in [(3, "card0-HDMI-A-1: status changed from connected to disconnected"),
                                (2, "USB connected"), (1, "card0-HDMI-A-1 connected"),
                                (4, "Output DisplayPort-0 is not connected"),
                                (5, "DisplayPort-0 status changed from connected to unknown")]]
        return {"timeout": False, "truncated": False, "exit_code": 0, "stderr": "",
                "stdout": "\n".join(lines)}
    monkeypatch.setattr(display_diagnostics, "run", fake_run)
    rows = good(app, "desktop_display_events", source="journal", previous=True)["entries"]
    assert [(r["connector"], r["state"]) for r in rows] == [
        ("card0-HDMI-A-1", "connected"), ("card0-HDMI-A-1", "disconnected"),
        ("DisplayPort-0", "disconnected")]


def test_selective_edit_occurrences_and_conflict_undo(family):
    app, root, _ = family
    p = root / "hello.txt"
    p.write_text("hello hello")
    old = revision(p)
    r = call(
        app,
        "files_edit",
        location="project",
        path="hello.txt",
        edits=[{"old_text": "hello", "new_text": "world"}],
    )
    assert r["status"] == "conflict" and p.read_text() == "hello hello"
    data = good(
        app,
        "files_edit",
        location="project",
        path="hello.txt",
        expected_revision=old,
        edits=[{"old_text": "hello", "new_text": "world", "expected_occurrences": 2}],
    )
    assert p.read_text() == "world world"
    good(app, "files_undo", undo_id=data["transaction_id"], idempotency_key=key())
    assert p.read_text() == "hello hello"
    assert (
        call(
            app,
            "files_edit",
            location="project",
            path="hello.txt",
            expected_revision="old",
            edits=[{"old_text": "hello", "new_text": "x", "expected_occurrences": 2}],
        )["status"]
        == "conflict"
    )


@pytest.mark.parametrize(
    "suffix,text,keypath,value,comment",
    [
        (
            ".jsonc",
            '{\n// keep\n"theme": "light", "other": ",}", "token": "private",\n}',
            ["theme"],
            "dark",
            "// keep",
        ),
        (
            ".yaml",
            "# keep\ntheme: light\ntoken: private\n",
            ["theme"],
            "dark",
            "# keep",
        ),
        (
            ".toml",
            '# keep\ntheme = "light"\ntoken = "private"\n',
            ["theme"],
            "dark",
            "# keep",
        ),
        (
            ".ini",
            "[ui]\n; keep\ntheme=light\ntoken=private\n",
            ["ui", "theme"],
            "dark",
            "; keep",
        ),
    ],
)
def test_config_preserves_unrelated_bytes(
    family, suffix, text, keypath, value, comment
):
    app, root, _ = family
    p = root / ("settings" + suffix)
    p.write_text(text)
    target = ref(p.name)
    observed = good(app, "files_config_get", target=target)
    assert "private" not in json.dumps(observed)
    change = good(
        app,
        "files_config_set",
        target=target,
        key=keypath,
        value=value,
        expected_revision=observed["revision"],
    )
    assert (
        comment in p.read_text()
        and "private" in p.read_text()
        and "dark" in p.read_text()
    )
    good(app, "files_undo", undo_id=change["transaction_id"], idempotency_key=key())
    assert p.read_text() == text


@pytest.mark.parametrize("name", ["a", "b", "c"])
def test_jsonc_reset_preserves_structure(family, name):
    from loa.family.settings import jsonc

    app, root, _ = family
    p = root / "settings.jsonc"
    p.write_text('{"a":1, "b":2, "c":3,}')
    good(app, "files_config_set", target=ref(p.name), key=[name], reset=True)
    expected = {"a": 1, "b": 2, "c": 3}
    del expected[name]
    assert json.loads(jsonc(p.read_text())) == expected


def test_binary_move_reconnect_replay_and_restore(family):
    app, root, cfg = family
    (root / "source").mkdir()
    payload = bytes(range(256)) * 4096
    (root / "source/a.bin").write_bytes(payload)
    args = dict(
        source=ref("source"),
        destination=ref("dest"),
        mode="move",
        idempotency_key=key(),
    )
    r = finish(app, call(app, "files_transfer", **args))
    assert r["status"] == "ok", r
    assert (
        not (root / "source").exists() and (root / "dest/a.bin").read_bytes() == payload
    )
    other = Family(cfg)
    try:
        assert (
            call(other, "files_transfer", **args)["operation"]["id"]
            == r["operation"]["id"]
        )
    finally:
        other.close()
    good(app, "files_restore", undo_id=r["data"]["undo_id"])
    assert (root / "source/a.bin").read_bytes() == payload
    assert not (root / "dest").exists()
    args["destination"] = ref("different")
    assert call(app, "files_transfer", **args)["status"] == "conflict"


def test_transfer_interruption_retains_recoverable_stage(family, monkeypatch):
    app, root, _ = family
    (root / "src").write_bytes(b"a" * 2500000)
    adapter = app.adapter("files")
    checks = 0

    def cancel():
        nonlocal checks
        checks += 1
        if checks == 3:
            raise Failure("cancelled", "Injected cancellation.", "cancelled")

    monkeypatch.setattr(app, "check_cancel", cancel)
    args = dict(
        source=ref("src"), destination=ref("dest"), mode="copy", idempotency_key=key()
    )
    app.operation_id = "test-recovery"
    with pytest.raises(Failure):
        adapter.transfer(args)
    app.operation_id = None
    assert (root / "src").exists() and not (root / "dest").exists()
    monkeypatch.setattr(app, "check_cancel", lambda: None)
    r = good(
        app,
        "files_recover",
        transaction_id="test-recovery",
        action="resume",
        idempotency_key=key(),
    )
    assert r["verified"] and (root / "dest").read_bytes() == (root / "src").read_bytes()


def test_archive_preflight_and_undo(family):
    app, root, _ = family
    with zipfile.ZipFile(root / "data.zip", "w") as z:
        z.writestr("good/a.txt", "hello")
        z.writestr("../escape", "bad")
    args = dict(
        archive=ref("data.zip"),
        destination=ref("."),
        members=["good/a.txt", "../escape"],
        idempotency_key=key(),
    )
    r = finish(app, call(app, "files_extract", **args))
    assert r["status"] == "failed", r
    assert not (root / "good").exists() and not (root.parent / "escape").exists()
    args.update(members=["good/a.txt"], idempotency_key=key())
    r = finish(app, call(app, "files_extract", **args))
    assert r["status"] == "ok", r
    assert (root / "good/a.txt").read_text() == "hello"
    good(app, "files_restore", undo_id=r["data"]["undo_id"])
    assert not (root / "good/a.txt").exists()


def test_sqlite_readonly_and_partial_reads(family):
    app, root, _ = family
    with sqlite3.connect(root / "db.sqlite") as db:
        db.execute("CREATE TABLE items(name)")
        db.execute("INSERT INTO items VALUES('hello')")
        db.commit()
    assert good(
        app, "files_query", target=ref("db.sqlite"), query="SELECT * FROM items"
    )["rows"] == [["hello"]]
    for sql in [
        "DELETE FROM items",
        "ATTACH DATABASE '/tmp/unwanted' AS other",
        "SELECT load_extension('bad')",
    ]:
        assert (
            call(app, "files_query", target=ref("db.sqlite"), query=sql)["status"]
            == "failed"
        )
    (root / "readme").write_text("ok\n")
    r = call(app, "files_read", location="project", paths=["readme", "missing"])
    assert r["status"] == "partial" and r["data"]["files"][0]["text"] == "ok\n"


@pytest.mark.parametrize("regex", [False, True])
def test_search_visits_unscanned_content_and_reconnects(family, regex):
    app, root, cfg = family
    (root / "large.txt").write_text(
        "".join("needle " + str(i) + "\n" for i in range(1001))
    )
    r = call(
        app,
        "search_find",
        locations=["project"],
        mode="text",
        query="need.e" if regex else "needle",
        regex=regex,
        limit=17,
        context=0,
    )
    lines = []
    other = Family(cfg)
    try:
        for _ in range(100):
            assert r["status"] in ("ok", "partial"), r
            lines.extend(m["line"] for m in r["data"]["matches"])
            if not r.get("continuation"):
                break
            r = call(
                other,
                "search_next",
                query_id=r["data"]["query_id"],
                cursor=r["continuation"]["cursor"],
                limit=17,
            )
        assert lines == list(range(1, 1002)) and r["data"]["coverage_complete"]
    finally:
        other.close()


def test_search_cancel_and_scope_change(family):
    app, root, _ = family
    (root / "data").write_text("hello\n" * 1000)
    r = call(
        app, "search_find", locations=["project"], mode="text", query="hello", limit=1
    )
    assert (
        call(app, "search_cancel", query_id=r["data"]["query_id"])["status"]
        == "cancelled"
    )
    follow = call(
        app,
        "search_next",
        query_id=r["data"]["query_id"],
        cursor=r["continuation"]["cursor"],
    )
    assert follow["status"] == "cancelled"


def test_subprocess_cancellation_kills_only_child(family):
    calls = 0

    def cancel():
        nonlocal calls
        calls += 1
        if calls >= 3:
            raise Failure("cancelled", "cancelled", "cancelled")

    token = CANCEL.set(cancel)
    start = time.monotonic()
    try:
        with pytest.raises(Failure, match="cancelled"):
            run(["/usr/bin/sleep", "30"], timeout=40)
    finally:
        CANCEL.reset(token)
    assert time.monotonic() - start < 2


def test_large_result_no_silent_loss(family):
    app, _, _ = family
    entry = {"text": "💡" * 30000}
    r = app.paginate("files", {"entries": [entry]}, 50)
    ident = r["data"]["entries"][0]["entry_result_id"]
    r = call(app, "files_operation_get", operation_id=ident)
    chunks = []
    while True:
        chunks.extend(x["json_text"] for x in r["data"]["entries"])
        if not r.get("continuation"):
            break
        r = call(
            app,
            "files_operation_get",
            operation_id=ident,
            cursor=r["continuation"]["cursor"],
        )
    assert json.loads("".join(chunks)) == entry


def test_storage_hardlink_accounting_and_nested_db_guard(family):
    app, root, _ = family
    (root / "a").write_bytes(b"a" * 16384)
    os.link(root / "a", root / "b")
    r = finish(app, call(app, "storage_usage", target=ref(".")))
    assert r["status"] == "ok", r
    assert (
        r["data"]["allocated_bytes"]
        < (root / "a").stat().st_blocks * 1024 + root.stat().st_blocks * 512
    )
    (root / "cache").mkdir()
    (root / "cache/active.sqlite").write_bytes(b"db")
    assert (
        call(app, "storage_cleanup_plan", targets=[ref("cache")])["status"]
        == "needs_input"
    )


def test_system_service_handoff_and_unknown_module(family):
    app, _, _ = family
    r = finish(
        app,
        call(
            app,
            "daemons_restart",
            daemon={"scope": "system", "unit": "ssh.service"},
            idempotency_key=key(),
        ),
    )
    assert r["status"] == "needs_input" and r["handoff"]["target"] == "ssh.service"


def test_real_stdio_module_selection_and_calls(family):
    async def exercise():
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        app, root, cfg = family
        (root / "hello").write_text("hello")
        launch = Path(__file__).resolve().parents[1] / "deploy/run_family.py"
        async with stdio_client(
            StdioServerParameters(
                command=sys.executable,
                args=["-I", str(launch), "--config", str(cfg), "--profile", "files"],
            )
        ) as (read, write):
            async with ClientSession(read, write) as client:
                await client.initialize()
                listed = (await client.list_tools()).tools
                assert len(listed) == 33 and all(
                    x.name.startswith(("loa_core_", "loa_files_", "loa_search_"))
                    for x in listed
                )
                r = await client.call_tool(
                    "loa_files_read", {"location": "project", "paths": ["hello"]}
                )
                assert r.structuredContent["data"]["files"][0]["text"] == "hello"

    asyncio.run(exercise())


def test_corrupt_optional_state_keeps_read_search_usable(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (root / "hello").write_text("hello")
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    (state / "family").mkdir()
    (state / "family/family.sqlite").write_bytes(b"corrupt database")
    cfg = tmp_path / "workspace.json"
    cfg.write_text(json.dumps(example(root, state)))
    cfg.chmod(0o600)
    app = Family(cfg)
    try:
        assert (
            good(app, "files_read", location="project", paths=["hello"])["files"][0][
                "text"
            ]
            == "hello"
        )
        assert good(
            app, "search_find", locations=["project"], query="hello", mode="text"
        )["matches"]
        assert (
            call(app, "files_create", location="project", path="new", kind="file")[
                "status"
            ]
            == "unavailable"
        )
        assert (
            not (root / "new").exists()
            and (state / "family/family.sqlite").read_bytes() == b"corrupt database"
        )
    finally:
        app.close()


def test_cross_volume_move_and_directory_modes(family, tmp_path):
    import tempfile

    app, root, cfg = family
    with tempfile.TemporaryDirectory(
        prefix="loa-cross-volume-", dir="/dev/shm"
    ) as mounted:
        if root.stat().st_dev == Path(mounted).stat().st_dev:
            pytest.skip("No second filesystem for cross-volume fixture.")
        app.close()
        conf = json.loads(cfg.read_text())
        conf["roots"]["other"] = {"path": mounted, "writable": True}
        cfg.write_text(json.dumps(conf))
        app = Family(cfg)
        # Fixture teardown still owns the old closed connection; close is idempotent.
        (root / "source").mkdir(mode=0o700)
        (root / "source/data").write_bytes(b"payload" * 100000)
        r = finish(
            app,
            call(
                app,
                "files_transfer",
                source=ref("source"),
                destination={"location": "other", "path": "dest"},
                mode="move",
                idempotency_key=key(),
            ),
        )
        assert r["status"] == "ok", r
        assert (Path(mounted) / "dest").stat().st_mode & 0o777 == 0o700
        good(app, "files_restore", undo_id=r["data"]["undo_id"])
        assert (root / "source/data").read_bytes() == b"payload" * 100000
        app.close()


def test_control_sidecar_and_journal_owner_are_protected(family):
    app, root, cfg = family
    payload = json.loads(cfg.read_text())
    payload["roots"]["project"]["path"] = str(cfg.parent)
    cfg.write_text(json.dumps(payload))
    sidecar = cfg.with_name("family.json")
    sidecar.write_text("{}")
    sidecar.chmod(0o600)
    with_app = Family(cfg)
    try:
        r = call(with_app, "files_read", location="project", paths=["family.json"])
        assert r["status"] != "ok" and "CONTROL_PATH_DENIED" in json.dumps(r)
        assert (
            call(with_app, "files_operation_get", operation_id="journal:foreign")[
                "status"
            ]
            == "conflict"
        )
    finally:
        with_app.close()


def test_core_snapshot_processes_measures_cpu_and_rss(family):
    app, _, _ = family
    allocation = 32 * 1024 * 1024
    workload = dedent(
        """
        import os
        import sys
        import time

        memory = bytearray(int(sys.argv[1]))
        for offset in range(0, len(memory), os.sysconf("SC_PAGE_SIZE")):
            memory[offset] = 1
        print("ready", flush=True)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            pass
        """
    )
    with subprocess.Popen(
        [sys.executable, "-c", workload, str(allocation)], stdout=subprocess.PIPE
    ) as worker:
        try:
            ready, _, _ = select.select([worker.stdout], [], [], 5)
            assert ready and worker.stdout.readline() == b"ready\n"
            snapshot = good(app, "core_snapshot", areas=["host", "processes"])
            assert snapshot["areas"]["host"]["status"] == "ok"
            processes = snapshot["areas"]["processes"]
            assert processes["status"] in ("ok", "partial"), processes
            sample = processes["data"]
            assert sample["sample_interval_seconds"] >= 0.9
            assert sample["returned_processes"] == len(sample["entries"]) <= 20
            row = next(
                (entry for entry in sample["entries"] if entry["pid"] == worker.pid),
                None,
            )
            assert row is not None, sample
            assert row["cpu_percent"] is not None and row["cpu_percent"] > 0
            assert row["rss_bytes"] >= allocation
        finally:
            worker.kill()
            worker.wait(timeout=5)

    after = good(app, "core_snapshot", areas=["processes"])["areas"]["processes"]
    assert after["status"] in ("ok", "partial"), after
    assert after["data"]["boot_id"] == sample["boot_id"]
    assert all(
        (entry["pid"], entry["start_time_ticks"]) != (row["pid"], row["start_time_ticks"])
        for entry in after["data"]["entries"]
    )


def test_core_snapshot_processes_distinguishes_reused_pids(family, monkeypatch, tmp_path):
    from loa.family import processes

    app, _, _ = family
    boot_id = tmp_path / "sys/kernel/random/boot_id"
    boot_id.parent.mkdir(parents=True)
    boot_id.write_text("test-boot\n")
    monkeypatch.setattr(processes, "PROCFS", tmp_path)
    monkeypatch.setattr(processes, "SAMPLE_SECONDS", 0)

    def row(pid, start, ticks):
        return {
            "pid": pid,
            "name": "worker",
            "state": "S",
            "user_cpu_ticks": ticks,
            "system_cpu_ticks": 0,
            "start_time_ticks": start,
            "rss_bytes": 4096,
        }

    first = {(10, 1): row(10, 1, 5), (20, 1): row(20, 1, 5), (30, 1): row(30, 1, 5)}
    second = {(10, 2): row(10, 2, 20), (20, 1): row(20, 1, 5)}
    scans = iter(((first, len(first), 0), (second, len(second), 0)))
    monkeypatch.setattr(processes, "_scan_processes", lambda _: next(scans))

    snapshot = good(app, "core_snapshot", areas=["processes"])
    entries = snapshot["areas"]["processes"]["data"]["entries"]
    assert {
        (entry["pid"], entry["start_time_ticks"]): entry["cpu_percent"]
        for entry in entries
    } == {(10, 2): None, (20, 1): 0}


def test_optional_backend_failure_and_preferences_reconnect(family, monkeypatch):
    app, root, cfg = family

    def offline(*args, **kwargs):
        raise Failure("offline", "Injected unavailable integration.", "unavailable")

    monkeypatch.setattr(app.adapter("desktop"), "call", offline)
    r = call(app, "core_snapshot", areas=["host", "desktop"])
    assert (
        r["status"] == "partial"
        and "host" in r["data"]["areas"]
        and "desktop" in r["data"]["unavailable"]
    )
    good(app, "core_preferences_set", key="result_limit", value=2)
    (root / "visible.txt").write_text("available without optional services")
    other = Family(cfg)
    try:
        assert good(other, "core_preferences_get")["values"]["result_limit"] == 2
        assert call(
            other, "search_find", locations=["project"], query="available", mode="text"
        )["status"] in (
            "ok",
            "partial",
        )
        assert "available without" in json.dumps(
            good(other, "files_read", location="project", paths=["visible.txt"])
        )
    finally:
        other.close()
