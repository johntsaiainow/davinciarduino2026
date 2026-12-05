#include "EventLog.h"

#include "DateTime.h"
#include "LogFlash.h"

#include <Arduino.h>
#include <EventLogFiles.h>
#include <ff.h>
#include <diskio.h>

namespace {

constexpr uint32_t SectorSize = 512;
constexpr uint32_t SectorCount = LogFlash::VolumeSize / SectorSize;
static_assert(SectorCount == EventLog::UsbSectorCount, "USB capacity must match log volume");
constexpr size_t MaxDirtyBlocks = 6;
constexpr size_t BatchSize = 512;
constexpr size_t MaxBatches = 4;
constexpr uint32_t FlushInterval = 15000;

struct DirtyBlock {
    uint32_t offset;
    uint8_t bytes[LogFlash::EraseSize];
};

DirtyBlock dirty[MaxDirtyBlocks];
size_t dirtyCount = 0;
size_t committing = 0;
bool writing = false;
bool diskReady = false;
// Byte-sized state shared with the USB interrupt. Only service() grants access.
enum class UsbAccess : uint8_t { Firmware, Requested, Host, Ejected };
volatile UsbAccess usbAccess = UsbAccess::Firmware;
volatile bool mediaPresent = false;

struct Batch {
    uint32_t date;
    uint32_t started;
    size_t size;
    char bytes[BatchSize];
};

Batch batches[MaxBatches];
size_t first = 0;
size_t queued = 0;
char timestamp[20];
uint32_t logDate = 0;
uint32_t clockCheckedAt = 0;
uint32_t lastLoopSample = 0;
bool haveLoopSample = false;

uint32_t little16(const uint8_t *p)
{
    return p[0] | (static_cast<uint32_t>(p[1]) << 8);
}

DirtyBlock *findBlock(uint32_t offset)
{
    for (size_t i = 0; i < dirtyCount; ++i) {
        if (dirty[i].offset == offset) {
            return &dirty[i];
        }
    }
    return nullptr;
}

bool readFlash(uint32_t offset, uint8_t *data, size_t length)
{
    for (size_t pos = 0; pos < length; pos += LogFlash::PageSize) {
        if (!LogFlash::read(offset + pos, data + pos, LogFlash::PageSize)) {
            return false;
        }
    }
    return true;
}

bool validRange(BYTE drive, LBA_t sector, UINT count)
{
    return diskReady && !writing && drive == 0 &&
           sector < SectorCount && count > 0 && count <= SectorCount - sector;
}

void disable()
{
    EventLogFiles::unmount();
    diskReady = false;
    mediaPresent = false;
    dirtyCount = 0;
    queued = 0;
}

void updateClock(uint32_t now)
{
    clockCheckedAt = now;
    logDate = readEventLogClock(timestamp);
}

}

DSTATUS disk_initialize(BYTE drive)
{
    return disk_status(drive);
}

DSTATUS disk_status(BYTE drive)
{
    return drive == 0 && diskReady && !writing ? 0 : STA_NOINIT;
}

DRESULT disk_read(BYTE drive, BYTE *buffer, LBA_t sector, UINT count)
{
    if (!validRange(drive, sector, count)) {
        return RES_PARERR;
    }
    for (UINT i = 0; i < count; ++i) {
        const uint32_t offset = (sector + i) * SectorSize;
        const uint32_t blockOffset = offset - offset % LogFlash::EraseSize;
        const DirtyBlock *block = findBlock(blockOffset);
        if (block) {
            memcpy(buffer, block->bytes + offset - blockOffset, SectorSize);
        } else if (!readFlash(offset, buffer, SectorSize)) {
            return RES_ERROR;
        }
        buffer += SectorSize;
    }
    return RES_OK;
}

DRESULT disk_write(BYTE drive, const BYTE *buffer, LBA_t sector, UINT count)
{
    if (!validRange(drive, sector, count)) {
        return RES_PARERR;
    }
    for (UINT i = 0; i < count; ++i) {
        const uint32_t offset = (sector + i) * SectorSize;
        const uint32_t blockOffset = offset - offset % LogFlash::EraseSize;
        DirtyBlock *block = findBlock(blockOffset);
        if (!block) {
            if (dirtyCount == MaxDirtyBlocks) {
                return RES_ERROR;
            }
            block = &dirty[dirtyCount];
            if (!readFlash(blockOffset, block->bytes, LogFlash::EraseSize)) {
                return RES_ERROR;
            }
            block->offset = blockOffset;
            ++dirtyCount;
        }
        memcpy(block->bytes + offset - blockOffset, buffer, SectorSize);
        buffer += SectorSize;
    }
    return RES_OK;
}

DRESULT disk_ioctl(BYTE drive, BYTE command, void *)
{
    // FatFs finishes its transaction in RAM. service() then commits the blocks.
    return disk_status(drive) == 0 && command == CTRL_SYNC ? RES_OK : RES_PARERR;
}

namespace EventLog {

void begin()
{
    uint8_t boot[LogFlash::PageSize];
    if (!LogFlash::begin() || !LogFlash::read(0, boot, sizeof boot) ||
        little16(boot + 11) != SectorSize || boot[13] != 8 ||
        little16(boot + 19) != SectorCount) {
        return;
    }
    diskReady = true;
    if (!EventLogFiles::mount()) {
        disable();
        return;
    }
    updateClock(millis());
    mediaPresent = true;
}

bool usbReady()
{
    if (!mediaPresent) {
        return false;
    }
    if (usbAccess == UsbAccess::Firmware) {
        usbAccess = UsbAccess::Requested;
    }
    return usbAccess == UsbAccess::Host;
}

bool usbRead(uint32_t sector, uint16_t count, uint8_t *buffer)
{
    if (!buffer || usbAccess != UsbAccess::Host || !mediaPresent ||
        sector >= SectorCount || count == 0 || count > SectorCount - sector) {
        return false;
    }
    return readFlash(sector * SectorSize, buffer, count * SectorSize);
}

void usbEject()
{
    usbAccess = UsbAccess::Ejected;
}

void usbLoad()
{
    if (usbAccess == UsbAccess::Ejected) {
        usbAccess = UsbAccess::Requested;
    }
}

void enqueue(const String &message)
{
    enqueue(message.c_str());
}

void enqueue(const char *message)
{
    if (!diskReady || !logDate || !message) {
        return;
    }
    const uint32_t now = millis();
    constexpr char LoopPrefix[] = "Loop: systemMode: ";
    const bool loopSample = strncmp(message, LoopPrefix, sizeof LoopPrefix - 1) == 0;
    if (loopSample && haveLoopSample && now - lastLoopSample < 60000) {
        return;
    }
    const size_t length = strnlen(message, BatchSize - 21);
    const size_t lineSize = 21 + length;
    Batch *batch = queued ? &batches[(first + queued - 1) % MaxBatches] : nullptr;
    if (!batch || batch->date != logDate || batch->size + lineSize > BatchSize) {
        if (queued == MaxBatches) {
            return;
        }
        batch = &batches[(first + queued) % MaxBatches];
        batch->date = logDate;
        batch->started = now;
        batch->size = 0;
        ++queued;
    }

    char *line = batch->bytes + batch->size;
    memcpy(line, timestamp, sizeof timestamp - 1);
    line[19] = ' ';
    for (size_t i = 0; i < length; ++i) {
        const char ch = message[i];
        line[20 + i] = ch == '\r' || ch == '\n' ? ' ' : ch;
    }
    line[20 + length] = '\n';
    batch->size += lineSize;
    if (loopSample) {
        lastLoopSample = now;
        haveLoopSample = true;
    }
}

void service(bool idle)
{
    if (!diskReady) {
        return;
    }
    const uint32_t now = millis();
    if (now - clockCheckedAt >= 1000) {
        updateClock(now);
    }
    if (usbAccess == UsbAccess::Host) {
        return;
    }

    if (writing) {
        const auto state = LogFlash::poll();
        if (state == LogFlash::State::Busy) {
            return;
        }
        if (state != LogFlash::State::Ready) {
            disable();
            return;
        }
        writing = false;
        if (++committing == dirtyCount) {
            dirtyCount = 0;
        }
    }
    if (dirtyCount == 0 && usbAccess == UsbAccess::Requested) {
        // Check and publish under the same interrupt mask so an eject can never
        // be overwritten by a grant made on the previous request.
        noInterrupts();
        if (usbAccess == UsbAccess::Requested) {
            usbAccess = UsbAccess::Host;
        }
        interrupts();
        return;
    }
    if (!idle) {
        return;
    }

    if (dirtyCount == 0) {
        const Batch &batch = batches[first];
        if (!queued || (queued == 1 && now - batch.started < FlushInterval)) {
            return;
        }
        const bool success = EventLogFiles::append(batch.date, batch.bytes, batch.size);
        first = (first + 1) % MaxBatches;
        --queued;
        committing = 0;
        if (!success) {
            // Discard the RAM transaction and FatFs's cached view of it.
            dirtyCount = 0;
            EventLogFiles::unmount();
            if (!EventLogFiles::mount()) {
                disable();
            }
            return;
        }
    }

    const DirtyBlock &block = dirty[committing];
    writing = LogFlash::replaceBlock(block.offset, block.bytes);
    if (!writing) {
        disable();
    }
}

}
