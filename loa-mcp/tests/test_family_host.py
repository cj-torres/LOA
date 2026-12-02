"""Real host observations and disposable ordinary-user lifecycle checks."""

import json, os, socket, subprocess, sys, threading, time, uuid
from pathlib import Path
import pytest
from test_family import family, call, good, finish, ref, key
from loa.family.common import run


@pytest.mark.parametrize(
    "name,args",
    [
        ("core_snapshot", {}),
        ("apps_list", {"limit": 2}),
        ("daemons_list", {"limit": 2}),
        ("storage_volumes", {}),
        ("desktop_audio_get", {}),
        ("desktop_display_get", {}),
        ("desktop_windows", {"limit": 2}),
        ("network_snapshot", {}),
    ],
)
def test_host_observations(family, name, args):
    app, _, _ = family
    r = call(app, name, **args)
    assert r["status"] in ("ok", "partial"), r


def test_real_user_service_lifecycle_and_follow(family):
    app, _, _ = family
    unit = "loa-test-" + uuid.uuid4().hex + ".service"
    target = Path.home() / ".config/systemd/user" / unit
    daemon = {"scope": "user", "unit": unit}
    try:
        r = good(
            app,
            "daemons_unit_install",
            template_id="simple-user-service",
            parameters={
                "name": unit,
                "argv": ["/usr/bin/sleep", "120"],
                "restart": "no",
            },
            idempotency_key=key(),
        )
        assert r["verified"] and not r["started"] and not r["enabled"]
        started = finish(
            app, call(app, "daemons_start", daemon=daemon, idempotency_key=key())
        )
        assert started["status"] == "ok", started
        first = good(app, "daemons_inspect", daemon=daemon)
        reload = finish(
            app, call(app, "daemons_reload", daemon=daemon, idempotency_key=key())
        )
        assert (
            reload["status"] == "unavailable"
            and reload["error"]["code"] == "reload_unsupported"
        )
        assert (
            good(app, "daemons_inspect", daemon=daemon)["daemon"]["generation"]
            == first["daemon"]["generation"]
        )
        args = {
            "daemon": daemon,
            "mode": "immediate",
            "interruption_scope": [unit],
            "expected_generation": first["daemon"]["generation"],
            "idempotency_key": key(),
        }
        restarted = finish(app, call(app, "daemons_restart", **args))
        assert restarted["status"] == "ok", restarted
        assert (
            call(app, "daemons_restart", **args)["operation"]["id"]
            == restarted["operation"]["id"]
        )
        assert (
            good(app, "daemons_inspect", daemon=daemon)["daemon"]["generation"]
            == restarted["data"]["after"]["daemon"]["generation"]
        )
        log = call(app, "daemons_logs", daemon=daemon, follow=True)
        assert log["status"] == "running"
        assert (
            call(app, "daemons_operation_get", operation_id=log["operation"]["id"])[
                "status"
            ]
            == "running"
        )
        assert (
            call(app, "daemons_operation_cancel", operation_id=log["operation"]["id"])[
                "status"
            ]
            == "cancelled"
        )
        stopped = finish(
            app,
            call(
                app,
                "daemons_stop",
                daemon=daemon,
                mode="immediate",
                interruption_scope=[unit],
                idempotency_key=key(),
            ),
        )
        assert stopped["status"] == "ok", stopped
    finally:
        subprocess.run(
            ["systemctl", "--user", "--no-ask-password", "stop", unit],
            capture_output=True,
        )
        if target.exists():
            target.unlink()
        subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True)
        subprocess.run(
            ["systemctl", "--user", "reset-failed", unit], capture_output=True
        )


def test_audio_disposable_sink_volume_mute_undo(family):
    app, _, _ = family
    name = "loa_test_" + uuid.uuid4().hex
    module = run(["pactl", "load-module", "module-null-sink", "sink_name=" + name])[
        "stdout"
    ].strip()
    try:
        before = good(app, "desktop_audio_get")
        sink = next(n for n in before["nodes"] if n["identity"]["name"] == name)
        changed = good(
            app,
            "desktop_audio_set",
            target_id=sink["target_id"],
            changes={"volume_percent": 23, "mute": True},
        )
        assert changed["verified"] and changed["after"]["mute"]
        for undo in changed["undo_actions"]:
            assert app.call(undo["tool"], undo["arguments"])["status"] == "ok"
        actual = next(
            n
            for n in good(app, "desktop_audio_get")["nodes"]
            if n["target_id"] == sink["target_id"]
        )
        assert actual["mute"] == sink["mute"] and actual["volume"] == sink["volume"]
    finally:
        run(["pactl", "unload-module", module])


def test_display_guard_independent_timeout(family, tmp_path):
    app, _, cfg = family
    ident = key()
    marker = tmp_path / "reverted"
    script = tmp_path / "revert.py"
    script.write_text(
        "from pathlib import Path\nPath("
        + repr(str(marker))
        + ').write_text("reverted")\n'
    )
    app.state.put(
        "display:" + ident,
        {
            "state": "prepared",
            "expires": time.time() + 0.2,
            "revert_argv": ["/usr/bin/python3", str(script)],
        },
    )
    proc = subprocess.Popen(
        [
            sys.executable,
            "-I",
            str(app.source / "deploy/display_guard.py"),
            str(cfg),
            ident,
        ],
        start_new_session=True,
    )
    proc.wait(timeout=5)
    assert (
        marker.read_text() == "reverted"
        and app.state.get("display:" + ident)["state"] == "reverted"
    )


def test_network_http_failure_distinguished(family):
    app, _, _ = family
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]

    def server():
        with listener:
            c, _ = listener.accept()
            with c:
                c.recv(8192)
                c.sendall(
                    b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\n\r\n"
                )

    thread = threading.Thread(target=server)
    thread.start()
    try:
        data = good(app, "network_diagnose", target="http://127.0.0.1:" + str(port))
        assert any(r["check"] == "tcp" and r["ok"] for r in data["checks"])
        assert any(
            r["check"] == "http" and r["status_code"] == 503 and not r["ok"]
            for r in data["checks"]
        )
    finally:
        thread.join(timeout=3)


def test_real_inference_pinned_tensor_and_embedding(family):
    app, _, cfg = family
    endpoint = os.environ.get("INFERENCE_SOCKET") or f"/run/user/{os.getuid()}/inferenced-0.4/inference.sock"
    if not Path(endpoint).exists():
        pytest.skip("No configured inferenced 0.4 test endpoint.")
    sidecar = cfg.with_name("family.json")
    sidecar.write_text(
        json.dumps(
            {"inference": {"socket": endpoint, "acquisition_python": "/nonexistent"}}
        )
    )
    sidecar.chmod(0o600)
    app.settings = json.loads(sidecar.read_text())
    assert good(app, "inference_status")["visibility"].startswith("current caller")
    for model, input in [
        (
            "affine-demo",
            {"x": {"dtype": "float32", "shape": [1, 4], "values": [1, 2, 3, 4]}},
        ),
        (
            "minilm-local",
            {
                "items": [
                    {
                        "parts": [
                            {"type": "text", "text": "A small LOA integration test."}
                        ]
                    }
                ]
            },
        ),
    ]:
        description = good(app, "inference_describe", model=model)
        args = {
            "model": model,
            "input": input,
            "device": "cpu",
            "idempotency_key": key(),
        }
        r = finish(app, call(app, "inference_run", **args), timeout=45)
        assert r["status"] == "ok", r
        assert r["data"]["result"]["receipt"]["model_id"] == description["model_id"]
        assert (
            call(app, "inference_run", **args)["operation"]["id"]
            == r["operation"]["id"]
        )


def test_signed_flatpak_install_update_repair_remove(family, tmp_path, monkeypatch):
    app, _, _ = family
    fixture = tmp_path / "flatpak"
    suffix = uuid.uuid4().hex[:8]
    application = "org.loa.TestFixture" + suffix
    out = subprocess.run(
        [
            sys.executable,
            str(Path(__file__).with_name("create_flatpak_fixture.py")),
            str(fixture),
            suffix,
        ],
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert out.returncode == 0, out.stderr
    for k, v in json.loads((fixture / "environment.json").read_text()).items():
        monkeypatch.setenv(k, v)

    def operate(verb, **args):
        r = finish(app, call(app, "apps_" + verb, **args), timeout=45)
        assert r["status"] == "ok", r
        return r["data"]

    try:
        operate(
            "source_set",
            action="add",
            backend="flatpak",
            scope="user",
            source={
                "name": "fixture",
                "url": (fixture / "fixture.flatpakrepo").as_uri(),
            },
            idempotency_key=key(),
        )
        plan = operate(
            "package_plan",
            action="install",
            app_id=application,
            source_id="user:fixture",
        )
        assert len(plan["operations"]) == 2
        args = {
            "plan_id": plan["plan_id"],
            "expected_revision": plan["revision"],
            "idempotency_key": key(),
        }
        installed = operate("package_apply", **args)
        assert installed["verified"]
        assert operate("package_apply", **args) == installed
        (fixture / "app/files/.fixture").write_text("updated fixture v2")
        signer = (fixture / "signer").read_text()
        out = subprocess.run(
            [
                "flatpak",
                "build-export",
                "--files=files",
                "--gpg-sign=" + signer,
                "--gpg-homedir=" + str(fixture / "gpg"),
                str(fixture / "repo"),
                str(fixture / "app"),
                "stable",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert out.returncode == 0, out.stderr
        plan = operate("package_plan", action="update", app_id=application)
        updated = operate(
            "package_apply", plan_id=plan["plan_id"], idempotency_key=key()
        )
        assert updated["installed"]["commit"] != installed["installed"]["commit"]
        plan = operate("package_plan", action="repair", app_id=application)
        assert operate("package_apply", plan_id=plan["plan_id"], idempotency_key=key())[
            "verified"
        ]
        plan = operate("package_plan", action="remove", app_id=application)
        removed = operate(
            "package_apply", plan_id=plan["plan_id"], idempotency_key=key()
        )
        assert removed["installed"] is None and not removed["user_data_removed"]
        # Remove the test runtime before removing its source. No real user apps
        # or sources exist in this separate FLATPAK_USER_DIR.
        subprocess.run(
            [
                "flatpak",
                "uninstall",
                "--user",
                "--noninteractive",
                "--assumeyes",
                "org.loa.TestRuntime" + suffix,
            ],
            capture_output=True,
            check=True,
            timeout=30,
        )
        operate(
            "source_set",
            action="remove",
            backend="flatpak",
            scope="user",
            source={"name": "fixture"},
            idempotency_key=key(),
        )
        assert app.adapter("apps").sources() == []
    finally:
        subprocess.run(
            ["gpgconf", "--homedir", str(fixture / "gpg"), "--kill", "gpg-agent"],
            capture_output=True,
        )


def test_nested_xrandr_trial_reverts_after_mcp_disconnect(
    family, tmp_path, monkeypatch
):
    import asyncio, secrets
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    app, _, cfg = family
    number = next(
        i for i in range(91, 120) if not Path("/tmp/.X11-unix/X" + str(i)).exists()
    )
    display = ":" + str(number)
    auth = tmp_path / "xauthority"
    auth.touch(mode=0o600)
    subprocess.run(
        [
            "xauth",
            "-f",
            str(auth),
            "add",
            display,
            "MIT-MAGIC-COOKIE-1",
            secrets.token_hex(16),
        ],
        check=True,
        capture_output=True,
    )
    log = (tmp_path / "xephyr.log").open("wb")
    server = subprocess.Popen(
        [
            "Xephyr",
            display,
            "-screen",
            "800x600",
            "-noreset",
            "-nolisten",
            "tcp",
            "-auth",
            str(auth),
        ],
        stdout=log,
        stderr=log,
        start_new_session=True,
    )
    original_display = os.environ.get("DISPLAY")
    original_auth = os.environ.get("XAUTHORITY")
    try:
        for _ in range(60):
            if Path("/tmp/.X11-unix/X" + str(number)).exists():
                break
            if server.poll() is not None:
                raise AssertionError(
                    "Nested X server failed; see " + str(tmp_path / "xephyr.log")
                )
            time.sleep(0.05)
        monkeypatch.setenv("DISPLAY", display)
        monkeypatch.setenv("XAUTHORITY", str(auth))
        monkeypatch.setenv("XDG_SESSION_TYPE", "x11")
        before = good(app, "desktop_display_get")
        output = before["outputs"][0]
        mode = (
            "640x480"
            if "640x480" in output["modes"]
            else next(m for m in output["modes"] if m != output["mode"])
        )
        rate = output["modes"][mode][0]

        async def exercise():
            params = StdioServerParameters(
                command=sys.executable,
                args=[
                    "-I",
                    str(app.source / "deploy/run_family.py"),
                    "--config",
                    str(cfg),
                    "--module",
                    "desktop",
                ],
                env=dict(os.environ),
            )
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write) as client:
                    await client.initialize()
                    r = await client.call_tool(
                        "loa_desktop_display_apply",
                        {
                            "layout": {
                                "outputs": [
                                    {"id": output["id"], "mode": mode, "rate": rate}
                                ]
                            },
                            "expected_revision": before["revision"],
                            "revert_after_seconds": 10,
                        },
                    )
                    assert r.structuredContent["status"] == "ok", r.structuredContent
                    return r.structuredContent["data"]["change_id"]

        ident = asyncio.run(exercise())
        deadline = time.monotonic() + 13
        while time.monotonic() < deadline and app.state.get("display:" + ident)[
            "state"
        ] not in ("reverted", "revert_failed"):
            time.sleep(0.1)
        assert app.state.get("display:" + ident)["state"] == "reverted"
        assert good(app, "desktop_display_get")["outputs"][0]["mode"] == output["mode"]
    finally:
        server.terminate()
        server.wait(timeout=5)
        log.close()


def test_inference_acquisition_resumes_daemon_owned_offset(family, monkeypatch):
    from inference_client import API
    from inference_client.packages import Packages
    from loa.family.common import Failure

    app, root, cfg = family
    endpoint = os.environ.get("INFERENCE_SOCKET") or f"/run/user/{os.getuid()}/inferenced-0.4/inference.sock"
    if not Path(endpoint).exists():
        pytest.skip("No inferenced 0.4 endpoint for durable transfer test.")
    sidecar = cfg.with_name("family.json")
    sidecar.write_text(json.dumps({"inference": {"socket": endpoint}}))
    sidecar.chmod(0o600)
    app.settings = json.loads(sidecar.read_text())
    (root / "config.json").write_text(json.dumps({"model_type": "siglip2"}))
    (root / "model.safetensors").write_bytes(b"not-a-model-fixture" * 100000)
    plan = finish(
        app,
        call(
            app,
            "inference_package_plan",
            source={
                "provider": "local",
                "root": ref("."),
                "origin": {"reference": "loa-transfer-test", "revision": "fixture-1"},
            },
            settings={"task": "scoring"},
            targets=["cpu"],
        ),
    )
    assert plan["status"] == "ok", plan
    plan = plan["data"]
    original = Packages.upload
    seen = []
    source_id = None

    def interrupted(client, source, entry, path, key, progress=None):
        def callback(value):
            if progress:
                progress(value)
            if (
                entry["path"] == "model.safetensors"
                and value["completed_bytes"] >= 262144
            ):
                raise Failure(
                    "cancelled", "Injected transfer interruption.", "cancelled"
                )

        return original(client, source, entry, path, key, callback)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(Packages, "upload", interrupted)
            with pytest.raises(Failure, match="Injected transfer"):
                app.adapter("inference").prepare(
                    {"plan_id": plan["plan_id"], "idempotency_key": key()}, False
                )
        checkpoint = app.state.get("inference_acquisition:" + plan["plan_id"])
        source_id = checkpoint["source_set_id"]
        entry = next(
            f for f in plan["inventory"]["files"] if f["path"] == "model.safetensors"
        )
        with API(endpoint, control=True) as api:
            state = Packages(api).file_state(source_id, entry["file_id"])
            assert state["offset"] == 262144
        resumed = finish(
            app,
            call(
                app,
                "inference_package_acquire",
                plan_id=plan["plan_id"],
                idempotency_key=key(),
            ),
            timeout=45,
        )
        assert (
            resumed["status"] == "ok"
            and resumed["data"]["assets_ready"]
            and not resumed["data"]["preparation_started"]
        ), resumed
        with API(endpoint, control=True) as api:
            state = Packages(api).file_state(source_id, entry["file_id"])
            assert (
                state["state"] == "VERIFIED"
                and state["offset"] == entry["encoded_bytes"]
            )
    finally:
        if source_id:
            with API(endpoint, control=True) as api:
                api.call(
                    "sources.release",
                    {"source_set_id": source_id, "idempotency_key": key()},
                )


def test_real_inference_media_and_residency(family):
    from PIL import Image

    app, root, cfg = family
    endpoint = os.environ.get("INFERENCE_SOCKET") or f"/run/user/{os.getuid()}/inferenced-0.4/inference.sock"
    if not Path(endpoint).exists():
        pytest.skip("No configured inferenced 0.4 endpoint.")
    sidecar = cfg.with_name("family.json")
    sidecar.write_text(json.dumps({"inference": {"socket": endpoint}}))
    sidecar.chmod(0o600)
    app.settings = json.loads(sidecar.read_text())
    Image.new("RGB", (32, 32), "red").save(root / "image.png")
    r = finish(
        app,
        call(
            app,
            "inference_run",
            model="image-score",
            input={
                "query": {"parts": [{"type": "image", "file": ref("image.png")}]},
                "candidates": [{"parts": [{"type": "text", "text": "a red image"}]}],
            },
            device="cpu",
            idempotency_key=key(),
        ),
        timeout=45,
    )
    assert r["status"] == "ok", r
    acquired = finish(
        app,
        call(
            app,
            "inference_resident_set",
            model="minilm-local",
            resident=True,
            idempotency_key=key(),
        ),
        timeout=45,
    )
    assert acquired["status"] == "ok", acquired
    try:
        assert acquired["data"]["pin_id"]
    finally:
        released = finish(
            app,
            call(
                app,
                "inference_resident_set",
                model="minilm-local",
                resident=False,
                idempotency_key=key(),
            ),
        )
        assert released["status"] == "ok", released


def test_real_desktop_app_launch_reconnect_startup_and_config(family, monkeypatch):
    from loa.family.app import Family
    from loa.family.common import process_identity

    app, root, cfg = family
    data = cfg.parent / "xdg-data"
    config = cfg.parent / "xdg-config"
    monkeypatch.setenv("XDG_DATA_HOME", str(data))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config))
    desktop_id = "loa-fixture-" + uuid.uuid4().hex + ".desktop"
    entry = data / "applications" / desktop_id
    entry.parent.mkdir(parents=True)
    entry.write_text(
        "[Desktop Entry]\nType=Application\nName=LOA disposable launch fixture\nExec=/usr/bin/sleep 120\nTerminal=false\n"
    )
    (root / "application.jsonc").write_text(
        '{ // retain me\n"theme":"light","token":"private"\n}\n'
    )
    app.settings = {
        "applications": {
            desktop_id: {
                "target": ref("application.jsonc"),
                "precedence": "user fixture override",
                "restart_required": False,
            }
        }
    }
    app_id = next(
        v["app_id"]
        for v in good(app, "apps_list", query=desktop_id)["entries"]
        if v.get("desktop_id") == desktop_id
    )
    observed = good(app, "apps_describe", app_id=app_id)
    startup = good(
        app,
        "apps_startup_set",
        app_id=app_id,
        enabled=True,
        expected_revision=observed["startup"]["revision"],
        idempotency_key=key(),
    )
    assert startup["verified"] and not startup["launched_now"]
    assert good(app, "apps_describe", app_id=app_id)["startup"]["enabled"]
    observed = good(app, "apps_config_get", app_id=app_id)
    changed = good(
        app,
        "apps_config_set",
        app_id=app_id,
        key=["theme"],
        value="dark",
        expected_revision=observed["revision"],
        idempotency_key=key(),
    )
    assert (
        changed["precedence"] == "user fixture override"
        and changed["restart_required"] is False
    )
    assert (
        "retain me" in (root / "application.jsonc").read_text()
        and "private" in (root / "application.jsonc").read_text()
    )
    launched = finish(
        app,
        call(
            app,
            "apps_launch",
            app_id=app_id,
            lifetime="persistent",
            idempotency_key=key(),
        ),
    )
    assert launched["status"] == "ok" and launched["data"]["instances"], launched
    instance = next(
        v for v in launched["data"]["instances"] if v["executable"] == "/usr/bin/sleep"
    )
    other = Family(cfg)
    try:
        recovered = call(
            other, "apps_operation_get", operation_id=launched["operation"]["id"]
        )
        assert recovered["data"]["launcher_pid"] == launched["data"]["launcher_pid"]
        assert process_identity(instance["identity"]["pid"]) == instance["identity"]
        closed = call(
            other,
            "apps_close",
            instance_id=instance["instance_id"],
            mode="graceful",
            idempotency_key=key(),
        )
        assert closed["status"] == "ok" and closed["data"]["terminated"], closed
    finally:
        if process_identity(instance["identity"]["pid"]) == instance["identity"]:
            os.kill(instance["identity"]["pid"], 15)
        other.close()


def test_real_gsettings_roundtrip_in_private_backend(family, monkeypatch):
    app, root, cfg = family
    monkeypatch.setenv("GSETTINGS_BACKEND", "keyfile")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(cfg.parent / "isolated-gsettings"))
    k = "org.cinnamon.desktop.interface/enable-animations"
    before = good(app, "desktop_preferences_get", area="appearance", key=k)
    unrelated = good(
        app,
        "desktop_preferences_get",
        area="appearance",
        key="org.cinnamon.desktop.interface/gtk-theme",
    )
    changed = good(
        app,
        "desktop_preferences_set",
        area="appearance",
        key=k,
        value=not before["value"],
        expected_revision=before["revision"],
    )
    assert changed["verified"]
    assert (
        good(app, "desktop_preferences_get", area="appearance", key=k)["value"]
        is not before["value"]
    )
    good(app, "desktop_preferences_set", **changed["undo"]["arguments"])
    assert (
        good(app, "desktop_preferences_get", area="appearance", key=k)["value"]
        == before["value"]
    )
    assert (
        good(
            app,
            "desktop_preferences_get",
            area="appearance",
            key="org.cinnamon.desktop.interface/gtk-theme",
        )["value"]
        == unrelated["value"]
    )


def test_real_user_unit_maintenance_rollback(family):
    from loa.family.common import digest

    app, root, cfg = family
    unit = "loa-maintenance-" + uuid.uuid4().hex + ".service"
    daemon = {"scope": "user", "unit": unit}
    target = Path.home() / ".config/systemd/user" / unit
    try:
        original = good(
            app,
            "daemons_unit_install",
            template_id="simple-user-service",
            parameters={
                "name": unit,
                "argv": ["/usr/bin/sleep", "120"],
                "description": "original fixture",
            },
            idempotency_key=key(),
        )
        prepared = finish(
            app,
            call(
                app,
                "daemons_maintenance",
                daemon=daemon,
                action="prepare_upgrade",
                idempotency_key=key(),
            ),
        )
        assert prepared["status"] == "ok", prepared
        changed = good(
            app,
            "daemons_unit_install",
            template_id="simple-user-service",
            parameters={
                "name": unit,
                "argv": ["/usr/bin/sleep", "120"],
                "description": "changed fixture",
            },
            expected_revision=original["revision"],
            idempotency_key=key(),
        )
        assert "changed fixture" in target.read_text()
        reverted = finish(
            app,
            call(
                app,
                "daemons_maintenance",
                daemon=daemon,
                action="rollback",
                operation_id=prepared["data"]["plan_id"],
                idempotency_key=key(),
            ),
        )
        assert (
            reverted["status"] == "ok" and reverted["data"]["definition_restored"]
        ), reverted
        assert (
            target.read_text() == original["definition"]
            and not reverted["data"]["runtime_restarted"]
        )
    finally:
        if target.exists():
            target.unlink()
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)


def test_real_inference_stale_defaults_binding_cannot_publish(family):
    import copy

    app, root, cfg = family
    endpoint = os.environ.get("INFERENCE_SOCKET") or f"/run/user/{os.getuid()}/inferenced-0.4/inference.sock"
    if not Path(endpoint).exists():
        pytest.skip("No inferenced 0.4 endpoint.")
    settings = {"inference": {"socket": endpoint}}
    sidecar = cfg.with_name("family.json")
    sidecar.write_text(json.dumps(settings))
    sidecar.chmod(0o600)
    app.settings = settings
    before = good(app, "inference_describe", model="image-score")
    stale = copy.deepcopy(before["name_binding"])
    stale["defaults"]["service_class"] = (
        "background"
        if stale["defaults"].get("service_class") != "background"
        else "interactive"
    )
    r = finish(
        app,
        call(
            app,
            "inference_register",
            name="image-score",
            prepared_id="pkg_not_submitted",
            expected_binding=stale,
            defaults=before["name_binding"]["defaults"],
            idempotency_key=key(),
        ),
    )
    assert r["status"] == "conflict", r
    assert (
        good(app, "inference_describe", model="image-score")["name_binding"]
        == before["name_binding"]
    )
    r = call(
        app,
        "inference_run",
        model="image-score",
        input={},
        endpoint="/unauthorized/control.sock",
        idempotency_key=key(),
    )
    assert r["status"] == "failed" and r["error"]["code"] == "invalid_arguments"
