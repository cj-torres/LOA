"""Operator-run, unprivileged installation. Does not modify /opt, services, or Codex config."""

import argparse
from contextlib import ExitStack
import datetime
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import uuid


def parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--prefix", type=Path, default=Path.home() / ".local/share/loa-workspace"
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=Path.home() / ".config/loa-workspace/workspace.json",
    )
    parser.add_argument(
        "--state", type=Path, default=Path.home() / ".local/state/loa-workspace"
    )
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument(
        "--inference-socket",
        type=Path,
        help="Explicit ordinary-user inferenced public socket; preserves other family settings",
    )
    parser.add_argument("--root", action="append", default=[], metavar="ID=PATH")
    parser.add_argument("--runtime", action="append", default=[], metavar="ID=PATH")
    return parser


def configured_paths(values, option):
    paths = {}
    for value in values:
        identifier, _, path = value.partition("=")
        if not identifier or not path:
            raise ValueError(f"Use --{option} ID=PATH")
        paths[identifier] = str(Path(path).expanduser().resolve(strict=True))
    return paths


def install(args, *, stage_release=None):
    if os.geteuid() == 0:
        raise SystemExit(
            "Do not use sudo. Install this component as your ordinary user."
        )
    os.umask(0o077)
    source = Path(__file__).resolve().parents[1]

    data = None
    if args.config.exists():
        if args.root or args.runtime:
            raise SystemExit(
                "Existing config preserved. To change authority, edit the host configuration, then reconnect; existing history is preserved."
            )
    else:
        if not args.root:
            raise SystemExit(
                "Supply at least one --root ID=/canonical/project/directory"
            )
        roots = configured_paths(args.root, "root")
        data = workspace_example(args.python, source, next(iter(roots.values())), args.state)
        data["roots"] = {
            key: {"path": path, "writable": True} for key, path in roots.items()
        }
        data["runtimes"] = configured_paths(args.runtime, "runtime")
        for name, path in data["runtimes"].items():
            if (Path(path) / "bin/python").is_file():
                data["commands"].append("/runtimes/" + name + "/bin/python")
    socket = None
    if args.inference_socket:
        socket = args.inference_socket.expanduser().resolve(strict=True)
        if not stat.S_ISSOCK(socket.stat().st_mode):
            raise ValueError("The selected inferenced endpoint must be an existing Unix socket.")
    prefix = args.prefix.resolve()
    current = prefix / "current"
    if current.exists() and not current.is_symlink():
        raise ValueError(f"Expected a release symlink at {current}")
    prefix.mkdir(mode=0o700, parents=True, exist_ok=True)
    release = (
        prefix
        / "releases"
        / (
            "0.7.0-"
            + datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            + "-"
            + uuid.uuid4().hex[:8]
        )
    )
    with ExitStack() as cleanup:
        release.mkdir(mode=0o700, parents=True)
        cleanup.callback(shutil.rmtree, release)
        copy_workspace(source, release)
        if stage_release is not None:
            stage_release(release, args.python)
        configure_workspace(args, data, release)
        if socket is not None:
            configure_inference_socket(args.python, release, args.config, socket)
        candidate = prefix / ("current-" + uuid.uuid4().hex)
        candidate.symlink_to(release)
        try:
            os.replace(candidate, current)
        finally:
            candidate.unlink(missing_ok=True)
        cleanup.pop_all()

    return {
        "release": str(release),
        "config": str(args.config.resolve()),
        "command": args.python,
        "args": [
            "-I",
            str(current / "deploy/run_workspace.py"),
            "--config",
            str(args.config.resolve()),
            "--system-proxy",
        ],
    }


def copy_workspace(source, release):
    ignore = shutil.ignore_patterns("__pycache__", "README_FIRST.md")
    shutil.copytree(source / "loa", release / "loa", ignore=ignore)
    shutil.copytree(source / "docs", release / "docs", ignore=ignore)
    (release / "deploy").mkdir()
    for name in (
        "run_workspace.py",
        "run_family.py",
        "run_family_worker.py",
        "run_web_worker.py",
        "display_guard.py",
        "acquire_assets.py",
        "flatpak_transaction.py",
        "window_action.py",
        "document_family.py",
    ):
        shutil.copy2(source / "deploy" / name, release / "deploy" / name)
    for name in ("AGENTS.md", "pyproject.toml", "README.md"):
        shutil.copy2(source / name, release / name)


def configure_workspace(args, data, release):
    if data is None:
        verify_workspace(args.python, release, args.config)
    else:
        args.config.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        proposed = args.config.parent / (
            "workspace-candidate-" + uuid.uuid4().hex + ".json"
        )
        try:
            proposed.write_text(json.dumps(data, indent=2) + "\n")
            verify_workspace(args.python, release, proposed)
            os.link(proposed, args.config)
        finally:
            proposed.unlink(missing_ok=True)


def workspace_example(python, source, root, state):
    script = """\
import json
import sys
sys.path.insert(0, sys.argv[1])
from loa.workspace_policy import example
print(json.dumps(example(sys.argv[2], sys.argv[3])))
"""
    output = subprocess.check_output([python, "-IB", "-c", script, str(source), root, str(state)])
    return json.loads(output)


def verify_workspace(python, release, config):
    script = """\
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from loa.family.app import Family
from loa.family.semantic import semantic_root
has_semantic = semantic_root(Path(sys.argv[1])) is not None
app = Family(sys.argv[2])
try:
    assert len(app.catalog) == (163 if has_semantic else 149)
    assert ("loa_semantic_create_collection" in app.catalog) == has_semantic
    assert ("loa_semantic_search_passages" in app.catalog) == has_semantic
    assert {"loa_desktop_display_events", "loa_web_download", "loa_web_save"} <= app.catalog.keys()
finally:
    app.close()
"""
    subprocess.run([python, "-IB", "-c", script, str(release), str(config)], check=True)


def configure_inference_socket(python, release, config, socket):
    sidecar = config.with_name("family.json")
    if sidecar.exists() and (
        sidecar.stat().st_uid != os.getuid() or sidecar.stat().st_mode & 0o077
    ):
        raise SystemExit(
            "Existing family.json must have current-user ownership and mode 0600."
        )
    settings = json.loads(sidecar.read_text()) if sidecar.exists() else {}
    settings.setdefault("inference", {})["socket"] = str(socket)
    script = """\
from pathlib import Path
import sys
sys.path.insert(0, sys.argv[1])
from loa.family.common import atomic
atomic(Path(sys.argv[2]), sys.stdin.read())
"""
    subprocess.run(
        [python, "-IB", "-c", script, str(release), str(sidecar)],
        input=json.dumps(settings, indent=2) + "\n", text=True, check=True,
    )


def main():
    try:
        result = install(parser().parse_args())
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        raise SystemExit(f"LOA install: {exc}") from exc
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
