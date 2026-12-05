# Storage and machine logs

The current firmware supports serial data collection and writes event logs to a provisioned FAT12 volume in the W25Q64 flash. USB Mass Storage and the serial format command remain pending.

| Data | How to collect or retrieve it |
| --- | --- |
| Live timestamped events | Use `monitor.py` option **4**, or have an IoT module read USB CDC or the `Serial2` UART. |
| Messages captured during a TUI session | Use `monitor.py` option **27** while that session is open. |
| Machine-status samples | Use `monitor.py` option **5**, or run `gui.py`. Both write to `machine_status.csv` on the host. |

An IoT gateway can collect the live UART stream and store it on the gateway. Retrieving existing FAT12 files from this build requires reading the external SPI flash with a programmer.

## W25Q64 layout for new provisioning

The board schematic connects W25Q64 U7 to SPI1. Chip select is PA4, SCK is PA5, MISO is PA6, and MOSI is PA7. The chip provides 8 MiB of address space.

| Byte range (start inclusive, end exclusive) | Size | Purpose |
| --- | ---: | --- |
| `0x000000`–`0x700000` | 7 MiB | FAT12 event-log volume, starting at logical sector 0 |
| `0x700000`–`0x780000` | 512 KiB | Reserved for device configuration |
| `0x780000`–`0x800000` | 512 KiB | Reserved for Energy Agent data |

Use 512-byte logical sectors and eight sectors per cluster to keep this volume within FAT12's cluster limit. The firmware block device caps access at 14,336 logical sectors, with the same 7 MiB boundary enforced for erase operations. A future USB Mass Storage interface must enforce that boundary and provide exclusive access before exposing the volume.

For a blank test chip, create a 7 MiB FAT12 image on a host with `dosfstools` and program that image at external flash offset zero using an SPI programmer. ST-Link installs the STM32 firmware.

```sh
truncate -s 7M davinci-log.img
mkfs.fat -F 12 -S 512 -s 8 -n DAVINCILOG davinci-log.img
fsck.fat -vn davinci-log.img
```

## Files and retention

Each line is the controller RTC's local timestamp followed by a space and the event message, for example `2026-12-05T14:02:31 start filling chiller bucket`. The logger uses LF line endings and names files `YYYYMMDD.LOG`. It replaces embedded carriage returns and newlines with spaces and caps the stored message at 491 bytes. The high-frequency loop diagnostic is sampled once per minute on disk. Serial output keeps its existing rate and format.

The logger queues four batches of up to 512 bytes each and starts flushing when a second batch is queued or when the oldest batch has waited 15 seconds. It only starts staging a batch or erasing a block outside active dispensing. Asynchronous page programming and read-back verification run in separate main-loop iterations. If the queue fills, new lines are dropped from disk logging. A nearly full volume can reclaim the oldest daily log older than the active date. If space cannot be reclaimed, that batch can be dropped.

The firmware accepts the `DAVINCILOG` label with the geometry above and never formats the chip automatically. Absent or invalid media stays in serial-only mode. Failed SPI writes disable disk logging for the current boot. Flash updates are in-place. A power cut during a block update can lose a batch or require filesystem repair. Back up logs before any repair.

This layout applies to newly provisioned media. For a previously deployed controller, back up the full chip and verify the existing partition boundaries before enabling writes. A FAT boot sector alone cannot identify where legacy configuration or Energy Agent data resides. Missing, unformatted, or unrecognized media should continue in serial-only mode.

Firmware reference: [event output](../src/main.cpp).
