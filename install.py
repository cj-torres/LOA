#!/usr/bin/env python3
"""Install the LOA tools into a separate versioned release directory."""

import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys


SOURCE = Path(__file__).resolve().parent


def stage_components(release: Path, python: str, qdrant: Path | None = None) -> None:
    terminal = release / "loa-cli"
    shutil.copy2(SOURCE / terminal.name, terminal)
    recorder = release / "state-recorder"
    recorder.mkdir()
    for name in (
        "record.py", "install.sh", "loa-state-recorder.service", "README.md",
        "loa-state-recorder-settings", "settings_backend.py",
    ):
        shutil.copy2(SOURCE / "state-recorder" / name, recorder / name)
    source = SOURCE / "state-recorder"
    target_dir = Path(os.environ.get("CARGO_TARGET_DIR") or source / "target")
    subprocess.run([
        "cargo", "build", "--release", "--locked", "--manifest-path", source / "Cargo.toml",
        "--target-dir", target_dir,
    ], check=True)
    native = recorder / "loa-state-recorder"
    shutil.copy2(target_dir / "release" / native.name, native)
    subprocess.run([native, "--help"], stdout=subprocess.DEVNULL, check=True)
    target = release / "semantic"
    target.mkdir()
    semantic_launchers = ("semantic-engine", "loa-semantic")
    for name in semantic_launchers:
        shutil.copy2(SOURCE / name, target / name)
    for name in ("semantic_engine", "loa"):
        shutil.copytree(
            SOURCE / name, target / name,
            ignore=shutil.ignore_patterns(
                "__pycache__", "README_FIRST.md", "dist", "build", "*.egg-info",
                "pyproject.toml", ".gitignore", "system",
            ),
        )
    (target / ".python").write_text(f"{python}\n", encoding="utf-8")

    runtime = SOURCE / ".runtime"
    if qdrant is not None:
        native = target / ".runtime/bin/qdrant"
        native.parent.mkdir(parents=True)
        shutil.copy2(qdrant, native)
        notices = target / "licenses"
        notices.mkdir()
        for name in ("QDRANT-LICENSE", "THIRD_PARTY", "HARRIER-LICENSE"):
            shutil.copy2(SOURCE / "semantic_engine/system" / name, notices / name)
    ocr = runtime / "ocr"
    if ocr.is_dir():
        shutil.copytree(ocr, target / ".runtime/ocr", symlinks=True)
    for tokenizer in (runtime / "models").glob("*/tokenizer.json"):
        if tokenizer.is_file():
            model = target / ".runtime/models" / tokenizer.parent.name
            model.mkdir(parents=True)
            shutil.copy2(tokenizer, model / tokenizer.name)
            special_tokens = tokenizer.with_name("special_tokens_map.json")
            if special_tokens.is_file():
                shutil.copy2(special_tokens, model / special_tokens.name)

    subprocess.run([python, "-IB", "-c", "import inference_client, tokenizers"], check=True)
    env = os.environ.copy()
    env.pop("LOA_SEMANTIC_PYTHON", None)
    env.pop("SEMANTIC_ENGINE_PYTHON", None)
    for name in semantic_launchers:
        subprocess.run([target / name, "--help"], env=env, stdout=subprocess.DEVNULL, check=True)
    env.pop("LOA_PYTHON", None)
    subprocess.run([terminal, "tools", "--help"], env=env, stdout=subprocess.DEVNULL, check=True)


def main(argv=None) -> int:
    workspace = runpy.run_path(str(SOURCE / "loa-mcp/deploy/install_workspace.py"))
    parser = workspace["parser"]()
    parser.description = __doc__
    parser.add_argument("--setup-personal", action="store_true", help="initialize private semantic storage for this account")
    parser.add_argument("--semantic-data-dir", type=Path, help="choose the personal semantic storage directory and initialize it")
    parser.add_argument("--qdrant-binary", type=Path, help="stage the local Qdrant executable with this release")
    args = parser.parse_args(argv)
    args.prefix = args.prefix.expanduser().resolve()
    if args.prefix.is_relative_to(SOURCE):
        parser.error("--prefix must be outside the project directory")
    for option in ("config", "state"):
        path = getattr(args, option).expanduser()
        if any(path.resolve().is_relative_to(args.prefix / name) for name in ("current", "releases")):
            parser.error(f"--{option} must be outside versioned releases")
        setattr(args, option, path)
    python = shutil.which(os.path.expanduser(args.python))
    if python is None:
        parser.error(f"Python executable not found: {args.python}")
    args.python = os.path.abspath(python)

    try:
        qdrant = args.qdrant_binary
        if qdrant is None:
            candidates = (SOURCE / ".runtime/bin/qdrant", Path("/opt/loa/qdrant"))
            qdrant = next((path for path in candidates if path.is_file()), None)
        result = workspace["install"](args, stage_release=lambda release, py: stage_components(release, py, qdrant))
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"LOA install: {exc}", file=sys.stderr)
        return 1
    result["semantic_command"] = str(args.prefix / "current/semantic/loa-semantic")
    result["semantic_engine_command"] = str(args.prefix / "current/semantic/semantic-engine")
    if args.setup_personal or args.semantic_data_dir:
        command = [result["semantic_engine_command"], "--config", args.config.with_name("semantic.ini"), "setup-personal"]
        if args.semantic_data_dir:
            command += ["--data-dir", args.semantic_data_dir]
        setup = subprocess.run(command, stdout=subprocess.PIPE, text=True)
        if setup.returncode:
            print("LOA was installed. Personal storage setup can be retried with semantic-engine setup-personal.", file=sys.stderr)
            return setup.returncode
        result["personal_storage"] = json.loads(setup.stdout)
    result["terminal_command"] = str(args.prefix / "current/loa-cli")
    result["recorder_script"] = str(args.prefix / "current/state-recorder/record.py")
    result["recorder_command"] = str(args.prefix / "current/state-recorder/loa-state-recorder")
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
