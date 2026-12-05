# Storage and machine logs

The firmware supports serial data collection and writes event logs to a provisioned FAT12 volume in the W25Q64 flash. A USB host can copy the logs through a read-only Mass Storage interface alongside USB CDC. The serial format command remains pending.

| Data | How to collect or retrieve it |
| --- | --- |
| Live timestamped events | Use `monitor.py` option **4**, or have an IoT module read USB CDC or the `Serial2` UART. |
| Messages captured during a TUI session | Use `monitor.py` option **27** while that session is open. |
| Machine-status samples | Use `monitor.py` option **5**, or run `gui.py`. Both write to `machine_status.csv` on the host. |

An IoT gateway can collect the live UART stream or copy stored log files using USB host support.

## W25Q64 layout for new provisioning

The board schematic connects W25Q64 U7 to SPI1. Chip select is PA4, SCK is PA5, MISO is PA6, and MOSI is PA7. The chip provides 8 MiB of address space.

| Byte range (start inclusive, end exclusive) | Size | Purpose |
| --- | ---: | --- |
| `0x000000`–`0x700000` | 7 MiB | FAT12 event-log volume, starting at logical sector 0 |
| `0x700000`–`0x780000` | 512 KiB | Reserved for device configuration |
| `0x780000`–`0x800000` | 512 KiB | Reserved for Energy Agent data |

Use 512-byte logical sectors and eight sectors per cluster to keep this volume within FAT12's cluster limit. Firmware and USB Mass Storage both cap access at 14,336 logical sectors. The erase driver enforces the same 7 MiB boundary.

For a blank test chip, create a 7 MiB FAT12 image on a host with `dosfstools` and program that image at external flash offset zero using an SPI programmer. ST-Link installs the STM32 firmware.

```sh
truncate -s 7M davinci-log.img
mkfs.fat -F 12 -S 512 -s 8 -n DAVINCILOG davinci-log.img
fsck.fat -vn davinci-log.img
```

## Files and retention

Each line is the controller RTC's local timestamp followed by a space and the event message, for example `2026-12-05T14:02:31 start filling chiller bucket`. The logger uses LF line endings and names files `YYYYMMDD.LOG`. It replaces embedded carriage returns and newlines with spaces and caps the stored message at 491 bytes. The high-frequency loop diagnostic is sampled once per minute on disk. Serial output keeps its existing rate and format.

The logger queues four batches of up to 512 bytes each and starts flushing when a second batch is queued or when the oldest batch has waited 15 seconds. It only starts staging a batch or erasing a block outside active dispensing. Asynchronous page programming and read-back verification run in separate main-loop iterations. If the queue fills, new lines are dropped from disk logging. A nearly full volume can reclaim the oldest daily log older than the active date. If space cannot be reclaimed, that batch can be dropped.

## USB host access

When a host probes for a volume, the controller finishes any in-progress flash update before granting read-only access. While the host owns the volume, serial continues and the controller queues disk events in RAM. Use the operating system's **Eject** action to send SCSI eject and resume disk writes. An unmount or cable removal without SCSI eject can leave logging paused until controller restart. The board schematic has no separate VBUS sense input, and USB suspend alone does not establish that the host has stopped using the filesystem.

## Machine-learning records

In addition to the original text events, the disk log contains the following comma-separated records after the timestamp. Serial output keeps its existing behavior.

| Record | Fields in order |
| --- | --- |
| `SAMPLE` | Mode, dispensing flag (0 or 1), cold NTC, hot NTC, NTC3. Temperatures are in tenths of a degree Celsius, with `-1000` representing the controller's unavailable reading. Sampled every 60 seconds. |
| `MODE` | New mode. Logged when the main loop observes a change. |
| `DISPENSE_START` | Water type, mode. Logged on a dispense opening transition. |
| `DISPENSE_STOP` | Water type, elapsed milliseconds, measured volume in tenths of a milliliter. Logged when dispense statistics are recorded. |

Water types 0–3 are sparkling, cold, alkaline, and hot. Modes 0–9 are manual, autofill, calibrate, configuration, chiller bucket refill, hot tank configuration, chiller bucket configuration, thirty-second mode, safety, and hot water dispense. The RTC timestamp has no timezone. Gaps can occur when the queue fills, the clock is invalid, or the controller loses power. Match start and stop records by order and water type, and treat missing partners as incomplete observations.

The firmware accepts the `DAVINCILOG` label with the geometry above and never formats the chip automatically. Absent or invalid media stays in serial-only mode. Failed SPI writes disable disk logging for the current boot. Flash updates are in-place. A power cut during a block update can lose a batch or require filesystem repair. Back up logs before any repair.

Run `sh test/host_event_log/run.sh` to exercise image-based logging, USB ownership transitions, retention, and an interrupted write. A clean filesystem check after an interrupted write does not guarantee the log contents survived.

This layout applies to newly provisioned media. For a previously deployed controller, back up the full chip and verify the existing partition boundaries before enabling writes. A FAT boot sector alone cannot identify where legacy configuration or Energy Agent data resides. Missing, unformatted, or unrecognized media should continue in serial-only mode.

Firmware reference: [event output](../src/main.cpp).
