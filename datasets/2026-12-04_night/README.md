# Overnight laser-link recording, 4 to 5 December 2026

A 13.7-hour continuous recording from the Wits Optical Communications Lab free-space laser link in Johannesburg, with weather measured at the station. Like the night of 30 November, it was recorded in **continuous mode**: every sample is kept, in one-second blocks that join end to end with no gaps. **The link carried usable signal for only the first five hours.** The received signal changed abruptly at 18:00 UTC, faded with growing dropouts from about 20:00 UTC, and was dark from 22:24 UTC until daylight. Read the limitations below before using it.

| | |
|---|---|
| Recording | 2026-12-04 17:23:42 to 2026-12-05 07:03:22 UTC (19:23 to 09:03 local, SAST = UTC+2) |
| Captures | 49,180 one-second blocks in 14 hourly sessions (the last one 40 minutes long), recorded back to back as one continuous segment: no gaps, no missing samples |
| Usable link signal | 17:23 to about 22:24 UTC; 10,295 of the 33,978 blocks before first light (30 %) have a beam position |
| Link | 532 nm continuous-wave laser, 150 m to a mirror and 150 m back (300 m path) |
| Detector | Thorlabs PDP90A lateral-effect position sensor: X, Y and SUM outputs |
| Digitiser | Hantek 6254BC USB oscilloscope, 8-bit, 25 kS/s sampled continuously (ROLL mode), 1 V/div |
| Stored data | Low-pass filtered (flat to 400 Hz, at least 60 dB down from 500 Hz) and decimated to 1,000 samples/s per channel, 1,000 samples per block |
| Weather | Raspberry Pi Pico W station: cup anemometer (10 Hz), BMP280 pressure and temperature, DHT11 humidity, light sensor (1 Hz) |

Recorder settings, calibration and weather-station firmware (v3.2) were identical to the night of 30 November.

## Course of the night

| UTC | SAST | What the detector saw |
|---|---|---|
| 17:23 to 17:35 | 19:23 to 19:35 | SUM at or near the 4 V limit: two thirds of samples saturated |
| 17:45:35 to 17:48:19 | 19:45 to 19:48 | SUM 0 V: no light on the detector for 2.7 minutes |
| 17:48 to 18:00 | 19:48 to 20:00 | Steady: SUM about 3.6 V, scintillation index about 0.002 |
| about 18:00 | about 20:00 | Abrupt change within a minute: mean SUM fell from about 3.6 V to about 1 V, and the measured position moved about 0.2 mm toward −Y |
| 18:00 to 20:00 | 20:00 to 22:00 | SUM swung between 0 and 4 V within each minute, with frequent short dropouts to 0 V; scintillation index about 0.05 |
| 20:00 to 22:24 | 22:00 to 00:24 | SUM faded and the dropouts grew longer, until SUM was 0 V most of the time |
| 22:24 to 02:45 | 00:24 to 04:45 | Dark: SUM 0 V except for 21 isolated seconds above 0.1 V between 22:47 and 23:52 UTC |
| from 02:49 | from 04:49 | First daylight. The rise in SUM is daylight, not the laser |
| from 03:23:54 | from 05:23 | Detector saturated completely by daylight. No positions after 03:24 UTC |

The cause of the change at 18:00 and of the loss of signal was not recorded. The weather station shows nothing that would explain them: it was calm (mean wind 0.4 m/s, never above 2.3 m/s) and dry (humidity 29 to 69 %RH before first light, so no fog), and pressure changed smoothly.

## Limitations

- **Most of the night has no link signal.** After 22:24 UTC SUM is 0 V, so those blocks are dark-detector data, useful only as a zero reference. Positions, wander and scintillation exist almost only for 17:23 to 22:24 UTC.
- **Two different link conditions.** Treat 17:23 to 18:00 and 18:00 to 22:24 UTC as separate conditions, not one night of gradually changing turbulence. Before 18:00 the detector was often saturated, so only 519 blocks in that half hour have a stored-waveform wander value.
- **Recorder `wander_rms` overstates the change at 18:00.** The recorder's `wander_rms` (radial, full 25 kS/s band) rose from about 0.07 to 0.18 mm at 18:00 UTC. Radial wander in the stored 0 to 400 Hz band rose only from 0.037 to 0.050 mm, mostly in Y. Most of the rise in `wander_rms` is digitiser noise in X/SUM and Y/SUM, magnified by the weaker SUM (median 3.5 V before, 0.9 V after). Use the band-limited wander in `plots/wander_xy_per_capture.csv.gz` for this night.
- **Weak, broken signal.** From 18:00 UTC many blocks are partly below 0.5 V. Their position, wander and scintillation come from the remaining samples. In blocks with short dropouts, scintillation includes the dropouts themselves.
- **Detector saturation.** The PDP90A saturates when SUM exceeds 4 V. Before first light 2.8 % of samples were saturated, nearly all of them before 18:00 UTC. Across the whole recording 29 % were saturated, mostly from daylight.
- **Biased positions.** Where a block was partly saturated, position and scintillation use only its unsaturated samples, which are the moments of weaker signal. Treat them as indicative, especially before 18:00 UTC.
- **Daylight.** From first light (02:49 UTC) ambient light adds to the detector signal. No optical filter was fitted.
- **Station in the sun after sunrise.** After about 04:30 UTC the station's temperature rose to 40 °C (BMP280) and 37 °C (DHT11), which is likely the sensors heating in direct sun rather than the air. Do not use temperature or humidity after sunrise as air values.
- **Humidity** is from a DHT11 (±5 %RH). It fell below 20 %RH from 04:36 UTC, read 1 %RH from about 05:40 UTC, and from 05:49 UTC returned almost no humidity (4,418 of the 4,461 readings to the end are empty; 99 more empty readings are scattered through the night). Its temperature kept reading.
- **8-bit digitiser.** One scope step is 32 mV. Stored values keep sub-step resolution from the filtering. One step on X or Y is about 0.04 mm of position at SUM = 4 V, and proportionally more at lower SUM.
- **Position scale** is from the PDP90A manual (10 mm sensor length, so 5 mm per unit of X/SUM). It has not been checked against a translation stage.
- **Timestamps** are host-computer UTC times. `host_started_ns` is the time of stored sample 0 of a block, from the scope's sample clock tied to the NTP-synchronised host clock using the smallest USB latency seen over the last minute. There is no hardware timestamp.
- **Anemometer.** A cup anemometer responds slowly (distance constant about 2 to 3 m), so wind statistics do not resolve turbulence, and this calm night was near the bottom of its range. The zero was measured (3.72 mA at rest). The 30 m/s full-scale range is the sensor's nominal value and has not been checked against a reference.
- **Light** is measured at the station, at one point, and is an uncalibrated relative level.
- **Cn² is not measured** by any of these instruments.

The barometer read without dropouts or corrupted values (one empty reading in 49,193).

## Files

| File | Contents | Size |
|---|---|---|
| `waveforms/<session>.h5` | Every stored sample of every block, one file per hourly session (14 files) | 110 MB |
| `captures.csv.gz` | One row per block: timestamps, voltage statistics, position, wander, scintillation index, quality fractions, continuity fields and the weather associated with that block | 5 MB |
| `weather.csv.gz` | Every weather sample: `kind` = `W` (wind, 10 Hz) or `E` (environment, 1 Hz), including the raw line from the station | 12 MB |
| `sessions.json` | Session records with the full settings, calibration, filter design and weather-station metadata | 0.1 MB |
| `plots/` | Eight graphs of the night (01 to 08) and an animation (09), plus `wander_xy_per_capture.csv.gz` | 5 MB |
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
- The whole night is segment 1, so the blocks of all 14 files, in `block_index` order, form one continuous 1 kHz series of 49.2 million samples per channel.
- Position in mm = `5 × X / SUM` and `5 × Y / SUM`, valid only where SUM is between 0.5 V and 4.0 V and `clipped` is false.

```python
import glob
import h5py, numpy as np, pandas as pd

parts = []
for path in sorted(glob.glob("waveforms/*.h5")):
    with h5py.File(path) as f:
        volts = f["codes"][:, :3].astype(np.float32) * f.attrs["volts_per_count"][:3, None].astype(np.float32)
        parts.append(volts.transpose(1, 0, 2).reshape(3, -1))   # join blocks end to end
x, y, total = np.concatenate(parts, axis=1)              # one 1 kHz series per channel, 0.6 GB

captures = pd.read_csv("captures.csv.gz", low_memory=False)
link = captures[captures.host_started_utc < "2026-12-04T22:24"]   # the part with link signal
weather = pd.read_csv("weather.csv.gz")
wind = weather[weather.kind == "W"]
env = weather[weather.kind == "E"]
```

MATLAB (`h5read`), Julia (`HDF5.jl`) and R (`rhdf5`) read the same files.

## How this was produced

The recorder and its documentation are in this repository. The README there describes the acquisition, the anti-alias filter and every column. This folder was written by:

```sh
python tools/export_dataset.py --data-dir data --out datasets/2026-12-04_night --from 2026-12-04T16:00 --to 2026-12-05T08:00
```

The graphs in `plots/` show one-minute values over the whole night.

Graphs 01 to 05 come from the recorder's archive, drawn the same way as for the earlier nights. Graphs 06 to 09 and `plots/wander_xy_per_capture.csv.gz` were made afterwards with:

```sh
python tools/plot_wander_weather.py datasets/2026-12-04_night
python tools/animate_beam_wander.py datasets/2026-12-04_night
```

- `06_sum_wind_light.png`: SUM signal, wind speed and light level.
- `07_wander_xy_weather.png`: beam wander in X and Y separately, with every weather measurement.
- `08_wander_vs_weather.png`: wander X and Y against wind speed and air temperature, one dot per minute before first daylight, coloured by time of night. Almost all of these minutes are 18:00 to 22:24 UTC.
- `09_beam_wander.gif`: a 10-second loop of the beam tracing its path on the detector through the night, as a fading line coloured by received SUM, with the SUM signal over the night below. Dark stretches are skipped.

Wander X and Y here are the standard deviations of 5·X/SUM and 5·Y/SUM within each block, from the stored 0 to 400 Hz waveforms, for blocks with at least 50 unsaturated samples. This night they come out at about 0.3 times the recorder's `wander_rms`, which also includes digitiser noise up to 12.5 kHz, so do not compare the two directly. Only the night of 30 November shares this 0 to 400 Hz band. Wander and scintillation from the burst-mode nights (0 to 1 kHz) are not directly comparable.

## Reuse

Reuse terms have not been specified. Contact the Wits Optical Communications Lab before reusing or redistributing this data.
