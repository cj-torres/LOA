# loa-wine (LOA 0.6.0)

Wine environments and Windows programs are now an ordinary-user LOA owner. The
module exposes 30 tools. `--profile wine` selects core and Wine (37 tools).
See the family guide for current aggregate tool counts. [Family operating guide](../family/guide.md)

Start with `loa_core_capabilities`, then `loa_core_help` for the specific Wine tool.
All tools have examples and input/output contracts. Operations are owned by
independent workers, survive client disconnects, and retain logs and outcomes.
There is no new background service.

## Runners and ownership

`loa_wine_runners` discovers system Wine and native Wine builds in conventional
Bottles and Lutris runner locations. Results identify the executable, matching
wineserver, file revision, and version-probe outcome. For a custom local build,
use `loa_wine_runner_register` with scoped executable and wineserver file references.
Registering does not install, download or change the system Wine package.

`loa_wine_prefixes` discovers LOA prefixes, ~/.wine, ~/.local/share/wineprefixes,
conventional Bottles/Lutris prefixes, and the default Steam compatdata directory.
Custom library/prefix paths can be listed in trusted `family.json` discovery_paths.
Discovery never runs wineboot or recursively searches the whole home directory.
Uninstall records and registry observations are parsed from persisted files.

Use `loa_wine_prefix_create` with an explicitly selected runner and win32/win64
architecture. Default storage is `${XDG_DATA_HOME:-~/.local/share}/loa-wine/prefixes`.
Architecture is creation-only. Availability of a 32-bit runtime depends on the
selected runner; LOA reports initialization failure rather than installing packages.
A failed creation retains a managed partial prefix for inspection and recovery.

Use `loa_wine_prefix_adopt` to explicitly manage an idle ordinary Wine prefix in a
writable named location. Bottles/Lutris/Steam prefixes remain owned by their manager;
clone one into LOA rather than adopting it. Merely discovering a prefix or using
one of its installed runners does not authorize modifying it.

A Wine prefix is a compatibility environment, **not a filesystem/network sandbox**.
Windows programs and Winetricks execute with the ordinary user's native authority.
LOA never uses sudo or collects administrator credentials. Dependency installation
requiring host administration is a user handoff.

## Installing and opening an application

1. Obtain the Windows installer from the publisher using `loa_web_download` for
   files within its 256 MiB limit. Select a writable workspace destination and
   check the reported digest and completeness. Inspect redirect targets before
   starting a separate request. Web request consent follows the active policy.
2. Discover/select a runner, create or select a managed prefix, and inspect it.
3. Call `loa_wine_install_plan` with a local EXE/MSI file, installer kind, explicit
   arguments and optional timeout. It freezes the file SHA-256, prefix/runner
   revisions and argument vector. It does not execute the installer.
4. Call `loa_wine_install_apply` with the plan ID/revision and a stable idempotency
   key. The prefix must be idle. A plan is consumed before dispatch and cannot be
   submitted again under a different key. A changed installer/runner/prefix fails
   before execution.
5. Poll `loa_wine_operation_get` and read `loa_wine_logs`. An installer exit code
   and registry entries do not prove that the installed app works.
6. Select its EXE relative to the prefix (for example
   `drive_c/reMarkable/reMarkable.exe`) and call `loa_wine_launch`. Check the actual
   rendered window and, when applicable, user account pairing/sync.
7. Create an application-menu entry with `loa_wine_shortcut_create` after choosing
   working settings. It pins the selected prefix, runner and launch configuration.
   Regenerate it after configuration changes.

The installer kind records the chosen workflow. MSI mode prepends `msiexec /i`;
EXE modes pass the selected file and explicit argument vector. QtIFW, NSIS and
Inno labels do not guess switches or automatically accept license terms.
Typical publisher-supported options can be supplied explicitly after inspecting
that installer's help. Interactive installers can display a wizard and stay
running until the user completes it. MSI reboot-required codes are reported;
LOA does not reboot the machine.

`loa_wine_programs` reads Windows uninstall entries from both registry views.
Uninstall strings are untrusted data, never shell commands. Use the `uninstaller`
utility for the selected prefix; explicit MSI uninstall commands can be invoked
through its Windows command utility. Portable applications may have no uninstall
record. LOA does not claim to automatically infer every installed executable.

`loa_wine_utility` exposes winecfg, wineboot update, uninstaller and cmd. Arguments
are a literal array; cmd is explicitly Windows command execution. `loa_wine_winetricks`
lists available/installed verbs and runs selected verbs. Winetricks may download
and execute dependencies using its own network implementation, outside loa-web;
there is no automatic verb choice, escalation, or retry.

## Configuration and diagnostics

`loa_wine_config_get` returns the current launch configuration and its exact
change schema. `config_set` merges selected top-level fields, protecting against
stale revisions. Nested environment and DLL maps replace the previous map, so
preserve entries that should remain. Returned previous values allow a deliberate
revision-checked reversal. Settings apply to the next LOA launch, not an already
running app or an independently managed Bottles/Steam launcher.

Supported settings include runner selection, Qt renderer (default/OpenGL/Vulkan/
Direct3D11/software), Wine debug channels, DLL load-order overrides, a virtual
Windows desktop size, and a bounded set of graphics/scaling/runtime variables.
DLLs are not downloaded by changing their load order. Changing the runner requires
an idle prefix; keep a stopped clone before testing a runtime upgrade if rollback
matters. Wine can update prefix internals on the next run.

`loa_wine_registry_get` reads an explicit HKCU or HKLM subkey. Reads are from disk,
so an active wineserver may have unflushed changes. Strings and DWORDs are decoded;
other encodings retain raw Wine syntax. Sensitive values are masked. `registry_set`
adds or removes one value using reg.exe, checks the registry file revision, and
queries it back. It supports REG_SZ, REG_EXPAND_SZ, REG_DWORD and REG_BINARY. The
verification level distinguishes successful reg.exe execution/value presence
from application behavior. Full key deletion and arbitrary .reg imports are not
silently substituted for a value change; winecfg/cmd provide explicit advanced
configuration when necessary. Windows-version and DPI settings can be managed
through these registry tools or winecfg.

`loa_wine_drives` inspects DOS mappings. `drive_set` manages optional D: through Y:
directory mappings with revisions; C: and Z: remain reserved. A drive mapping can
expose real host data to Windows applications. Removing one removes the mapping,
not its target directory.

`loa_wine_diagnose` inspects session routing, the runner, prefix ownership/processes
and optional operation-log patterns. It does not change settings. GUI execution
uses the calling session or recovers a unique current-user desktop session's
DISPLAY/Wayland/Xauthority/D-Bus routing values. It does not copy other process
credentials. Ambiguous or unavailable sessions are reported rather than choosing
an arbitrary display. Wine's actual Wayland support depends on the runner.

The reMarkable setup motivating this module required Wine 11 and
`renderer: opengl`. That is an observed fix for that application, not a global Wine
default. Qt TLS warnings alone do not establish whether account syncing works;
verify the real connection and never disable certificate validation as a fix.

## Processes, logs and recovery

`loa_wine_processes` identifies current-user processes by matching WINEPREFIX and
PID/start-time identity. `loa_wine_stop` can signal one exact process or explicitly
stop the selected prefix's wineserver, using the process-set revision. There is
no global killall. Prefix-wide stop can lose unsaved work in every program in
that prefix. Process visibility gaps are reported.

Multiple LOA app launches can share a prefix; they hold shared lifecycle locks.
Installers, registry writes, cloning and other configuration changes require
exclusive access. External applications can still modify ordinary-user files;
LOA detects supported revision conflicts but does not claim kernel isolation.

A launch operation remains running until the launcher exits, cancellation, or its
execution deadline (maximum 24 hours). Menu shortcuts are ordinary persistent
launchers and are not supervised operation workers. Worker logs retain up to 8 MiB;
excess output ends the operation rather than filling the disk. Read logs by byte
offset; UTF-8 at chunk boundaries may be replacement-decoded. Use the same
idempotency key after a lost response. A dead worker's outcome is uncertain and is
never automatically replayed. Inspect `history`, the prefix and processes first.

Cancellation terminates the launched process group. It does not automatically
kill the entire wineserver, because another app could have joined that prefix.
A launched program can detach children; cancellation does not prove that every detached
child has exited, and cannot undo installer writes. Inspect processes afterward.

`loa_wine_prefix_clone` copies a stopped prefix to a new name and verifies its
regular files before publishing. It does not follow symlinks into external drives
or document folders; internal absolute links are rebased into the clone. External
links remain references. Therefore a clone is not a backup of externally linked
host files. Interrupted or conflicting copies retain a partial path in operation
history. The bound is 250,000 entries; file contents are hashed.

`loa_wine_prefix_remove` moves a stopped managed prefix to adjacent recoverable
storage. `prefix_restore` restores it only when the original path is vacant and
the retained identity matches. No permanent erasure or overwrite is implied.
`loa_wine_history` lists recent operation summaries and recovery handles, including
incomplete actions, without exposing raw command arguments or log content.

## Trusted settings and installation

Optional ordinary-user `family.json` settings:

```json
{
  "wine": {
    "prefix_root": "/home/your-user/.local/share/loa-wine/prefixes",
    "discovery_paths": ["/mnt/games/steamapps/compatdata/1234/pfx"]
  }
}
```

These are trusted setup settings, not model-facing scope edits. Existing settings
and retained state are preserved by the normal unprivileged LOA installer.

```text
/opt/loa/venv/bin/python -I /home/your-user/.local/share/loa-workspace/current/deploy/run_family.py --config /home/your-user/.config/loa-workspace/workspace.json --profile wine
```

See [validation](validation.md) and [the generated tool reference](../family/tools.md).
