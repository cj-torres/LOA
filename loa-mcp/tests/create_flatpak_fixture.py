import os, subprocess, base64, json, sys
from pathlib import Path

root = Path(sys.argv[1]).resolve()
root.mkdir(parents=True, exist_ok=True)
env = {
    **os.environ,
    "XDG_DATA_HOME": str(root / "data"),
    "XDG_CONFIG_HOME": str(root / "config"),
    "GNUPGHOME": str(root / "gpg"),
    "FLATPAK_USER_DIR": str(root / "data/flatpak"),
}
(root / "gpg").mkdir(mode=0o700, exist_ok=True)


def run(*args):
    r = subprocess.run(
        list(map(str, args)), env=env, text=True, capture_output=True, timeout=60
    )
    if r.returncode:
        raise RuntimeError(str(args) + " " + r.stderr + r.stdout)
    return r.stdout


if not (root / "signer").exists():
    run(
        "gpg",
        "--batch",
        "--pinentry-mode",
        "loopback",
        "--passphrase",
        "",
        "--quick-generate-key",
        "LOA Disposable Fixture <fixture@localhost>",
        "ed25519",
        "sign",
        "1d",
    )
    signer = next(
        l.split(":")[9]
        for l in run(
            "gpg", "--batch", "--with-colons", "--list-secret-keys"
        ).splitlines()
        if l.startswith("fpr:")
    )
    (root / "signer").write_text(signer)
signer = (root / "signer").read_text()
pub = subprocess.run(
    ["gpg", "--batch", "--export", signer], env=env, capture_output=True, check=True
).stdout
app = "org.loa.TestFixture" + sys.argv[2]
runtime = "org.loa.TestRuntime" + sys.argv[2]
for name, typ in [("runtime", "Runtime"), ("app", "Application")]:
    build = root / name
    (build / "files/bin").mkdir(parents=True, exist_ok=True)
    (build / "metadata").write_text(
        "["
        + typ
        + "]\nname="
        + (runtime if name == "runtime" else app)
        + "\nruntime="
        + runtime
        + "/x86_64/stable\nsdk="
        + runtime
        + "/x86_64/stable\n"
        + ("command=loa-fixture\n" if name == "app" else "")
    )
    (build / "files/.fixture").write_text("LOA isolated transaction fixture v1")
    if name == "app":
        source = root / "main.c"
        source.write_text("#include <unistd.h>\nint main(){sleep(20);return 0;}\n")
        run("gcc", "-static", source, "-o", build / "files/bin/loa-fixture")
    if name == "app":
        run("flatpak", "build-finish", build)
    run(
        "flatpak",
        "build-export",
        "--files=files",
        *(["--runtime"] if name == "runtime" else []),
        "--gpg-sign=" + signer,
        "--gpg-homedir=" + str(root / "gpg"),
        root / "repo",
        build,
        "stable"
    )
(root / "fixture.flatpakrepo").write_text(
    "[Flatpak Repo]\nTitle=LOA Disposable Fixture\nUrl="
    + (root / "repo").as_uri()
    + "\nGPGKey="
    + base64.b64encode(pub).decode()
    + "\n"
)
(root / "environment.json").write_text(
    json.dumps(
        {k: env[k] for k in ("XDG_DATA_HOME", "XDG_CONFIG_HOME", "FLATPAK_USER_DIR")}
    )
)
print(
    json.dumps(
        {
            "root": str(root),
            "application": app,
            "descriptor": (root / "fixture.flatpakrepo").as_uri(),
        }
    )
)
