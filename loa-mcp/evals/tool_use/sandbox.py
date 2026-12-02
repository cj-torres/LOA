"""Start a text-only Qwen tool-use evaluation worker in a Bubblewrap container."""

import argparse
import os
from pathlib import Path
import re
import subprocess
import sysconfig


def model_files(directory):
    # Hugging Face snapshots may symlink individual assets into a sibling blob store.
    # Bind only resolved model data, so the rest of the cache stays outside.
    names = [
        "config.json", "generation_config.json", "tokenizer.json",
        "tokenizer_config.json", "vocab.json", "merges.txt", "added_tokens.json",
        "special_tokens_map.json", "chat_template.jinja", "chat_template.json",
        "model.safetensors.index.json",
    ]
    weights = sorted(directory.glob("model*.safetensors"))
    if not weights or not (directory / "config.json").is_file():
        raise ValueError("expected a local Transformers model with safetensors weights")
    return [directory / name for name in names if (directory / name).is_file()] + weights


def container(args):
    python = (args.venv / "bin/python").resolve(strict=True)
    if python.parent != Path("/usr/bin") or not re.fullmatch(r"python3\.\d+", python.name):
        raise ValueError("use a Linux venv based on a versioned /usr/bin/python3 interpreter")
    packages = (args.venv / "lib" / python.name / "site-packages").resolve(strict=True)
    arch = sysconfig.get_config_var("MULTIARCH")
    libdir = f"/usr/lib/{arch}"
    worker = Path(__file__).with_name("generate.py").resolve(strict=True)
    command = [
        "bwrap", "--unshare-all", "--die-with-parent", "--new-session",
        "--clearenv", "--cap-drop", "ALL", "--proc", "/proc", "--dev", "/dev",
        "--size", str(256 * 1024 * 1024), "--tmpfs", "/tmp", "--chdir", "/tmp",
        "--setenv", "HOME", "/tmp", "--setenv", "USER", "worker", "--setenv", "LANG", "C.UTF-8",
        "--setenv", "HF_HUB_OFFLINE", "1", "--setenv", "HF_HOME", "/tmp/hf",
        "--setenv", "TOKENIZERS_PARALLELISM", "false",
        "--setenv", "OMP_NUM_THREADS", str(args.threads),
        "--setenv", "OPENBLAS_NUM_THREADS", str(args.threads),
        "--ro-bind", str(python), str(python),
        "--ro-bind", f"/usr/lib/{python.name}", f"/usr/lib/{python.name}",
        "--ro-bind", libdir, libdir, "--symlink", "usr/lib", "/lib",
        "--symlink", str(python), "/runtime/bin/python",
        "--ro-bind", str(args.venv / "pyvenv.cfg"), "/runtime/pyvenv.cfg",
        "--ro-bind", str(packages), f"/runtime/lib/{python.name}/site-packages",
        "--ro-bind", str(worker), "/worker.py",
    ]
    if Path("/usr/lib64").is_dir():
        command.extend(["--ro-bind", "/usr/lib64", "/usr/lib64", "--symlink", "usr/lib64", "/lib64"])
    for asset in model_files(args.model):
        command.extend(["--ro-bind", str(asset.resolve(strict=True)), f"/model/{asset.name}"])
    command.extend([
        "--remount-ro", "/", "--", "/runtime/bin/python", "-IBu", "/worker.py",
        str(args.threads), str(args.max_new_tokens),
    ])
    if args.probe:
        command.append("--probe")
    if args.int8:
        command.append("--int8")
    return command


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", required=True, type=Path, help="local Qwen safetensors model directory")
    parser.add_argument("--venv", required=True, type=Path, help="system-Python venv with CPU PyTorch and Transformers")
    parser.add_argument("--threads", type=int, default=min(6, len(os.sched_getaffinity(0))))
    parser.add_argument("--max-new-tokens", type=int, default=192)
    parser.add_argument("--int8", action="store_true", help="use dynamic int8 CPU linear layers")
    parser.add_argument("--probe", action="store_true", help="check isolation and the native tool template, then exit")
    args = parser.parse_args()
    if not 1 <= args.threads <= 64 or not 1 <= args.max_new_tokens <= 1024:
        parser.error("threads must be 1–64 and max-new-tokens must be 1–1024")
    try:
        return subprocess.run(container(args), close_fds=True).returncode
    except (OSError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
