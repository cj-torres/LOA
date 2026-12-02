# Passive Linux state recorder

The recorder is a native Rust executable that samples 20 aggregate host metrics from Linux procfs and writes local JSON Lines sequences. It runs as an ordinary user on Debian and Arch.

## Install

Recorder-specific release builds produce a `.run` installer per architecture. If your release includes one, download the installer for your Linux machine. Most Intel and AMD PCs use `x86_64`. For 64-bit ARM, choose `aarch64`. If your browser saved the file in Downloads, run:

```sh
sh "$HOME/Downloads/loa-state-recorder-linux-$(uname -m).run"
```

The file includes the compiled recorder and sets up your user service. Debian and Arch use the same installer for a given architecture. Pass `--no-start` to install for foreground use or for a different service manager.

From the recorder directory in a source checkout or extracted tarball, run the user installer.

```sh
./install.sh
```

If you installed the full LOA workspace in its default location, the same installer is at `~/.local/share/loa-workspace/current/state-recorder/install.sh`. It uses a bundled executable when present or builds one with Cargo. Both installation methods place the executable at `~/.local/bin/loa-state-recorder`, create settings, and enable and start the systemd user service by default. Reinstalling preserves your settings. The service runs with your user manager, normally starting at login.

## View and change recording settings

Open **LOA State Recorder** from the applications menu, or run `~/.local/bin/loa-state-recorder-settings`. The window shows the service status, the amount recorded at the current destination, the active file and the running recorder’s snapshot interval. Hover over the recorded size to see the exact byte count. You can close the window while the service continues collecting.

The window uses the distribution’s Python 3 and GTK 3. If the bindings are missing, install them for your distribution. The background recorder itself runs headless.

- On Debian, run `sudo apt install python3-gi gir1.2-gtk-3.0`. [Python bindings](https://packages.debian.org/stable/python3-gi) · [GTK 3 bindings](https://packages.debian.org/trixie/gir1.2-gtk-3.0)
- On Arch, run `sudo pacman -S --needed python-gobject gtk3`. [Python bindings](https://archlinux.org/packages/extra/x86_64/python-gobject/) · [GTK 3](https://archlinux.org/packages/extra/x86_64/gtk3/)

Choose a **Save mode** and use **Browse** to select a destination.

| Save mode | Files written | What counts toward the limit |
| --- | --- | --- |
| Numbered files in a folder (default) | The recorder starts a numbered JSON Lines file for each run and rotates at 4 MiB. | All regular `state-*.jsonl` files in that folder, including earlier runs. |
| One save file | Choose a new file, an empty file or an existing complete LOA recording. Each run appends a header and new samples to that file. | The entire selected file, including previous runs. |

Set **Storage limit (MiB)** to a positive whole number and **Snapshot interval (seconds)** to a positive number. Fractional seconds are supported. Select **Apply** to save the settings and apply them to the running service. A stopped, disabled service will use the saved settings on its next start. Changing destinations directs future samples to the new location. Earlier recordings stay where you saved them.

The default destination is `$XDG_STATE_HOME/loa-state-recorder` (usually `~/.local/state/loa-state-recorder`), with a 1,024 MiB limit and one snapshot every five seconds. The first sample of each run is immediate. The recorder stops before the next write would exceed the destination’s budget. To resume after reaching the limit, increase it or choose a different destination and apply the settings. For a foreground run, start the command again.

## Configure from the terminal

You can also edit `~/.config/loa-state-recorder/config.json` (under `$XDG_CONFIG_HOME` if set). A folder configuration looks like this.

```json
{
  "output_directory": "/home/alex/.local/state/loa-state-recorder",
  "max_mib": 1024,
  "interval_seconds": 5
}
```

To use one save file, add `"output_file": "/home/alex/recordings/session.jsonl"` and set `output_directory` to its parent. Use absolute paths in the settings file. After editing the file, validate it, restart the service and check its status.

```sh
~/.local/bin/loa-state-recorder --check-config
systemctl --user restart loa-state-recorder.service
systemctl --user status loa-state-recorder.service
```

Stop the service and disable future autostart with `systemctl --user disable --now loa-state-recorder.service`.

To try a short session, run `~/.local/bin/loa-state-recorder --output-file ./trial/session.jsonl --interval 1 --count 3`. Use `--output ./trial` for numbered files. Command-line values override the saved settings for that run. Choose a folder separate from the running service because the recorder locks its output directory. Newly created recordings are private to the user.

## Read and compare the sequences

Schema version 1 records the following fields.

| Record | Fields and meaning |
| --- | --- |
| Header | `device_id` is a random identifier stored in the output directory’s `.device-id`. It persists across runs in that directory. `run_id` identifies one invocation. `segment` starts at zero. `interval_ns` gives the requested sampling period in nanoseconds (5,000,000,000 at the default interval). `machine` includes distribution ID and optional version, kernel release, architecture, online logical CPU count at startup, and CPU clock ticks per second. Arch can omit the distribution version. |
| Sample | `sequence` starts at zero per run. `utc_ns` is Unix wall time in nanoseconds. `boottime_ns` measures elapsed time since boot, including suspend. `read_duration_ns` spans the sequential sensor reads. `missed_intervals` counts scheduled slots skipped since the previous sample. `metrics` contains the measurements below. |
| CPU and load | `cpu_{user,nice,system,idle,iowait,irq,softirq,steal}_ticks` are aggregate host CPU time counters from `/proc/stat`. Divide deltas by `cpu_ticks_per_second` for CPU seconds. User and nice include their respective guest times. `load_1m`, `load_5m`, and `load_15m` are the kernel’s load averages. |
| Memory and swap | `memory_total_bytes`, `memory_available_bytes`, `swap_total_bytes`, and `swap_free_bytes` are host-wide gauges from `/proc/meminfo`, converted from KiB to bytes. |
| Pressure | `psi_{cpu,memory,io}_some_us` and `psi_{memory,io}_full_us` are cumulative host stall times in microseconds from `/proc/pressure`. A missing signal is JSON `null`. |

When building a table, read each file in order and attach the most recent header’s `device_id`, `run_id` and `interval_ns` to each sample row. A numbered segment starts with a header. One save file can contain many run headers, each with the requested interval for its following samples. For example, applying a change from five seconds to one second starts a new run with `interval_ns` equal to 1,000,000,000 and `sequence` starting at zero again.

Group by device and run, then order by sequence. Compute rates using the actual elapsed `boottime_ns` between samples inside a run. Treat restarts, skipped slots, and counter decreases as boundaries when deriving rates. After a power or disk failure, ignore an unterminated final line during analysis. To resume recording if the selected file has an incomplete tail, choose a new file. A run records observations only. Actions taken by users or other software are unknown. For sharing, the measured fields exclude hostnames, process names, document contents, and network addresses. The timestamps and resource patterns can still reveal periods of activity.

The kernel documents the [procfs counter definitions](https://docs.kernel.org/filesystems/proc.html) and [pressure metrics](https://docs.kernel.org/accounting/psi.html).

## Build and publish installers

Run `./package-release.sh` on x86-64 or ARM64 Linux with the native Rust GNU toolchain and binutils. It writes a self-contained `.run` file and its SHA-256 checksum to `target/dist/`. To verify a download, save its matching `.sha256` file in the same directory and run `sha256sum -c loa-state-recorder-linux-$(uname -m).run.sha256` from there.

The GitHub Actions workflow at `.github/workflows/state-recorder-release.yml` supports a public recorder repository and the LOA workspace. In a standalone repository, place this component at the repository root with the workflow in that same root’s `.github/workflows/`. Once the source and workflow are on GitHub, push a release tag matching the version in `Cargo.toml`. For version 0.1.0:

```sh
git tag state-recorder-v0.1.0
git push origin state-recorder-v0.1.0
```

The workflow builds on native x86-64 and ARM64 Linux runners, tests the installers, and attaches both installers and their checksums to the tagged release. Its release notes include download commands for that repository and tag.
