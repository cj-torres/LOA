mod record;
mod sensors;

use serde::{Deserialize, Serialize};
use std::{env, error::Error, fs, io, path::PathBuf, process::ExitCode, time::Duration};

const MIB: u64 = 1024 * 1024;
const HELP: &str = "\
loa-state-recorder [--config FILE] [--output DIR | --output-file FILE] [--max-mib MIB] [--interval SECONDS] [--count N]
Record passive Linux host measurements in local JSON Lines files.
By default settings are read from $XDG_CONFIG_HOME/loa-state-recorder/config.json
(~/.config when XDG_CONFIG_HOME is unset). Command-line options override settings.
Use --print-default-config to print default settings, or --check-config to validate the settings and destination.";

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Settings {
    output_directory: PathBuf,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    output_file: Option<PathBuf>,
    max_mib: u64,
    #[serde(default = "default_interval")]
    interval_seconds: f64,
}

fn default_interval() -> f64 {
    5.0
}

fn xdg_dir(variable: &str, fallback: &str) -> io::Result<PathBuf> {
    if let Some(path) = env::var_os(variable)
        .map(PathBuf::from)
        .filter(|p| p.is_absolute())
    {
        return Ok(path);
    }
    let home = env::var_os("HOME")
        .map(PathBuf::from)
        .filter(|p| p.is_absolute())
        .ok_or_else(|| {
            io::Error::new(io::ErrorKind::InvalidInput, "an absolute HOME is required")
        })?;
    Ok(home.join(fallback))
}

fn defaults() -> io::Result<Settings> {
    Ok(Settings {
        output_directory: xdg_dir("XDG_STATE_HOME", ".local/state")?.join("loa-state-recorder"),
        output_file: None,
        max_mib: 1024,
        interval_seconds: default_interval(),
    })
}

fn run() -> Result<(), Box<dyn Error>> {
    let mut config = None;
    let mut output = None;
    let mut output_file = None;
    let mut check = false;
    let mut max_mib = None;
    let mut interval = None;
    let mut count = None;
    let mut args = env::args().skip(1);
    while let Some(arg) = args.next() {
        let (name, inline_value) = arg
            .split_once('=')
            .map_or((arg.as_str(), None), |(k, v)| (k, Some(v)));
        let mut value = || {
            inline_value
                .map(str::to_owned)
                .or_else(|| args.next())
                .ok_or_else(|| format!("missing value for {name}"))
        };
        match name {
            "--help" | "-h" if inline_value.is_none() => {
                println!("{HELP}");
                return Ok(());
            }
            "--print-default-config" if inline_value.is_none() => {
                println!("{}", serde_json::to_string_pretty(&defaults()?)?);
                return Ok(());
            }
            "--config" => config = Some(PathBuf::from(value()?)),
            "--output" => output = Some(PathBuf::from(value()?)),
            "--output-file" => output_file = Some(PathBuf::from(value()?)),
            "--check-config" if inline_value.is_none() => check = true,
            "--max-mib" => max_mib = Some(value()?.parse::<u64>()?),
            "--interval" => interval = Some(value()?.parse::<f64>()?),
            "--count" => count = Some(value()?.parse::<u64>()?),
            _ => return Err(format!("unknown option {name}; see --help").into()),
        }
    }

    let explicit = config.is_some();
    let path = match config {
        Some(path) => path,
        None => xdg_dir("XDG_CONFIG_HOME", ".config")?.join("loa-state-recorder/config.json"),
    };
    let mut settings: Settings = match fs::read(&path) {
        Ok(bytes) => {
            serde_json::from_slice(&bytes).map_err(|e| format!("{}: {e}", path.display()))?
        }
        Err(e) if !explicit && e.kind() == io::ErrorKind::NotFound => defaults()?,
        Err(e) => return Err(format!("{}: {e}", path.display()).into()),
    };
    if !settings.output_directory.is_absolute() {
        return Err(format!(
            "{}: output_directory must be an absolute path",
            path.display()
        )
        .into());
    }
    match (output, output_file) {
        (Some(_), Some(_)) => return Err("choose either --output or --output-file".into()),
        (Some(directory), None) => {
            settings.output_directory = directory;
            settings.output_file = None;
        }
        (None, Some(file)) => settings.output_file = Some(env::current_dir()?.join(file)),
        (None, None) => (),
    }
    if let Some(file) = &settings.output_file {
        if !file.is_absolute() || file.file_name().is_none() {
            return Err("output_file must be an absolute file path".into());
        }
        settings.output_directory = file
            .parent()
            .ok_or("output_file needs a parent directory")?
            .to_owned();
    }
    let bytes = max_mib
        .unwrap_or(settings.max_mib)
        .checked_mul(MIB)
        .filter(|v| *v > 0)
        .ok_or("max_mib must be a positive, representable number of MiB")?;
    let duration = Duration::try_from_secs_f64(interval.unwrap_or(settings.interval_seconds))?;
    let interval_ns = u64::try_from(duration.as_nanos())?;
    if interval_ns == 0 || count == Some(0) {
        return Err("interval and count must be positive".into());
    }
    if check {
        record::check_destination(&settings.output_directory, settings.output_file.as_deref())?;
    } else {
        record::record(
            &settings.output_directory,
            settings.output_file.as_deref(),
            interval_ns,
            count,
            bytes,
        )?;
    }
    Ok(())
}

fn main() -> ExitCode {
    match run() {
        Ok(()) => ExitCode::SUCCESS,
        Err(error) => {
            eprintln!("loa-state-recorder: {error}");
            ExitCode::FAILURE
        }
    }
}
