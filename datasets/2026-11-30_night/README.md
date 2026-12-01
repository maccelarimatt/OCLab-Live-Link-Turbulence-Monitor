# Overnight laser-link recording, 30 November to 1 December 2026

An 11.6-hour recording from the Wits Optical Communications Lab free-space laser link in Johannesburg, with weather measured at the station. This is the first night recorded in **continuous mode**: the digitiser sampled without stopping and every sample is kept, in one-second blocks that join end to end with no gaps. The two earlier nights were burst-mode recordings that miss about 10 % of the time. Read the limitations below before using it, in particular the two long stretches of weak signal.

| | |
|---|---|
| Recording | 2026-11-30 18:07:58 to 2026-12-01 05:42:31 UTC (20:07 to 07:42 local, SAST = UTC+2) |
| Captures | 41,671 one-second blocks in 12 hourly sessions (the last one 35 minutes long), recorded back to back as one continuous segment: no gaps, no missing samples |
| Link | 532 nm continuous-wave laser, 150 m to a mirror and 150 m back (300 m path) |
| Detector | Thorlabs PDP90A lateral-effect position sensor: X, Y and SUM outputs |
| Digitiser | Hantek 6254BC USB oscilloscope, 8-bit, 25 kS/s sampled continuously (ROLL mode), 1 V/div |
| Stored data | Low-pass filtered (flat to 400 Hz, at least 60 dB down from 500 Hz) and decimated to 1,000 samples/s per channel, 1,000 samples per block |
| Weather | Raspberry Pi Pico W station: cup anemometer (10 Hz), BMP280 pressure and temperature, DHT11 humidity, light sensor (1 Hz) |

Calibration and weather-station firmware (v3.2) were the same as on the nights of 11 and 19 November. The recorder ran the new continuous acquisition (archive schema 4, driver revision `e1bb04d`), so the stored rate (1,000 rather than 2,500 samples/s) and band (0 to 400 Hz rather than 0 to 1 kHz) differ from the earlier nights.

## Limitations

- **Beam lost for ten minutes.** From 18:21:13 to 18:31:52 UTC SUM was 0 V: no light reached the detector. The cause was not recorded (beam blocked or laser off). These blocks have no positions.
- **Two long stretches of weak signal.** SUM was about 3 V early in the evening. From about 20:20 UTC it fell gradually to below 0.2 V by 22:10 UTC, with many blocks at 0 V. At 23:03:37 UTC it came back abruptly, from about 0 to 2.4 V within one second. It then faded again from about 23:30 UTC, to 0.2 to 0.6 V between 01:40 and 03:00 UTC. The cause was not recorded. 99.9 % of measured block positions lie within 0.1 mm of the detector centre, so the beam did not walk off the detector. Where SUM is below 0.5 V, samples are not usable for position. In these stretches positions, wander and scintillation come from few samples of a weak signal.
- **Wander follows signal strength.** Measured wander rises and falls with SUM (per-minute Spearman ρ = 0.35 for X and 0.62 for Y before first light). Part of the apparent wander change through the night is therefore the change in signal, not in the air. Keep this in mind when reading graph 08.
- **Detector saturation.** The PDP90A saturates when SUM exceeds 4 V. Before first light only 2 % of samples were saturated, three quarters of them in the first 35 minutes, when SUM was close to the limit, and most of the rest just after 23:03 UTC. About 90 % of blocks before first light (28,213) have position and scintillation values. From 03:22:52 UTC daylight saturated the detector completely, and no positions exist after 03:25 UTC. Across the whole recording 22 % of samples were saturated.
- **Biased positions.** Where a block was partly saturated, position and scintillation use only its unsaturated samples, which are the moments of weaker signal. Treat them as indicative, especially before 18:45 UTC.
- **Daylight.** From first light (about 02:50 UTC) ambient light adds to the detector signal. The rise in SUM from 03:00 UTC is daylight, not the laser. No optical filter was fitted.
- **8-bit digitiser.** One scope step is 32 mV. Stored values keep sub-step resolution from the filtering. One step on X or Y is about 0.04 mm of position at SUM = 4 V.
- **Position scale** is from the PDP90A manual (10 mm sensor length, so 5 mm per unit of X/SUM). It has not been checked against a translation stage.
- **Timestamps** are host-computer UTC times. `host_started_ns` is the time of stored sample 0 of a block, from the scope's sample clock tied to the NTP-synchronised host clock using the smallest USB latency seen over the last minute. There is no hardware timestamp.
- **Anemometer.** A cup anemometer responds slowly (distance constant about 2 to 3 m), so wind statistics do not resolve turbulence. The zero was measured (3.72 mA at rest). The 30 m/s full-scale range is the sensor's nominal value and has not been checked against a reference.
- **Humidity** is from a DHT11 (±5 %RH). It stayed between 38 and 75 %RH. 63 of the 41,679 environment readings have no DHT11 value.
- **Temperature and light** are measured at the station, at one point. Light is an uncalibrated relative level.
- **Cn² is not measured** by any of these instruments.

The barometer read without dropouts all night, unlike on 19 to 20 November. Every pressure reading lies between 827.5 and 829.5 hPa.

## Files

| File | Contents | Size |
|---|---|---|
| `waveforms/<session>.h5` | Every stored sample of every block, one file per hourly session (12 files) | 74 MB |
| `captures.csv.gz` | One row per block: timestamps, voltage statistics, position, wander, scintillation index, quality fractions, continuity fields and the weather associated with that block | 6 MB |
| `weather.csv.gz` | Every weather sample: `kind` = `W` (wind, 10 Hz) or `E` (environment, 1 Hz), including the raw line from the station | 11 MB |
| `sessions.json` | Session records with the full settings, calibration, filter design and weather-station metadata | 0.1 MB |
| `plots/` | Eight graphs of the night (01 to 08) and an animation (09), plus `wander_xy_per_capture.csv.gz` | 7 MB |
| `checksums.sha256` | SHA-256 of the data files; check with `sha256sum -c checksums.sha256` | |

All waveform data is lossless with respect to the recorder's archive: each HDF5 file was read back and compared with the archive when it was written.

### Waveform files (HDF5)

| Dataset | Shape | Meaning |
|---|---|---|
| `codes` | (blocks, 4, 1000) int16 | Scope ADC codes × 64 about mid-scale, after filtering and decimation |
| `clipped` | (blocks, 1000) bool | True where an X, Y or SUM sample under the filter reached the scope's limits |
| `capture_id` | (blocks,) int64 | Matches `capture_id` in `captures.csv.gz` |
| `host_started_ns`, `host_received_ns` | (blocks,) int64 | Host UTC time in nanoseconds of stored sample 0 of the block, and when the block was received |
| `segment`, `block_index` | (blocks,) int64 | Blocks with the same `segment` and consecutive `block_index` are back to back with no missing samples |
| `gap_before_s` | (blocks,) float64 | Time lost before the block when the stream restarted; empty (NaN) throughout this night |

File attributes give `store_rate_hz` (1000), `t0_s` (0), `continuous` (true), `volts_per_count` (one per channel), the channel mapping (`x_channel` = 1, `y_channel` = 2, `sum_channel` = 3; channel 4 was unconnected and is a zero reference) and the full session metadata as JSON.

- Volts = `codes × volts_per_count[channel]`. No offsets are subtracted.
- Sample `k` of a block is at `host_started_ns + k / store_rate_hz`.
- The whole night is segment 1, so the blocks of all 12 files, in `block_index` order, form one continuous 1 kHz series of 41.7 million samples per channel.
- Position in mm = `5 × X / SUM` and `5 × Y / SUM`, valid only where SUM is between 0.5 V and 4.0 V and `clipped` is false.

```python
import glob
import h5py, numpy as np, pandas as pd

parts = []
for path in sorted(glob.glob("waveforms/*.h5")):
    with h5py.File(path) as f:
        volts = f["codes"][:, :3].astype(np.float32) * f.attrs["volts_per_count"][:3, None].astype(np.float32)
        parts.append(volts.transpose(1, 0, 2).reshape(3, -1))   # join blocks end to end
x, y, total = np.concatenate(parts, axis=1)              # one 1 kHz series per channel, 0.5 GB

captures = pd.read_csv("captures.csv.gz")
weather = pd.read_csv("weather.csv.gz")
wind = weather[weather.kind == "W"]
env = weather[weather.kind == "E"]
```

MATLAB (`h5read`), Julia (`HDF5.jl`) and R (`rhdf5`) read the same files.

## How this was produced

The recorder and its documentation are in this repository. The README there describes the acquisition, the anti-alias filter and every column. This folder was written by:

```sh
python tools/export_dataset.py --data-dir data --out datasets/2026-11-30_night --from 2026-11-30T17:00 --to 2026-12-01T08:00
```

The graphs in `plots/` show one-minute values over the whole night.

Graphs 01 to 05 come from the recorder's archive, drawn the same way as for the earlier nights. Graphs 06 to 09 and `plots/wander_xy_per_capture.csv.gz` were made afterwards with:

```sh
python tools/plot_wander_weather.py datasets/2026-11-30_night
python tools/animate_beam_wander.py datasets/2026-11-30_night
```

- `06_sum_wind_light.png`: SUM signal, wind speed and light level.
- `07_wander_xy_weather.png`: beam wander in X and Y separately, with every weather measurement.
- `08_wander_vs_weather.png`: wander X and Y against wind speed and air temperature, one dot per minute before first daylight, coloured by time of night.
- `09_beam_wander.gif`: a 10-second loop of the beam tracing its path on the detector through the night, as a fading line coloured by received SUM, with the SUM signal over the night below.

Wander X and Y here are the standard deviations of 5·X/SUM and 5·Y/SUM within each block, from the stored 0 to 400 Hz waveforms, for blocks with at least 50 unsaturated samples. They come out at about 0.4 times the recorder's `wander_rms` (radial, full 25 kS/s band), which also includes digitiser noise up to 12.5 kHz, so do not compare the two directly. Because this night's stored band is 0 to 400 Hz rather than 0 to 1 kHz, its wander and scintillation values are not directly comparable with the earlier nights either.

## Reuse

Reuse terms have not been specified. Contact the Wits Optical Communications Lab before reusing or redistributing this data.
