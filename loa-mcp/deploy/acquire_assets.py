"""Explicit acquisition client helper. Never imported by inferenced or on MCP startup."""

import hashlib, json, re, sys
from pathlib import Path


def main(action, p):
    if not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*", p["repository"]
    ):
        raise ValueError("repository")
    if action == "resolve":
        from hf_infget.cli import resolve

        return resolve(p["repository"], p.get("revision"))
    if action == "download":
        if not re.fullmatch("[0-9a-f]{40}", p["revision"]):
            raise ValueError("immutable revision required")
        relative = Path(p["path"])
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError("asset path")
        from huggingface_hub import hf_hub_download

        path = hf_hub_download(p["repository"], p["path"], revision=p["revision"])
        return {"path": path}
    raise ValueError("action")


if __name__ == "__main__":
    try:
        print(json.dumps(main(sys.argv[1], json.loads(sys.stdin.read()))))
    except Exception as e:
        print(
            json.dumps(
                {
                    "error": {
                        "code": "acquisition_failed",
                        "message": "Acquisition client failed: " + type(e).__name__,
                    }
                }
            )
        )
