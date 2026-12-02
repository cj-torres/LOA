use serde_json::{json, Map, Value};
use std::ffi::CStr;
use std::fs::{self, File};
use std::io::{self, BufRead, BufReader};
use std::mem::MaybeUninit;

fn invalid(message: &str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message)
}

fn release_field<'a>(release: &'a str, key: &str) -> Option<&'a str> {
    let value = release
        .lines()
        .filter_map(|line| line.split_once('='))
        .filter(|(name, _)| *name == key)
        .map(|(_, value)| value.trim())
        .next_back()?;
    // ID and VERSION_ID use filename-safe characters, optionally quoted.
    Some(
        value
            .strip_prefix('"')
            .and_then(|s| s.strip_suffix('"'))
            .or_else(|| value.strip_prefix('\'').and_then(|s| s.strip_suffix('\'')))
            .unwrap_or(value),
    )
}

pub fn machine_info() -> io::Result<Value> {
    let release = fs::read_to_string("/etc/os-release")
        .or_else(|_| fs::read_to_string("/usr/lib/os-release"))
        .unwrap_or_default();
    let mut info = MaybeUninit::<libc::utsname>::uninit();
    // uname initializes the entire structure on success and returns NUL-terminated fields.
    if unsafe { libc::uname(info.as_mut_ptr()) } != 0 {
        return Err(io::Error::last_os_error());
    }
    let info = unsafe { info.assume_init() };
    let architecture = unsafe { CStr::from_ptr(info.machine.as_ptr()) }.to_string_lossy();
    let kernel = unsafe { CStr::from_ptr(info.release.as_ptr()) }.to_string_lossy();
    let cpus = unsafe { libc::sysconf(libc::_SC_NPROCESSORS_ONLN) };
    let ticks = unsafe { libc::sysconf(libc::_SC_CLK_TCK) };
    if cpus <= 0 || ticks <= 0 {
        return Err(invalid("could not determine CPU count or tick rate"));
    }
    Ok(json!({
        "distro_id": release_field(&release, "ID"),
        "distro_version_id": release_field(&release, "VERSION_ID"),
        "kernel_release": kernel, "architecture": architecture,
        "logical_cpu_count": cpus, "cpu_ticks_per_second": ticks,
    }))
}

fn counter(text: &str) -> io::Result<u64> {
    text.parse().map_err(|_| invalid("invalid procfs counter"))
}

fn cpu_metrics(sample: &mut Map<String, Value>, stat: &str, load: &str) -> io::Result<()> {
    let mut fields = stat.split_whitespace();
    if fields.next() != Some("cpu") {
        return Err(invalid("expected aggregate counters in /proc/stat"));
    }
    // The kernel folds guest time into user/nice already.
    let modes = [
        "user", "nice", "system", "idle", "iowait", "irq", "softirq", "steal",
    ];
    for (index, mode) in modes.iter().enumerate() {
        let ticks = fields.next().map(counter).transpose()?;
        if index < 4 && ticks.is_none() {
            return Err(invalid("missing aggregate CPU counters"));
        }
        sample.insert(format!("cpu_{mode}_ticks"), json!(ticks));
    }
    let mut averages = load.split_whitespace();
    for name in ["load_1m", "load_5m", "load_15m"] {
        let average = averages
            .next()
            .and_then(|s| s.parse::<f64>().ok())
            .filter(|n| n.is_finite())
            .ok_or_else(|| invalid("invalid load average"))?;
        sample.insert(name.into(), json!(average));
    }
    Ok(())
}

fn memory_metrics(sample: &mut Map<String, Value>, meminfo: &str) -> io::Result<()> {
    for (field, metric) in [
        ("MemTotal:", "memory_total_bytes"),
        ("MemAvailable:", "memory_available_bytes"),
        ("SwapTotal:", "swap_total_bytes"),
        ("SwapFree:", "swap_free_bytes"),
    ] {
        let mut bytes = None;
        if let Some(reading) = meminfo.lines().find_map(|line| line.strip_prefix(field)) {
            let mut fields = reading.split_whitespace();
            let value = counter(
                fields
                    .next()
                    .ok_or_else(|| invalid("missing memory value"))?,
            )?;
            if fields.next() != Some("kB") {
                return Err(invalid("unexpected memory counter unit"));
            }
            bytes = Some(
                value
                    .checked_mul(1024)
                    .ok_or_else(|| invalid("memory counter overflow"))?,
            );
        }
        sample.insert(metric.into(), json!(bytes));
    }
    Ok(())
}

fn pressure_metrics(
    sample: &mut Map<String, Value>,
    resource: &str,
    readings: &str,
) -> io::Result<()> {
    for kind in ["some", "full"] {
        if resource == "cpu" && kind == "full" {
            continue; // System-wide CPU full is undefined.
        }
        let total = readings
            .lines()
            .find_map(|line| {
                let mut fields = line.split_whitespace();
                if fields.next() == Some(kind) {
                    fields.find_map(|s| s.strip_prefix("total="))
                } else {
                    None
                }
            })
            .map(counter)
            .transpose()?;
        sample.insert(format!("psi_{resource}_{kind}_us"), json!(total));
    }
    Ok(())
}

pub fn collect_sample() -> io::Result<Value> {
    let mut stat = String::new();
    BufReader::new(File::open("/proc/stat")?).read_line(&mut stat)?;
    let mut sample = Map::new();
    cpu_metrics(&mut sample, &stat, &fs::read_to_string("/proc/loadavg")?)?;
    memory_metrics(&mut sample, &fs::read_to_string("/proc/meminfo")?)?;
    for resource in ["cpu", "memory", "io"] {
        let readings = fs::read_to_string(format!("/proc/pressure/{resource}")).unwrap_or_default();
        pressure_metrics(&mut sample, resource, &readings)?;
    }
    Ok(Value::Object(sample))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn distribution_fields() {
        let debian = "ID=debian\nVERSION_ID=\"13\"";
        assert_eq!(release_field(debian, "ID"), Some("debian"));
        assert_eq!(release_field(debian, "VERSION_ID"), Some("13"));
        assert_eq!(
            release_field("ID=arch\nBUILD_ID=rolling", "VERSION_ID"),
            None
        );
    }

    #[test]
    fn v1_units_and_missing_counters() {
        let mut values = Map::new();
        cpu_metrics(&mut values, "cpu 30 5 6 100 2 3 4 1 20 2", "0.5 1.25 1.50").unwrap();
        memory_metrics(
            &mut values,
            "MemTotal: 2048 kB\nSwapTotal: 0 kB\nSwapFree: 0 kB",
        )
        .unwrap();
        pressure_metrics(&mut values, "cpu", "some total=12345\nfull total=0").unwrap();
        pressure_metrics(&mut values, "io", "some total=13\nfull total=0").unwrap();
        pressure_metrics(&mut values, "memory", "").unwrap();
        assert_eq!(
            Value::Object(values),
            json!({
                "cpu_user_ticks": 30, "cpu_nice_ticks": 5, "cpu_system_ticks": 6, "cpu_idle_ticks": 100,
                "cpu_iowait_ticks": 2, "cpu_irq_ticks": 3, "cpu_softirq_ticks": 4, "cpu_steal_ticks": 1,
                "load_1m": 0.5, "load_5m": 1.25, "load_15m": 1.5,
                "memory_total_bytes": 2097152, "memory_available_bytes": null,
                "swap_total_bytes": 0, "swap_free_bytes": 0, "psi_cpu_some_us": 12345,
                "psi_memory_some_us": null, "psi_memory_full_us": null,
                "psi_io_some_us": 13, "psi_io_full_us": 0,
            })
        );
    }
}
