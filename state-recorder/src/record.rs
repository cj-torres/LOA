use crate::sensors::{collect_sample, machine_info};
use serde_json::{json, Value};
use std::fs::{self, DirBuilder, File, OpenOptions};
use std::io::{self, Read, Write};
use std::os::fd::{AsRawFd, FromRawFd, RawFd};
use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt};
use std::path::Path;

const NS: u64 = 1_000_000_000;
const SEGMENT_BYTES: u64 = 4 * 1024 * 1024;

fn boot_ns() -> io::Result<u64> {
    let mut now = libc::timespec {
        tv_sec: 0,
        tv_nsec: 0,
    };
    if unsafe { libc::clock_gettime(libc::CLOCK_BOOTTIME, &mut now) } < 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(now.tv_sec as u64 * NS + now.tv_nsec as u64)
}

fn owned_fd(fd: RawFd) -> io::Result<File> {
    if fd == -1 {
        Err(io::Error::last_os_error())
    } else {
        // Each caller passes a newly created descriptor.
        Ok(unsafe { File::from_raw_fd(fd) })
    }
}

// Poll the recording clock and stop signals together so a stop cannot be
// lost between checking for it and going to sleep.
struct RecordingClock {
    ticks: File,
    stop: File,
    previous_mask: libc::sigset_t,
}

impl RecordingClock {
    fn new(interval_ns: u64) -> io::Result<Self> {
        let seconds = (interval_ns / NS)
            .try_into()
            .map_err(|_| io::Error::new(io::ErrorKind::InvalidInput, "interval is too large"))?;
        let timer = libc::itimerspec {
            it_value: libc::timespec {
                tv_sec: 0,
                tv_nsec: 1,
            },
            it_interval: libc::timespec {
                tv_sec: seconds,
                tv_nsec: (interval_ns % NS) as _,
            },
        };
        let ticks =
            owned_fd(unsafe { libc::timerfd_create(libc::CLOCK_BOOTTIME, libc::TFD_CLOEXEC) })?;
        let mut signals = unsafe { std::mem::zeroed() };
        let mut previous_mask = unsafe { std::mem::zeroed() };
        unsafe {
            libc::sigemptyset(&mut signals);
            libc::sigaddset(&mut signals, libc::SIGINT);
            libc::sigaddset(&mut signals, libc::SIGTERM);
        }
        let stop = owned_fd(unsafe { libc::signalfd(-1, &signals, libc::SFD_CLOEXEC) })?;
        let err = unsafe { libc::pthread_sigmask(libc::SIG_BLOCK, &signals, &mut previous_mask) };
        if err != 0 {
            return Err(io::Error::from_raw_os_error(err));
        }
        let clock = Self {
            ticks,
            stop,
            previous_mask,
        };
        if unsafe {
            libc::timerfd_settime(clock.ticks.as_raw_fd(), 0, &timer, std::ptr::null_mut())
        } < 0
        {
            return Err(io::Error::last_os_error());
        }
        Ok(clock)
    }

    fn missed_intervals(&mut self) -> io::Result<Option<u64>> {
        let mut fds = [self.stop.as_raw_fd(), self.ticks.as_raw_fd()].map(|fd| libc::pollfd {
            fd,
            events: libc::POLLIN,
            revents: 0,
        });
        loop {
            if unsafe { libc::poll(fds.as_mut_ptr(), 2, -1) } >= 0 {
                break;
            }
            let err = io::Error::last_os_error();
            if err.kind() != io::ErrorKind::Interrupted {
                return Err(err);
            }
        }
        if fds[0].revents & libc::POLLIN != 0 {
            let mut signal_record = [0; std::mem::size_of::<libc::signalfd_siginfo>()];
            self.stop.read_exact(&mut signal_record)?;
            return Ok(None);
        }
        if fds[1].revents & libc::POLLIN == 0 {
            return Err(io::Error::other("could not poll the recording clock"));
        }
        let mut count = [0; 8];
        self.ticks.read_exact(&mut count)?;
        Ok(Some(u64::from_ne_bytes(count) - 1))
    }
}

impl Drop for RecordingClock {
    fn drop(&mut self) {
        unsafe {
            libc::pthread_sigmask(libc::SIG_SETMASK, &self.previous_mask, std::ptr::null_mut());
        }
    }
}

fn new_id() -> io::Result<String> {
    // Linux generates a new v4 UUID on each read; this is not the machine ID.
    Ok(fs::read_to_string("/proc/sys/kernel/random/uuid")?
        .trim()
        .to_owned())
}

fn valid_id(id: &str) -> bool {
    id.len() == 36
        && id.bytes().enumerate().all(|(i, byte)| {
            if matches!(i, 8 | 13 | 18 | 23) {
                byte == b'-'
            } else {
                byte.is_ascii_hexdigit()
            }
        })
}

fn lock_device(output: &Path) -> io::Result<(File, String)> {
    let mut file = OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .mode(0o600)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(output.join(".device-id"))?;
    if !file.metadata()?.is_file() {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            ".device-id must be a regular file",
        ));
    }
    if unsafe { libc::flock(file.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) } != 0 {
        let err = io::Error::last_os_error();
        if err.kind() == io::ErrorKind::WouldBlock {
            return Err(io::Error::new(
                err.kind(),
                "another recorder is using this output directory",
            ));
        }
        return Err(err);
    }
    let mut contents = String::new();
    (&file).take(64).read_to_string(&mut contents)?;
    let id = contents.trim();
    if !id.is_empty() {
        if contents.len() == 64 || !valid_id(id) {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "invalid .device-id",
            ));
        }
        return Ok((file, id.to_ascii_lowercase()));
    }
    if !contents.is_empty() {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "empty ID in .device-id",
        ));
    }
    let id = new_id()?;
    writeln!(file, "{id}")?;
    file.sync_all()?;
    Ok((file, id))
}

fn recording_size(output: &Path) -> io::Result<u64> {
    let mut used = 0_u64;
    for entry in fs::read_dir(output)? {
        let entry = entry?;
        let name = entry.file_name();
        let name = name.to_string_lossy();
        if name.starts_with("state-") && name.ends_with(".jsonl") && entry.file_type()?.is_file() {
            used = used.saturating_add(entry.metadata()?.len());
        }
    }
    Ok(used)
}

fn json_line(value: &Value) -> io::Result<Vec<u8>> {
    let mut line = serde_json::to_vec(value)?;
    line.push(b'\n');
    Ok(line)
}

pub fn record(
    output: &Path,
    interval_ns: u64,
    count: Option<u64>,
    limit_bytes: u64,
) -> io::Result<()> {
    record_segments(output, interval_ns, count, limit_bytes, SEGMENT_BYTES)
}

fn record_segments(
    output: &Path,
    interval_ns: u64,
    count: Option<u64>,
    limit_bytes: u64,
    segment_bytes: u64,
) -> io::Result<()> {
    if interval_ns == 0 || count == Some(0) {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "interval and count must be positive",
        ));
    }
    DirBuilder::new()
        .recursive(true)
        .mode(0o700)
        .create(output)?;
    let (_device_lock, device_id) = lock_device(output)?;
    let run_id = new_id()?;
    let mut header = json!({
        "type": "header", "schema_version": 1, "device_id": device_id,
        "run_id": run_id, "interval_ns": interval_ns, "machine": machine_info()?
    });
    let mut used = recording_size(output)?;
    let mut stream: Option<File> = None;
    let mut current_size = 0;
    let mut segment = 0;
    let mut sequence = 0;
    let mut clock = RecordingClock::new(interval_ns)?;
    while let Some(missed) = clock.missed_intervals()? {
        let started = boot_ns()?;
        let utc = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map_err(io::Error::other)?
            .as_nanos();
        let metrics = collect_sample()?;
        let line = json_line(&json!({
            "type": "sample", "sequence": sequence, "utc_ns": utc,
            "boottime_ns": started, "read_duration_ns": boot_ns()? - started,
            "missed_intervals": missed, "metrics": metrics
        }))?;
        let size = line.len() as u64;
        let rotate = stream.is_none() || current_size + size > segment_bytes;
        let mut prefix = Vec::new();
        if rotate {
            header["segment"] = json!(segment);
            prefix = json_line(&header)?;
        }
        let bytes_to_write = prefix.len() as u64 + size;
        if bytes_to_write > limit_bytes.saturating_sub(used) {
            eprintln!("Recording limit reached in {}.", output.display());
            break;
        }
        if rotate {
            let path = output.join(format!("state-{run_id}-{segment:06}.jsonl"));
            let file = OpenOptions::new()
                .write(true)
                .create_new(true)
                .mode(0o600)
                .open(&path)?;
            eprintln!("Recording to {}", path.display());
            stream = Some(file);
            current_size = 0;
            segment += 1;
        }
        let file = stream.as_mut().expect("opened recording segment");
        file.write_all(&prefix)?;
        file.write_all(&line)?;
        current_size += bytes_to_write;
        used += bytes_to_write;
        sequence += 1;
        if Some(sequence) == count {
            break;
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn clock_reports_missed_intervals() {
        let mut clock = RecordingClock::new(1_000_000).unwrap();
        std::thread::sleep(std::time::Duration::from_millis(10));
        assert!(clock.missed_intervals().unwrap().unwrap() >= 1);
    }

    #[test]
    fn rotated_segments_keep_run_and_sequence() {
        let dir = std::env::temp_dir().join(format!("loa-recorder-test-{}", new_id().unwrap()));
        record_segments(&dir, 1_000_000, Some(2), 1_000_000, 1).unwrap();
        let mut paths: Vec<_> = fs::read_dir(&dir)
            .unwrap()
            .map(Result::unwrap)
            .map(|entry| entry.path())
            .filter(|path| path.extension().is_some_and(|ext| ext == "jsonl"))
            .collect();
        paths.sort();
        assert_eq!(paths.len(), 2);
        let mut run = None;
        for (index, path) in paths.iter().enumerate() {
            let content = fs::read_to_string(path).unwrap();
            let rows: Vec<Value> = content
                .lines()
                .map(|row| serde_json::from_str(row).unwrap())
                .collect();
            assert_eq!(rows.len(), 2);
            assert_eq!(rows[0]["segment"], index);
            assert_eq!(rows[1]["sequence"], index);
            if let Some(id) = &run {
                assert_eq!(&rows[0]["run_id"], id);
            }
            run = Some(rows[0]["run_id"].clone());
        }
        fs::remove_dir_all(dir).unwrap();
    }
}
