"""Wine contracts, recovery, real workers, and disposable native-Wine integration."""

import asyncio
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import uuid

import pytest
from jsonschema import Draft202012Validator

from loa.family.app import Family
from loa.family.common import digest
from loa.family.common import revision
from loa.family.wine import registry_sections, session_environment, rename_no_replace
from loa.workspace_policy import example


def call(app, verb, **args):
    name = "loa_wine_" + verb
    reply = app.call(name, args)
    Draft202012Validator(app.catalog[name]["outputSchema"]).validate(reply)
    return reply


def finish(app, reply, timeout=20):
    deadline = time.monotonic() + timeout
    while reply["status"] == "running" and time.monotonic() < deadline:
        time.sleep(.05)
        reply = call(app, "operation_get", operation_id=reply["operation"]["id"])
    assert reply["status"] != "running", reply
    return reply


def good(app, verb, **args):
    reply = finish(app, call(app, verb, **args))
    assert reply["status"] == "ok", reply
    return reply["data"]


def key():
    return str(uuid.uuid4())


def file_ref(path):
    return {"location": "project", "path": str(path)}


FAKE_WINE = r'''#!/usr/bin/python3
import sys,os,time,json,pathlib,signal
args=sys.argv[1:]
if args == ['--version']:
 print('wine-fixture-1'); sys.exit()
p=pathlib.Path(os.environ['WINEPREFIX']); p.mkdir(exist_ok=True,parents=True)
if args[0]=='wineboot':
 (p/'drive_c/windows/system32').mkdir(parents=True,exist_ok=True)
 (p/'dosdevices').mkdir(exist_ok=True)
 for name in ['user.reg','userdef.reg','system.reg']:
  (p/name).write_text('WINE REGISTRY Version 2\n#arch='+os.environ.get('WINEARCH','win64')+'\n')
 (p/'drive_c/windows/system32/cmd.exe').write_bytes(b'MZfixture')
 sys.exit()
if args[0]=='reg':
 db=p/'fixture-registry.json'; data=json.loads(db.read_text()) if db.exists() else {}
 action,k=args[1:3]; name=args[args.index('/v')+1] if '/v' in args else ''
 if action=='add': data[k+'|'+name]=args[args.index('/d')+1]
 elif action=='delete': data.pop(k+'|'+name,None)
 elif action=='query':
  print(data.get(k+'|'+name,'')); sys.exit(0 if k+'|'+name in data else 1)
 db.write_text(json.dumps(data)); sys.exit()
if '--sleep' in args:
 print('started',flush=True); time.sleep(30)
if '--exit' in args: sys.exit(int(args[args.index('--exit')+1]))
if '--write' in args: (p/'proof.txt').write_text(args[args.index('--write')+1])
print(json.dumps({'argv':args,'prefix':str(p),'server':os.environ.get('WINESERVER'),'renderer':os.environ.get('QSG_RHI_BACKEND')}),flush=True)
'''


@pytest.fixture
def wine(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    config = tmp_path / "workspace.json"
    config.write_text(json.dumps(example(root, tmp_path / "state")))
    config.chmod(0o600)
    sidecar = tmp_path / "family.json"
    sidecar.write_text(json.dumps({"wine": {"prefix_root": str(root / "prefixes")}}))
    sidecar.chmod(0o600)
    binary = root / "runner/bin/wine"
    binary.parent.mkdir(parents=True)
    binary.write_text(FAKE_WINE)
    binary.chmod(0o700)
    server = binary.with_name("wineserver")
    server.write_text("#!/bin/sh\nexit 0\n")
    server.chmod(0o700)
    app = Family(config, ["wine"])
    rid = good(app, "runner_register", executable=file_ref(binary), wineserver=file_ref(server), name="fixture", idempotency_key=key())["runner_id"]
    yield app, root, config, rid
    app.close()


def create(wine, name="test"):
    app, root, config, rid = wine
    return good(app, "prefix_create", name=name, runner_id=rid, idempotency_key=key())


def test_complete_contracts_and_narrow_discovery(wine):
    app, *_ = wine
    assert len(app.catalog) == 37
    for t in app.catalog.values():
        Draft202012Validator(t["inputSchema"]).validate(t["example"])
        assert t["owner"] in {"core", "wine"}
    caps = app.call("loa_core_capabilities", {})
    assert {m["name"] for m in caps["data"]["modules"]} == {"core", "wine"}
    assert call(app, "prefix_create", name="../escape", runner_id="anything", idempotency_key=key())["status"] == "failed"


def test_create_config_and_selected_runner_launch(wine):
    app, root, _, rid = wine
    r = create(wine)
    assert r["managed"] and Path(r["path"]).is_dir()
    inspect = good(app, "prefix_inspect", prefix_id=r["prefix_id"])
    assert inspect["architecture"] == "win64"
    settings = good(app, "config_get", prefix_id=r["prefix_id"])
    change = good(app, "config_set", prefix_id=r["prefix_id"], expected_revision=settings["revision"], changes={"renderer": "opengl"}, idempotency_key=key())
    assert change["values"]["renderer"] == "opengl"
    assert call(app, "config_set", prefix_id=r["prefix_id"], expected_revision=settings["revision"], changes={"renderer": "software"}, idempotency_key=key())["status"] == "conflict"
    executed = good(app, "launch", prefix_id=r["prefix_id"], executable="drive_c/windows/system32/cmd.exe", arguments=["--write", "literal $(false); `false`"], idempotency_key=key())
    assert Path(r["path"], "proof.txt").read_text() == "literal $(false); `false`"
    log = good(app, "logs", operation_id=executed["log_operation_id"], limit=4000)
    assert '"renderer": "opengl"' in log["text"]
    assert '"server":' in log["text"]


def test_no_prefix_boot_on_observation_and_external_owner(wine):
    app, root, _, rid = wine
    bottle = root / "bottles/Other"
    (bottle / "drive_c").mkdir(parents=True)
    (bottle / "system.reg").write_text("WINE REGISTRY Version 2\n#arch=win64\n")
    (bottle / "bottle.yml").write_text("Name: Other\n")
    app.settings["wine"]["discovery_paths"] = [str(bottle)]
    adapter = app.adapter("wine")
    adapter.settings["discovery_paths"] = [str(bottle)]
    before = sorted(str(p) for p in bottle.rglob("*"))
    found = good(app, "prefixes")
    r = next(r for r in found["entries"] if r["path"] == str(bottle))
    inspect = good(app, "prefix_inspect", prefix_id=r["prefix_id"])
    assert inspect["manager"] == "bottles" and not inspect["managed"]
    assert sorted(str(p) for p in bottle.rglob("*")) == before
    result = finish(app, call(app, "prefix_adopt", target=file_ref(bottle), runner_id=rid, idempotency_key=key()))
    assert result["status"] == "needs_input"
    assert call(app, "config_set", prefix_id=r["prefix_id"], changes={"renderer": "opengl"}, expected_revision=inspect["revision"], idempotency_key=key())["status"] == "needs_input"


def test_prefix_clone_external_links_remove_restore(wine):
    app, root, _, rid = wine
    original = create(wine)
    p = Path(original["path"])
    outside = root / "outside"
    outside.mkdir()
    (outside / "important.txt").write_text("preserve me")
    (p / "dosdevices/z:").symlink_to(outside)
    (p / "dosdevices/c:").symlink_to(p / "drive_c")
    (p / "drive_c/data.txt").write_text("original")
    clone = good(app, "prefix_clone", prefix_id=original["prefix_id"], name="clone", runner_id=rid, idempotency_key=key())
    cp = Path(clone["path"])
    assert os.readlink(cp / "dosdevices/z:") == str(outside)
    assert os.readlink(cp / "dosdevices/c:") == str(cp / "drive_c")
    (cp / "drive_c/data.txt").write_text("copy")
    assert (p / "drive_c/data.txt").read_text() == "original"
    snap = good(app, "prefix_inspect", prefix_id=clone["prefix_id"])
    removal = good(app, "prefix_remove", prefix_id=clone["prefix_id"], expected_revision=snap["revision"], idempotency_key=key())
    assert not cp.exists() and (outside / "important.txt").read_text() == "preserve me"
    cp.mkdir()
    conflict = finish(app, call(app, "prefix_restore", recovery_id=removal["recovery_id"], idempotency_key=key()))
    assert conflict["status"] == "conflict"
    cp.rmdir()
    restored = good(app, "prefix_restore", recovery_id=removal["recovery_id"], idempotency_key=key())
    assert restored["restored"] and (cp / "drive_c/data.txt").read_text() == "copy"


def test_atomic_publication_preserves_concurrent_empty_directory(tmp_path):
    source, destination = tmp_path / "source", tmp_path / "concurrent"
    source.mkdir()
    (source / "data").write_text("keep")
    destination.mkdir()
    from loa.family.common import Failure
    with pytest.raises(Failure) as failure:
        rename_no_replace(source, destination)
    assert failure.value.status == "conflict"
    assert source.is_dir() and destination.is_dir() and not list(destination.iterdir())
    assert (source / "data").read_text() == "keep"


def test_clone_rejects_concurrent_source_changes(wine, monkeypatch):
    app, root, _, rid = wine
    r = create(wine)
    p = Path(r["path"], "drive_c/data.txt")
    p.write_text("before")
    adapter = app.adapter("wine")
    copy = shutil.copytree
    def changed(*args, **kwargs):
        result = copy(*args, **kwargs)
        p.write_text("later user change")
        return result
    monkeypatch.setattr(shutil, "copytree", changed)
    reply = app.call("loa_wine_prefix_clone", {"prefix_id": r["prefix_id"], "name": "raced", "runner_id": rid, "idempotency_key": key()}, inline=True)
    assert reply["status"] == "conflict"
    assert not (root / "prefixes/raced").exists()
    assert p.read_text() == "later user change"


def test_install_plan_hash_and_at_most_once(wine):
    app, root, _, _ = wine
    r = create(wine)
    installer = root / "setup.exe"
    installer.write_bytes(b"MZinstaller")
    plan = good(app, "install_plan", prefix_id=r["prefix_id"], installer=file_ref(installer), kind="custom", arguments=["--write", "installed"])
    installer.write_bytes(b"MZchanged")
    failed = finish(app, call(app, "install_apply", plan_id=plan["plan_id"], expected_revision=plan["revision"], idempotency_key=key()))
    assert failed["status"] == "conflict" and not Path(r["path"], "proof.txt").exists()
    plan = good(app, "install_plan", prefix_id=r["prefix_id"], installer=file_ref(installer), kind="custom", arguments=["--write", "installed"])
    args = {"plan_id": plan["plan_id"], "expected_revision": plan["revision"], "idempotency_key": key()}
    first = finish(app, call(app, "install_apply", **args))
    assert first["status"] == "ok"
    again = finish(app, call(app, "install_apply", **args))
    assert again["operation"]["id"] == first["operation"]["id"]
    duplicate = finish(app, call(app, "install_apply", **{**args, "idempotency_key": key()}))
    assert duplicate["status"] == "conflict"
    assert Path(r["path"], "proof.txt").read_text() == "installed"


def test_worker_disconnect_logs_cancel_and_busy_prefix(wine):
    app, root, cfg, _ = wine
    r = create(wine)
    started = call(app, "launch", prefix_id=r["prefix_id"], executable="drive_c/windows/system32/cmd.exe", arguments=["--sleep"], idempotency_key=key())
    assert started["status"] == "running"
    ident = started["operation"]["id"]
    other = Family(cfg, ["wine"])
    try:
        log = good(other, "logs", operation_id=ident, limit=4000)
        assert "started" in log["text"]
        read = good(other, "prefix_inspect", prefix_id=r["prefix_id"])
        removal = finish(other, call(other, "prefix_remove", prefix_id=r["prefix_id"], expected_revision=read["revision"], idempotency_key=key()))
        assert removal["status"] == "conflict"
        stopped = finish(other, call(other, "operation_cancel", operation_id=ident))
        assert stopped["status"] == "cancelled"
        assert stopped["data"]["effects_may_remain"]
        assert Path(r["path"]).exists()
    finally:
        other.close()


def test_timeout_and_failure_preserve_logs(wine):
    app, *_ = wine
    r = create(wine)
    failed = finish(app, call(app, "launch", prefix_id=r["prefix_id"], executable="drive_c/windows/system32/cmd.exe", arguments=["--sleep"], timeout_seconds=1, idempotency_key=key()))
    assert failed["status"] == "failed" and failed["error"]["code"] == "wine_timeout"
    assert "started" in good(app, "logs", operation_id=failed["operation"]["id"], limit=4000)["text"]
    exited = finish(app, call(app, "launch", prefix_id=r["prefix_id"], executable="drive_c/windows/system32/cmd.exe", arguments=["--exit", "42"], idempotency_key=key()))
    assert exited["status"] == "partial" and exited["data"]["exit_code"] == 42


def test_registry_parser_redaction_validation_and_drives(wine):
    app, root, _, _ = wine
    r = create(wine)
    reg = Path(r["path"], "user.reg")
    reg.write_text('WINE REGISTRY Version 2\n[Software\\\\Example] 1\n"Theme"="dark"\n"Dpi"=dword:00000078\n"token"="private-value"\n')
    values = good(app, "registry_get", prefix_id=r["prefix_id"], key="HKCU\\Software\\Example")
    assert {v["name"]: v["value"] for v in values["entries"]} == {"Theme": "dark", "Dpi": 120, "token": "[REDACTED]"}
    invalid = finish(app, call(app, "registry_set", prefix_id=r["prefix_id"], key="HKCU\\Software\\Example", name="Dpi", type="REG_DWORD", value=-1, expected_revision=values["revision"], idempotency_key=key()))
    assert invalid["status"] == "failed"
    edited = good(app, "registry_set", prefix_id=r["prefix_id"], key="HKCU\\Software\\Example", name="Theme", type="REG_SZ", value="light", expected_revision=values["revision"], idempotency_key=key())
    assert edited["verified"]
    drive = good(app, "drives", prefix_id=r["prefix_id"])
    mapped = good(app, "drive_set", prefix_id=r["prefix_id"], letter="d", target=file_ref(root), expected_revision=drive["revision"], idempotency_key=key())
    assert os.readlink(Path(r["path"], "dosdevices/d:")) == str(root)
    assert call(app, "drive_set", prefix_id=r["prefix_id"], letter="c", target=None, expected_revision=mapped["revision"], idempotency_key=key())["status"] == "failed"


def test_registry_binary_continuation_is_not_silently_truncated(tmp_path):
    p = tmp_path / "user.reg"
    p.write_text('WINE REGISTRY Version 2\n[Software\\\\Test] 1\n"Data"=hex:aa,bb,\\\n  cc,dd\n')
    assert registry_sections(p)["Software\\Test"]["Data"]["raw"] == "hex:aa,bb,cc,dd"


def test_shortcut_quoting_and_changed_file_preservation(wine, monkeypatch):
    app, root, _, _ = wine
    r = create(wine)
    adapter = app.adapter("wine")
    adapter.data_home = root / "data space"
    args = {"prefix_id": r["prefix_id"], "name": "Test", "executable": "drive_c/windows/system32/cmd.exe", "arguments": ["--write", "literal $() ; `text`"], "idempotency_key": key()}
    # Synchronous mutation keeps this fixture's dedicated data_home override.
    reply = app.call("loa_wine_shortcut_create", args, inline=True)
    assert reply["status"] == "ok", reply
    shortcut = reply["data"]
    wrapper = Path(shortcut["wrapper"])
    subprocess.run([str(wrapper)], check=True)
    assert Path(r["path"], "proof.txt").read_text() == "literal $() ; `text`"
    p = Path(shortcut["path"])
    p.write_text(p.read_text() + "# user edit\n")
    removed = finish(app, call(app, "shortcut_remove", shortcut_id=shortcut["shortcut_id"], expected_revision=shortcut["revision"], idempotency_key=key()))
    assert removed["status"] == "conflict" and p.exists() and wrapper.exists()


def test_prefix_identity_swap_and_runner_revision(wine):
    app, root, _, rid = wine
    r = create(wine)
    path = Path(r["path"])
    path.rename(path.with_name("retained"))
    path.mkdir()
    assert call(app, "prefix_inspect", prefix_id=r["prefix_id"])["status"] == "conflict"
    (root / "runner/bin/wine").write_text(FAKE_WINE + "\n# changed\n")
    failed = finish(app, call(app, "prefix_create", name="new", runner_id=rid, idempotency_key=key()))
    assert failed["status"] == "conflict"


def test_partial_creation_remains_inspectable_and_recoverable(wine):
    app, root, _, _ = wine
    exe = root / "broken/bin/wine"
    exe.parent.mkdir(parents=True)
    exe.write_text("#!/bin/sh\nexit 19\n")
    exe.chmod(0o700)
    server = exe.with_name("wineserver")
    server.write_text("#!/bin/sh\nexit 0\n")
    server.chmod(0o700)
    rid = good(app, "runner_register", executable=file_ref(exe), wineserver=file_ref(server), name="broken", idempotency_key=key())["runner_id"]
    failed = finish(app, call(app, "prefix_create", name="incomplete", runner_id=rid, idempotency_key=key()))
    assert failed["status"] == "failed"
    prefixes = good(app, "prefixes")
    p = next(p for p in prefixes["entries"] if p["name"] == "incomplete")
    inspected = good(app, "prefix_inspect", prefix_id=p["prefix_id"])
    assert inspected["managed"] and inspected["initialization_state"] == "initializing"
    removed = good(app, "prefix_remove", prefix_id=p["prefix_id"], expected_revision=inspected["revision"], idempotency_key=key())
    history = good(app, "history", limit=200)
    assert any(e.get("recovery_id") == removed["recovery_id"] for e in history["entries"])


def test_removal_interruption_recovers_without_overwrite(wine, monkeypatch):
    app, root, _, _ = wine
    p = create(wine)
    original_put = app.state.put
    def interrupted(key, value):
        if key.startswith("wine:recovery:") and value.get("phase") == "removed":
            raise OSError("simulated crash after rename")
        return original_put(key, value)
    monkeypatch.setattr(app.state, "put", interrupted)
    reply = app.call("loa_wine_prefix_remove", {"prefix_id": p["prefix_id"], "expected_revision": p["revision"], "idempotency_key": key()}, inline=True)
    assert reply["status"] == "failed"
    monkeypatch.setattr(app.state, "put", original_put)
    history = good(app, "history", limit=200)
    recovery = next(e for e in history["entries"] if e.get("phase") == "prepared")
    assert not Path(p["path"]).exists()
    restored = good(app, "prefix_restore", recovery_id=recovery["recovery_id"], idempotency_key=key())
    assert restored["restored"] and Path(p["path"], "system.reg").exists()


def test_stop_selected_process_preserves_other_prefix(wine):
    app, root, _, _ = wine
    a, b = create(wine, "first"), create(wine, "second")
    one = call(app, "launch", prefix_id=a["prefix_id"], executable="drive_c/windows/system32/cmd.exe", arguments=["--sleep"], idempotency_key=key())
    two = call(app, "launch", prefix_id=b["prefix_id"], executable="drive_c/windows/system32/cmd.exe", arguments=["--sleep"], idempotency_key=key())
    try:
        processes = good(app, "processes", prefix_id=a["prefix_id"])
        assert len(processes["entries"]) == 1
        target = processes["entries"][0]
        good(app, "stop", prefix_id=a["prefix_id"], instance_id=target["instance_id"], mode="terminate", expected_revision=processes["revision"], idempotency_key=key())
        other = call(app, "operation_get", operation_id=two["operation"]["id"])
        assert other["status"] == "running"
        assert good(app, "processes", prefix_id=b["prefix_id"])["entries"]
    finally:
        finish(app, call(app, "operation_cancel", operation_id=one["operation"]["id"]))
        finish(app, call(app, "operation_cancel", operation_id=two["operation"]["id"]))


def test_foreign_log_handle_and_diagnosis_are_scoped(wine):
    app, root, _, _ = wine
    a, b = create(wine, "a"), create(wine, "b")
    launched = good(app, "launch", prefix_id=a["prefix_id"], executable="drive_c/windows/system32/cmd.exe", idempotency_key=key())
    assert call(app, "diagnose", prefix_id=b["prefix_id"], operation_id=launched["log_operation_id"])["status"] == "conflict"
    diagnosed = good(app, "diagnose", prefix_id=a["prefix_id"], operation_id=launched["log_operation_id"])
    assert not diagnosed["repairs_performed"]


def test_winetricks_requires_explicit_execution_mode(wine):
    app, *_ = wine
    p = create(wine)
    if not shutil.which("winetricks"):
        pytest.skip("Winetricks unavailable")
    reply = finish(app, call(app, "winetricks", prefix_id=p["prefix_id"], action="installed", verbs=["vcrun2022"], idempotency_key=key()))
    assert reply["status"] == "failed" and reply["error"]["code"] == "invalid_verbs"


def test_real_stdio_wine_profile(wine):
    _, _, cfg, _ = wine
    async def check():
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        script = Path(__file__).resolve().parents[1] / "deploy/run_family.py"
        async with stdio_client(StdioServerParameters(command=sys.executable, args=["-I", str(script), "--config", str(cfg), "--profile", "wine"])) as (read, write):
            async with ClientSession(read, write) as client:
                await client.initialize()
                tools = (await client.list_tools()).tools
                assert len(tools) == 37 and all(t.name.startswith(("loa_wine_", "loa_core_")) for t in tools)
                response = await client.call_tool("loa_wine_prefixes", {})
                assert not response.isError
    asyncio.run(check())


@pytest.mark.skipif(not shutil.which("wine"), reason="native Wine unavailable")
def test_native_wine_disposable_prefix_registry_install_and_launch(wine):
    app, root, _, _ = wine
    # Real Wine, private prefix; never modify the installed reMarkable environment.
    native = app.adapter("wine").runners()
    runner = next(r for r in native if r["executable"] == shutil.which("wine"))
    started = call(app, "prefix_create", name="native", runner_id=runner["runner_id"], idempotency_key=key())
    initialized = finish(app, started, timeout=100)
    assert initialized["status"] == "ok", initialized
    r = initialized["data"]
    env = {**os.environ, "WINEPREFIX": r["path"]}
    def stop():
        subprocess.run([runner["wineserver"], "-k"], env=env, timeout=15)
        subprocess.run([runner["wineserver"], "-w"], env=env, timeout=15)
    try:
        stop()
        reg = good(app, "registry_get", prefix_id=r["prefix_id"], key="HKCU\\Software\\LOAWineTest")
        reply = finish(app, call(app, "registry_set", prefix_id=r["prefix_id"], key="HKCU\\Software\\LOAWineTest", name="Text", value="Verified value", type="REG_SZ", expected_revision=reg["revision"], idempotency_key=key()), timeout=100)
        assert reply["status"] == "ok", reply
        stop()
        values = good(app, "registry_get", prefix_id=r["prefix_id"], key="HKCU\\Software\\LOAWineTest")
        assert any(e["value"] == "Verified value" for e in values["entries"])
        exe = Path(r["path"], "drive_c/windows/system32/cmd.exe")
        installer = root / "fixture-installer.exe"
        shutil.copy2(exe, installer)
        plan = good(app, "install_plan", prefix_id=r["prefix_id"], installer=file_ref(installer), kind="custom", arguments=["/c", "echo installed>C:\\installed.txt"])
        installed = finish(app, call(app, "install_apply", plan_id=plan["plan_id"], expected_revision=plan["revision"], idempotency_key=key()), timeout=100)
        assert installed["status"] == "ok", installed
        assert "installed" in Path(r["path"], "drive_c/installed.txt").read_text()
        stop()
        launched = finish(app, call(app, "launch", prefix_id=r["prefix_id"], executable="drive_c/windows/system32/cmd.exe", arguments=["/c", "echo launched>C:\\launched.txt"], idempotency_key=key()), timeout=100)
        assert launched["status"] == "ok", launched
        assert "launched" in Path(r["path"], "drive_c/launched.txt").read_text()
    finally:
        stop()
