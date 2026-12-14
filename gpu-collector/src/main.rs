use std::error::Error;
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use lexopt::prelude::*;
use nvml_wrapper::{Nvml, enum_wrappers::device::TemperatureSensor, error::NvmlError};
use sd_notify::NotifyState;
use serde::Serialize;
use tempfile::NamedTempFile;

type Result<T> = std::result::Result<T, Box<dyn Error>>;

const USAGE: &str = "Usage: server-status-gpu --output PATH [--device ID] [--interval SECONDS] [--once]\n\
                     Default device: 0000:01:00.0. Default interval: 3 seconds.";

struct Config {
    output: PathBuf,
    device: String,
    interval: Duration,
    once: bool,
}

impl Config {
    fn parse(mut args: lexopt::Parser) -> Result<Option<Self>> {
        let mut output = None;
        let mut device = String::from("0000:01:00.0");
        let mut seconds = 3.0;
        let mut once = false;

        while let Some(arg) = args.next()? {
            match arg {
                Long("output") => output = Some(PathBuf::from(args.value()?)),
                Long("device") => device = args.value()?.string()?,
                Long("interval") => seconds = args.value()?.parse::<f64>()?,
                Long("once") => once = true,
                Long("help") | Short('h') => return Ok(None),
                _ => return Err(arg.unexpected().into()),
            }
        }
        let interval = Duration::try_from_secs_f64(seconds)?;
        if interval < Duration::from_secs(1) {
            return Err("interval must be at least one second".into());
        }

        Ok(Some(Self {
            output: output.ok_or("--output is required")?,
            device,
            interval,
            once,
        }))
    }
}

#[derive(Serialize)]
struct Memory {
    used_bytes: u64,
    total_bytes: u64,
    percent: f64,
}

#[derive(Serialize)]
struct Gpu {
    gpu_name: String,
    gpu_uuid: String,
    gpu_percent: Option<u32>,
    gpu_temp_celsius: Option<u32>,
    gpu_power_watts: Option<f64>,
    gpu_power_limit_watts: Option<f64>,
    gpu_memory: Option<Memory>,
}

#[derive(Serialize)]
struct Snapshot<'a> {
    sampled_at: f64,
    gpu: Option<&'a Gpu>,
}

fn optional<T>(reading: std::result::Result<T, NvmlError>) -> Result<Option<T>> {
    match reading {
        Ok(value) => Ok(Some(value)),
        Err(NvmlError::NotSupported) => Ok(None),
        Err(error) => Err(error.into()),
    }
}

fn bounded(reading: std::result::Result<u32, NvmlError>, maximum: u32) -> Result<Option<u32>> {
    let value = optional(reading)?;
    if value.is_some_and(|value| value > maximum) {
        return Err("GPU metric out of range".into());
    }
    Ok(value)
}

fn watts(milliwatts: u32) -> f64 {
    (f64::from(milliwatts) / 10.0).round_ties_even() / 100.0
}

fn read_gpu(nvml: &Nvml, selector: &str) -> Result<Gpu> {
    let device = if let Ok(index) = selector.parse::<u32>() {
        nvml.device_by_index(index)?
    } else if selector.starts_with("GPU-") || selector.starts_with("MIG-") {
        nvml.device_by_uuid(selector)?
    } else {
        nvml.device_by_pci_bus_id(selector)?
    };

    let memory = optional(device.memory_info())?;
    let gpu_memory = if let Some(memory) = memory {
        if memory.total == 0 || memory.used > memory.total || memory.total > 1 << 40 {
            return Err("GPU memory bytes are invalid".into());
        }
        Some(Memory {
            used_bytes: memory.used,
            total_bytes: memory.total,
            percent: (1000.0 * memory.used as f64 / memory.total as f64).round_ties_even()
                / 10.0,
        })
    } else {
        None
    };

    Ok(Gpu {
        gpu_name: device.name()?.chars().take(128).collect(),
        gpu_uuid: device.uuid()?.chars().take(128).collect(),
        gpu_percent: bounded(device.utilization_rates().map(|rates| rates.gpu), 100)?,
        gpu_temp_celsius: bounded(device.temperature(TemperatureSensor::Gpu), 150)?,
        gpu_power_watts: bounded(device.power_usage(), 2_000_000)?.map(watts),
        gpu_power_limit_watts: bounded(device.power_management_limit(), 2_000_000)?.map(watts),
        gpu_memory,
    })
}

fn write_snapshot(output: &Path, gpu: Option<&Gpu>) -> Result<()> {
    let parent = output
        .parent()
        .filter(|path| !path.as_os_str().is_empty())
        .unwrap_or(Path::new("."));
    let mut file = NamedTempFile::new_in(parent)?;
    serde_json::to_writer(
        file.as_file_mut(),
        &Snapshot {
            sampled_at: SystemTime::now().duration_since(UNIX_EPOCH)?.as_secs_f64(),
            gpu,
        },
    )?;
    file.persist(output)?;
    Ok(())
}

fn run(config: Config) -> Result<()> {
    if !config.once {
        sd_notify::notify(false, &[NotifyState::Ready])?;
    }

    let mut nvml = None;
    let mut last_error = None;
    loop {
        let started = Instant::now();
        let reading = match &nvml {
            Some(nvml) => read_gpu(nvml, &config.device),
            None => Nvml::init()
                .map_err(Into::into)
                .and_then(|initialized| read_gpu(nvml.insert(initialized), &config.device)),
        };
        match reading {
            Ok(gpu) => {
                write_snapshot(&config.output, Some(&gpu))?;
                if last_error.take().is_some() {
                    eprintln!("NVIDIA telemetry recovered");
                }
            }
            Err(error) => {
                write_snapshot(&config.output, None)?;
                let message = error.to_string();
                if last_error.as_ref() != Some(&message) {
                    eprintln!("NVIDIA telemetry query unavailable ({message})");
                }
                last_error = Some(message);
                nvml = None;
            }
        }
        if config.once {
            return Ok(());
        }
        sd_notify::notify(false, &[NotifyState::Watchdog])?;
        std::thread::sleep(config.interval.saturating_sub(started.elapsed()));
    }
}

fn main() -> Result<()> {
    match Config::parse(lexopt::Parser::from_env())? {
        Some(config) => run(config),
        None => {
            println!("{USAGE}");
            Ok(())
        }
    }
}
