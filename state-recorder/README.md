# Passive Linux state recorder

The recorder is a native Rust executable that samples 20 aggregate host metrics from Linux procfs and writes local JSON Lines sequences. It runs as an ordinary user on Debian and Arch.

## Install

Recorder-specific release builds produce a `.run` installer per architecture. If your release includes one, download the installer for your Linux machine. Most Intel and AMD PCs use `x86_64`. For 64-bit ARM, choose `aarch64`. If your browser saved the file in Downloads, run:

```sh
sh "$HOME/Downloads/loa-state-recorder-linux-$(uname -m).run"
```

The file includes the compiled recorder and sets up your user service. Debian and Arch use the same installer for a given architecture. Pass `--no-start` to install for foreground use or for a different service manager.

From a source checkout or an extracted tarball, the existing install command is:

```sh
./install.sh
```

The source installer uses a bundled executable when present or builds one with Cargo. Both installation methods place the executable at `~/.local/bin/loa-state-recorder`, create settings, and enable and start the systemd user service by default. Reinstalling preserves your settings. The service runs with your user manager, normally starting at login.

## Choose where and how much to record

Edit `~/.config/loa-state-recorder/config.json` (under `$XDG_CONFIG_HOME` if set). The installer writes the absolute output path for your account. For example:

```json
{
  "output_directory": "/home/alex/.local/state/loa-state-recorder",
  "max_mib": 1024,
  "interval_seconds": 5
}
```

Use an absolute directory path. The defaults are the user’s XDG state directory under `loa-state-recorder`, a 1 GiB recording budget, and a five-second sampling interval. Apply changes and check the service with:

```sh
systemctl --user restart loa-state-recorder.service
systemctl --user status loa-state-recorder.service
```

The first sample is immediate. Files rotate at 4 MiB. The recorder stops successfully before the next record would exceed `max_mib`. The budget counts existing `state-*.jsonl` files in the selected directory at startup plus new bytes written during that run. Archive completed files or increase the limit and start the service again to resume. Choosing a different output directory starts a separate budget and device identity. Stop the service and disable future autostart with `systemctl --user disable --now loa-state-recorder.service`.

To try a short session separately, run `~/.local/bin/loa-state-recorder --output ./trial --interval 1 --count 3`. Command-line values override settings. Only one recorder can write to each output directory, and newly created recordings are private to the user. Combine completed JSON Lines files from different machines in an analysis directory.

## Read and compare the sequences

Schema version 1 records the following fields.

| Record | Fields and meaning |
| --- | --- |
| Header | `device_id` is a random identifier stored in the output directory’s `.device-id`. It persists across runs in that directory. `run_id` identifies one invocation. `segment` starts at zero. `interval_ns` gives the requested sampling period. `machine` includes distribution ID and optional version, kernel release, architecture, online logical CPU count at startup, and CPU clock ticks per second. Arch can omit the distribution version. |
| Sample | `sequence` starts at zero per run. `utc_ns` is Unix wall time in nanoseconds. `boottime_ns` measures elapsed time since boot, including suspend. `read_duration_ns` spans the sequential sensor reads. `missed_intervals` counts scheduled slots skipped since the previous sample. `metrics` contains the measurements below. |
| CPU and load | `cpu_{user,nice,system,idle,iowait,irq,softirq,steal}_ticks` are aggregate host CPU time counters from `/proc/stat`. Divide deltas by `cpu_ticks_per_second` for CPU seconds. User and nice include their respective guest times. `load_1m`, `load_5m`, and `load_15m` are the kernel’s load averages. |
| Memory and swap | `memory_total_bytes`, `memory_available_bytes`, `swap_total_bytes`, and `swap_free_bytes` are host-wide gauges from `/proc/meminfo`, converted from KiB to bytes. |
| Pressure | `psi_{cpu,memory,io}_some_us` and `psi_{memory,io}_full_us` are cumulative host stall times in microseconds from `/proc/pressure`. A missing signal is JSON `null`. |

Group by device and run, then order by sequence. Compute rates using the actual elapsed time inside a run. Treat restarts, skipped slots, and counter decreases as boundaries when deriving rates. After a power or disk failure, ignore an unterminated final line in the affected file. A run records observations only. Actions taken by users or other software are unknown. For sharing, the measured fields exclude hostnames, process names, document contents, and network addresses. The timestamps and resource patterns can still reveal periods of activity.

The kernel documents the [procfs counter definitions](https://docs.kernel.org/filesystems/proc.html) and [pressure metrics](https://docs.kernel.org/accounting/psi.html).

## Build and publish installers

Run `./package-release.sh` on x86-64 or ARM64 Linux with the native Rust GNU toolchain and binutils. It writes a self-contained `.run` file and its SHA-256 checksum to `target/dist/`. To verify a download, save its matching `.sha256` file in the same directory and run `sha256sum -c loa-state-recorder-linux-$(uname -m).run.sha256` from there.

The GitHub Actions workflow at `.github/workflows/state-recorder-release.yml` supports a public recorder repository and the LOA workspace. In a standalone repository, place this component at the repository root with the workflow in that same root’s `.github/workflows/`. Once the source and workflow are on GitHub, push a release tag matching the version in `Cargo.toml`. For version 0.1.0:

```sh
git tag state-recorder-v0.1.0
git push origin state-recorder-v0.1.0
```

The workflow builds on native x86-64 and ARM64 Linux runners, tests the installers, and attaches both installers and their checksums to the tagged release. Its release notes include download commands for that repository and tag.
