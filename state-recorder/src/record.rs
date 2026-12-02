use crate::sensors::{collect_sample, machine_info};
use serde_json::{json, Value};
use std::ffi::CString;
use std::fs::{self, DirBuilder, File, OpenOptions};
use std::io::{self, BufRead, BufReader, Read, Write};
use std::os::fd::{AsRawFd, FromRawFd, RawFd};
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::{DirBuilderExt, FileExt, OpenOptionsExt};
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

fn exclusive_lock(file: &File, message: &str) -> io::Result<()> {
    if unsafe { libc::flock(file.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) } == 0 {
        return Ok(());
    }
    let err = io::Error::last_os_error();
    if err.kind() == io::ErrorKind::WouldBlock {
        return Err(io::Error::new(err.kind(), message.to_owned()));
    }
    Err(err)
}

fn read_device_id(file: &File) -> io::Result<Option<String>> {
    let mut contents = String::new();
    file.take(64).read_to_string(&mut contents)?;
    if contents.is_empty() {
        return Ok(None);
    }
    if contents.len() == 64 || !valid_id(contents.trim()) {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "invalid .device-id",
        ));
    }
    Ok(Some(contents.trim().to_ascii_lowercase()))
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
    exclusive_lock(&file, "another recorder is using this output directory")?;
    if let Some(id) = read_device_id(&file)? {
        return Ok((file, id));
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

fn check_header(value: &Value) -> bool {
    value["type"] == "header"
        && value["schema_version"] == 1
        && value["device_id"].as_str().is_some_and(valid_id)
        && value["run_id"].as_str().is_some_and(valid_id)
        && value["interval_ns"].as_u64().is_some_and(|n| n > 0)
        && value["machine"].is_object()
}

// Inspect the file's identity and append boundary without scanning a potentially
// large recording. An incomplete tail is left intact for the user to recover.
fn validate_recording(file: &File) -> io::Result<()> {
    let metadata = file.metadata()?;
    if !metadata.is_file() {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "destination must be a regular file",
        ));
    }
    let len = metadata.len();
    if len == 0 {
        return Ok(());
    }
    let invalid = || {
        io::Error::new(
            io::ErrorKind::InvalidData,
            "choose an empty file or a complete LOA recording",
        )
    };
    const MAX_ROW: u64 = 64 * 1024;
    let mut head = Vec::new();
    BufReader::new(file.take(MAX_ROW)).read_until(b'\n', &mut head)?;
    if head.last() != Some(&b'\n') || !serde_json::from_slice(&head).is_ok_and(|v| check_header(&v))
    {
        return Err(invalid());
    }
    let start = len.saturating_sub(MAX_ROW);
    let mut tail = vec![0; (len - start) as usize];
    file.read_exact_at(&mut tail, start)?;
    let complete = tail.strip_suffix(b"\n").ok_or_else(invalid)?;
    let row: Value =
        serde_json::from_slice(complete.rsplit(|b| *b == b'\n').next().unwrap_or_default())
            .map_err(|_| invalid())?;
    if !check_header(&row)
        && !(row["type"] == "sample" && row["sequence"].is_u64() && row["metrics"].is_object())
    {
        return Err(invalid());
    }
    Ok(())
}

fn check_access(path: &Path, flags: libc::c_int) -> io::Result<()> {
    let name = CString::new(path.as_os_str().as_bytes())?;
    if unsafe { libc::access(name.as_ptr(), flags) } != 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(())
}

fn inspect_existing(path: &Path) -> io::Result<Option<File>> {
    let metadata = match fs::symlink_metadata(path) {
        Err(err) if err.kind() == io::ErrorKind::NotFound => return Ok(None),
        result => result?,
    };
    if !metadata.is_file() {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            format!("{} must be a regular file", path.display()),
        ));
    }
    // Open with the same access required for recording, without creating or writing.
    let file = OpenOptions::new()
        .read(true)
        .write(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(path)?;
    Ok(Some(file))
}

pub fn check_destination(output: &Path, output_file: Option<&Path>) -> io::Result<()> {
    let absolute = std::path::absolute(output)?;
    let mut ancestor = absolute.as_path();
    loop {
        match fs::symlink_metadata(ancestor) {
            Err(err) if err.kind() == io::ErrorKind::NotFound => {
                ancestor = ancestor
                    .parent()
                    .ok_or_else(|| io::Error::other("output directory has no existing parent"))?;
            }
            result => {
                result?;
                break;
            }
        }
    }
    if !fs::metadata(ancestor)?.is_dir() {
        return Err(io::Error::new(
            io::ErrorKind::NotADirectory,
            "output directory is not a directory",
        ));
    }
    check_access(ancestor, libc::R_OK | libc::W_OK | libc::X_OK)?;
    if let Some(identity) = inspect_existing(&output.join(".device-id"))? {
        read_device_id(&identity)?;
    }
    if let Some(path) = output_file {
        if path.file_name().is_none_or(|n| n == ".device-id") {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "choose a recording filename other than .device-id",
            ));
        }
        if let Some(file) = inspect_existing(path)? {
            validate_recording(&file)?;
        }
    }
    Ok(())
}

pub fn record(
    output: &Path,
    output_file: Option<&Path>,
    interval_ns: u64,
    count: Option<u64>,
    limit_bytes: u64,
) -> io::Result<()> {
    record_segments(
        output,
        output_file,
        interval_ns,
        count,
        limit_bytes,
        SEGMENT_BYTES,
    )
}

fn record_segments(
    output: &Path,
    output_file: Option<&Path>,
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
    if output_file.is_some() {
        check_destination(output, output_file)?;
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
    let mut stream = if let Some(path) = output_file {
        let file = OpenOptions::new()
            .read(true)
            .append(true)
            .create(true)
            .mode(0o600)
            .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
            .open(path)?;
        exclusive_lock(&file, "another recorder is using this file")?;
        validate_recording(&file)?;
        eprintln!("Recording to {}", path.display());
        Some(file)
    } else {
        None
    };
    let mut used = match stream.as_ref() {
        Some(file) => file.metadata()?.len(),
        None => recording_size(output)?,
    };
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
        let rotate =
            output_file.is_none() && (stream.is_none() || current_size + size > segment_bytes);
        let mut prefix = Vec::new();
        if rotate || sequence == 0 {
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
    fn selected_file_appends_runs_and_respects_its_own_limit() {
        let dir = std::env::temp_dir().join(format!("loa-recorder-test-{}", new_id().unwrap()));
        let path = dir.join("selected recording.jsonl");
        check_destination(&dir, Some(&path)).unwrap();
        assert!(!dir.exists());
        record_segments(&dir, Some(&path), 100_000, Some(2), 100_000, 1).unwrap();
        let original = fs::read(&path).unwrap();
        let full = original.len() as u64;
        record(&dir, Some(&path), 300_000, Some(1), full).unwrap();
        assert_eq!(fs::read(&path).unwrap(), original);
        record(&dir, Some(&path), 300_000, Some(1), full + 100_000).unwrap();
        let data = fs::read_to_string(&path).unwrap();
        assert!(data.as_bytes().starts_with(&original));
        let rows: Vec<Value> = data
            .lines()
            .map(|s| serde_json::from_str(s).unwrap())
            .collect();
        assert_eq!(rows.len(), 5);
        assert_eq!(rows[0]["interval_ns"], 100_000);
        assert_eq!(rows[3]["interval_ns"], 300_000);
        assert_eq!(rows[2]["sequence"], 1);
        assert_eq!(rows[4]["sequence"], 0);
        assert_ne!(rows[0]["run_id"], rows[3]["run_id"]);
        assert_eq!(rows[0]["device_id"], rows[3]["device_id"]);
        let mut file = OpenOptions::new().append(true).open(&path).unwrap();
        file.write_all(b"{\"type\":\"samp").unwrap();
        let torn = fs::read(&path).unwrap();
        assert!(check_destination(&dir, Some(&path)).is_err());
        assert!(record(&dir, Some(&path), 100_000, Some(1), 100_000).is_err());
        assert_eq!(fs::read(&path).unwrap(), torn);
        fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn selected_file_rejects_unrelated_data_and_symlinks() {
        let dir = std::env::temp_dir().join(format!("loa-recorder-test-{}", new_id().unwrap()));
        fs::create_dir(&dir).unwrap();
        let path = dir.join("notes.jsonl");
        let link = dir.join("alias.jsonl");
        fs::write(&path, b"{\"notes\":true}\n").unwrap();
        std::os::unix::fs::symlink(&path, &link).unwrap();
        for destination in [&path, &link] {
            assert!(check_destination(&dir, Some(destination)).is_err());
            assert!(record(&dir, Some(destination), 100_000, Some(1), 100_000).is_err());
        }
        assert_eq!(fs::read(&path).unwrap(), b"{\"notes\":true}\n");
        assert!(!dir.join(".device-id").exists());
        fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn clock_reports_missed_intervals() {
        let mut clock = RecordingClock::new(1_000_000).unwrap();
        std::thread::sleep(std::time::Duration::from_millis(10));
        assert!(clock.missed_intervals().unwrap().unwrap() >= 1);
    }

    #[test]
    fn rotated_segments_keep_run_and_sequence() {
        let dir = std::env::temp_dir().join(format!("loa-recorder-test-{}", new_id().unwrap()));
        record_segments(&dir, None, 1_000_000, Some(2), 1_000_000, 1).unwrap();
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
