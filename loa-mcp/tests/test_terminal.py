"""Human terminal parity and exact consent using disposable resources."""

import json
import os
from pathlib import Path
import pty
import select
import subprocess
import sys
import time

from loa.server import SCHEMAS as PROTECTED_SCHEMAS
from loa.workspace_server import SCHEMAS as WORKSPACE_SCHEMAS
from test_family import family
from test_web import web


SOURCE = Path(__file__).resolve().parents[1]


def command(config, *arguments):
    return ["tools", "--config", str(config), *arguments]


def cli(config, *arguments, data=None):
    return subprocess.run(
        [sys.executable, "-B", "-m", "loa", *command(config, *arguments)],
        cwd=SOURCE,
        input=data,
        text=True,
        capture_output=True,
        start_new_session=True,
        timeout=15,
    )


def send_on_tty(config, arguments, respond):
    bootstrap = (
        "import fcntl, termios; fcntl.ioctl(0, termios.TIOCSCTTY, 0); "
        "from loa.cli import main; main()"
    )
    master, slave = pty.openpty()
    try:
        process = subprocess.Popen(
            [sys.executable, "-B", "-c", bootstrap, *command(config, "call", "loa_web_request_send", arguments)],
            cwd=SOURCE,
            stdin=slave,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
    finally:
        os.close(slave)
    try:
        prompt = b'Type "Send once" to approve.'
        review = b""
        deadline = time.monotonic() + 10
        while prompt not in review:
            ready, _, _ = select.select([master], [], [], max(0, deadline - time.monotonic()))
            assert ready, review.decode(errors="replace")
            review += os.read(master, 65536)
        os.write(master, respond(review))
        output, errors = process.communicate(timeout=10)
        assert process.returncode == 0, (output, errors)
        return json.loads(output)
    finally:
        if process.poll() is None:
            process.kill()
        process.wait()
        os.close(master)


def test_terminal_discovery_and_compatibility_dispatch(family):
    app, _, config = family
    listing = cli(config, "list")
    assert listing.returncode == 0, listing.stderr
    assert set(listing.stdout.splitlines()) == set(app.catalog) | set(WORKSPACE_SCHEMAS) | set(PROTECTED_SCHEMAS)
    assert cli(config, "list", "loa_web_").stdout.splitlines() == sorted(
        name for name in app.catalog if name.startswith("loa_web_")
    )

    detail = cli(config, "help", "loa_files_list")
    assert detail.returncode == 0, detail.stderr
    assert json.loads(detail.stdout) == app.catalog["loa_files_list"]
    capabilities = cli(config, "call", "workspace_capabilities", "--args-file", "-", data="{}")
    assert capabilities.returncode == 0, capabilities.stderr
    assert json.loads(capabilities.stdout)["ok"]

    handoff = cli(config, "call", "request_service_action", '{"unit":"example.service","action":"start"}')
    assert handoff.returncode == 1, handoff.stderr
    assert json.loads(handoff.stdout)["error"]["code"] == "USER_ACTION_REQUIRED"


def test_terminal_rejects_an_implicit_approval_on_the_tty(family):
    _, _, config = family
    planned = cli(config, "call", "loa_web_request_plan", json.dumps(
        {"url": "https://example.invalid/private", "method": "POST", "body_text": "test body"},
    ))
    assert planned.returncode == 0, planned.stderr
    prepared = json.loads(planned.stdout)["data"]
    arguments = json.dumps({
        "plan_id": prepared["plan_id"],
        "expected_revision": prepared["revision"],
        "idempotency_key": "terminal-decline-test",
    })
    result = send_on_tty(config, arguments, lambda review: b"y\n")
    assert result["status"] == "cancelled"
    assert result["data"]["state"] == "denied"
    assert not result["data"]["request_may_have_been_sent"]


def test_terminal_web_request_requires_explicit_tty_consent(web):
    config = web["cfg"]
    url = web["url"] + "/write?source=terminal-test"
    body = "exact test body"
    plan = cli(config, "call", "loa_web_request_plan", json.dumps(
        {"url": url, "method": "POST", "body_text": body},
    ))
    assert plan.returncode == 0, plan.stderr
    prepared = json.loads(plan.stdout)["data"]
    send = json.dumps({
        "plan_id": prepared["plan_id"],
        "expected_revision": prepared["revision"],
        "idempotency_key": "terminal-test-send",
    })

    pending = cli(config, "call", "loa_web_request_send", send)
    assert pending.returncode == 1, pending.stderr
    assert json.loads(pending.stdout)["status"] == "needs_input"
    assert web["requests"] == []

    def approve(review):
        assert url.encode() in review
        assert b'"method": "POST"' in review
        assert body.encode() in review
        assert prepared["revision"].encode() in review
        assert web["requests"] == []
        return b"Send once\n"

    submitted = send_on_tty(config, send, approve)
    assert web["arrived"].wait(8), submitted
    assert [(item["method"], item["path"], item["body"]) for item in web["requests"]] == [
        ("POST", "/write?source=terminal-test", body.encode()),
    ]
    continued = cli(config, "call", "loa_web_operation_get", json.dumps(
        {"operation_id": prepared["plan_id"]},
    ))
    assert continued.returncode == 0, continued.stderr
    assert json.loads(continued.stdout)["operation"]["id"] == prepared["plan_id"]
