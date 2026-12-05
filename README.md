# DaVinci 20 Plus Controller Firmware

This repository contains the STM32 firmware and service tools for the DrinkStation DaVinci 20 Plus dispenser. The controller handles water dispensing, temperature regulation, machine safety, and the on-device Energy Agent. A service computer or external IoT module can read status and events over serial.

## Build and connect

The PlatformIO environment `genericSTM32F103RC` targets the STM32F103RC with the Arduino Maple core. Upload and debugging use ST-Link.

```sh
pio run -e genericSTM32F103RC
pio run -e genericSTM32F103RC -t upload
pio device monitor --baud 115200
```

Install PlatformIO before building. PlatformIO resolves the dependencies declared in [platformio.ini](platformio.ini). The [lib/](lib/) directory includes the FlowMeter and ErriezDS1302 RTC libraries. Use the serial device assigned by your host when opening a monitor.

## Machine control

| Function | What the controller handles |
| --- | --- |
| Dispensing | Cold, hot, sparkling, and alkaline water. Manual and preset-volume dispensing use buttons, valves, and flow-meter feedback. |
| Thermal control | Chiller compressor and agitator pump, hot tank, and NTC temperature readings. Both thermal systems have configurable operating ranges. |
| Operating modes | Manual, autofill, calibration, configuration, chiller refill, hot-water dispense, and safety. |
| Protection and service | Water-level and flow checks, dispense timeouts, hot-water safety, filter-life tracking, and status reporting. |
| Clock and schedules | RTC, time-zone offset, daylight saving, business schedule, and sleep settings. |

[src/main.cpp](src/main.cpp) coordinates machine state and serial commands. The control modules in [src/](src/) implement dispensing, valves, temperature sensing, thermal control, and filter status. [src/EventLog.cpp](src/EventLog.cpp) connects event logging to the W25Q64 driver.

## Serial communication

Service hosts can use USB CDC or the controller's `Serial2` UART at 115200 baud. Send newline-terminated JSON commands. Status and test requests can be interleaved with timestamped event lines, so a client should parse JSON responses separately from text logs.

```json
{"command":"get_status"}
```

| Purpose | Example commands |
| --- | --- |
| Diagnostics | `get_status`, `get_temp`, `get_hottank_info` |
| Clock and schedule | `set_datetime`, `set_timezone_offset`, `set_dst_config`, `get_business_mode`, `set_business_schedule` |
| Thermal and Energy Agent policy | `setchillerbucketmin`, `sethottankmax`, `get_energy_policy`, `set_energy_policy`, `set_energy_enabled` |

## Energy Agent

The firmware runs separate online logistic regression models for the chiller and hot-water tank. Each uses ten weights for a bias, sine and cosine of time of day, and one indicator for each weekday. Dispense events accumulate in five-minute buckets. Once the lookahead is available, the model labels each bucket by whether demand for that resource occurred in the following six buckets and updates its weights using stochastic gradient descent with L2 regularization.

Each model estimates the chance of a dispense in the next 30 minutes. The policy adjusts its thresholds during the configured business-hours window and chooses an intent for each resource independently.

| Intent | Chiller preset | Hot-water preset |
| --- | --- | --- |
| `PEAK_PREP` | Coldest | Hottest |
| `NORMAL` | Default | Default |
| `ECO_IDLE` | Less Cold | Less Hot |
| `DEEP_IDLE` | Cold Saving | Hot Saving |

The presets supply the chiller target and deadband and the hot-water target. Disabling the agent restores the policy's normal targets while the models continue to learn. The firmware saves model weights and learning parameters in a reserved area of external flash, with an EEPROM write fallback when configured.

The `energy` telemetry includes the combined intent, current targets, deadband, and model weights. `p_next30m` is the chiller demand probability and `p_hot_next30m` is the hot-water demand probability. The terminal monitor uses the weights to generate its 24-hour forecast.

### Shadow Mode validation plan

The proposed validation uses an external power meter for actual kWh while a shadow controller estimates how the alternate policy would have behaved. The comparison reports measured and estimated kWh separately and tracks water temperatures and service readiness. This is a test plan for quantifying savings, and this repository does not report a measured savings result.

## FAT12 storage and machine logs

The controller also saves event lines to daily `YYYYMMDD.LOG` files when the W25Q64 contains a provisioned `DAVINCILOG` FAT12 volume. USB exposes CDC and a read-only Mass Storage interface. Disk logging pauses while the host owns the volume and resumes on eject. See [storage and machine logs](docs/storage-and-logs.md) for provisioning, retrieval, retention, and the log format.

## Service tools and IoT integration

### `monitor.py` (terminal UI)

From the repository directory, install the Python dependencies and open the controller's serial port. Replace `/dev/ttyUSB0` with the port assigned by your host. Close any other application using the same port before connecting.

```sh
python3 -m pip install pyserial requests matplotlib
python3 monitor.py --port /dev/ttyUSB0 --baud 115200
```

| Menu | Operation |
| --- | --- |
| **1**, **2**, **3** | Read status once, poll live status, or open the live temperature graph. |
| **4**, **27** | Stream live serial output or review messages collected during this session. |
| **5** | Start or stop background status recording. |
| **6–13** | Restart the controller, read or change thermal settings, select a chiller preset, toggle the hot tank, or check its inactivity timer. See the menu discrepancy below. |
| **14–16** | Open the dispensing submenu, read autofill volumes, or restore their defaults. |
| **17–18** | Check or reset filter life. |
| **19–26** | Set or inspect the clock, time zone, and daylight saving, or manage sleep and hot-water safety. |
| **28–31** | Toggle business mode, edit its schedule, read the Energy Agent policy, or toggle the agent. |
| **32–35** | Show the 24-hour chiller or hot-water schedule as a table (**32**, **33**) or graph (**34**, **35**). |
| **36**, **37** | Request FAT12 format on firmware that supports it, or exit the monitor. |

The monitor waits about five seconds after opening the port. Enter a menu number and press Enter. Use `--timeout` to change the serial read timeout from its one-second default.

**Capture a service session.** Start with **1** to confirm status is coming back. Use **4** to watch timestamped events and raw JSON. Press `Ctrl+C` to return to the menu, then use **27** to review messages in memory. For a CSV of machine-status samples, use **5** to start one-second polling and **5** again to stop. The CSV is appended to `machine_status.csv` in the current working directory. Recording and live views share the same serial connection, so stop recording before starting a live view or sending other commands. Use **37** to stop recording and exit.

**Inspect the Energy Agent.** Use **30** to read the policy and **31** to switch its enabled state. Use **29** to enter comma-separated business days and same-day start and end times in `HH:MM` format. The prompts default to Monday through Friday, 08:00–18:00. Open **32–35** to inspect the hourly forecast for each thermal resource. The forecasts need the model weights returned by the controller.

**Menu discrepancy.** In this revision, the displayed temperature labels for **6–10** are shifted. The actual actions for **6**, **7**, **8**, **9**, and **10** are restart, read temperatures, read temperature settings, set chiller limits, and set hot-tank limits, respectively. The hot-tank preset handler is unreachable because both preset handlers use **11**. The active **11** handler opens the chiller presets.

**FAT12 access.** Copy files from the USB drive and use the operating system's eject action before unplugging. Provision a blank test chip with an external SPI programmer. See [storage and machine logs](docs/storage-and-logs.md).

### `gui.py` (desktop GUI)

1. Open a desktop session with Python, PySimpleGUI, and pyserial available. Connect the controller and close the terminal monitor if it is using the same port.
2. Check `SERIAL_PORT` near the top of `gui.py`. The default is `/dev/ttyUSB0` at 115200 baud. Edit the constant if your host assigned a different port.
3. Run `python3 gui.py` from the repository directory. The **Davinci Status** window opens when the initial `getmachinestatus` reply includes `totalDispenseVolumeSinceFilterReset`.
4. Watch the status values update as the GUI polls the controller. The GUI appends readings to `machine_status.csv` in the current working directory using the fields from the initial reply. Close the window to end polling.

If the GUI exits without opening a window, check the configured port and confirm the controller answers the legacy `getmachinestatus` command. The GUI displays and records machine status. Use the terminal monitor for live event logs, Energy Agent forecasts, and service commands.

### IoT module

An external gateway connected to `Serial2` can request machine status and forward JSON telemetry and live text logs to remote services.

In the proposed AquaMesh retrofit, an external gateway handles network connectivity and remote telemetry while the STM32 continues to handle time-sensitive machine control. Gateway firmware and the remote service are outside this repository.

### Other diagnostic scripts

- `getMachineStatus.py` and `getMachineStatusTB.py` read machine status.
- `getNTC.py` and `getNTC2.py` query NTC temperature readings.
- `setDateTime.py` sets the controller clock.

## Technical documentation

- [Serial protocol and telemetry](docs/serial-protocol.md)
- [FAT12 storage and log collection](docs/storage-and-logs.md)
- [Energy Agent model and validation](docs/energy-agent.md)
