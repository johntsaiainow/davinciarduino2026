#include "EventLog.h"
#include "EventLogFiles.h"
#include "LogFlash.h"
#include <ff.h>
#include <cassert>
#include <cstdio>
#include <cstring>

static FILE *image;
static uint32_t now;
static uint32_t date = 20261205;
static const uint8_t *pending;
static uint32_t pendingOffset;
static unsigned writes;
enum class PowerCut { None, AfterErase, HalfProgrammed };
static PowerCut powerCut;

uint32_t millis() { return now; }
uint32_t readEventLogClock(char (&timestamp)[20])
{
    strcpy(timestamp, date == 20261205 ? "2026-12-05T12:00:00" : "2026-12-06T12:00:00");
    return date;
}

bool LogFlash::begin() { return true; }
bool LogFlash::read(uint32_t offset, uint8_t *data, size_t length)
{
    assert(offset + length <= VolumeSize);
    return !fseek(image, offset, SEEK_SET) && fread(data, 1, length, image) == length;
}
bool LogFlash::replaceBlock(uint32_t offset, const uint8_t (&data)[EraseSize])
{
    assert(!pending && offset % EraseSize == 0 && offset + EraseSize <= VolumeSize);
    pending = data;
    pendingOffset = offset;
    return true;
}
LogFlash::State LogFlash::poll()
{
    if (!pending) return State::Ready;
    assert(!fseek(image, pendingOffset, SEEK_SET));
    if (powerCut != PowerCut::None) {
        uint8_t erased[EraseSize];
        memset(erased, 0xff, sizeof erased);
        if (powerCut == PowerCut::HalfProgrammed) {
            memcpy(erased, pending, sizeof erased / 2);
        }
        assert(fwrite(erased, 1, sizeof erased, image) == sizeof erased);
        assert(!fflush(image));
        pending = nullptr;
        ++writes;
        return State::Failed;
    }
    assert(fwrite(pending, 1, EraseSize, image) == EraseSize);
    assert(!fflush(image));
    pending = nullptr;
    ++writes;
    return State::Ready;
}

void check(const char *name, const char *expected)
{
    FIL file;
    char buffer[128] = {};
    UINT read;
    assert(f_open(&file, name, FA_READ) == FR_OK);
    assert(f_read(&file, buffer, sizeof buffer - 1, &read) == FR_OK);
    assert(f_close(&file) == FR_OK);
    assert(strcmp(buffer, expected) == 0);
}

int main(int argc, char **argv)
{
    assert(argc == 3 || argc == 4);
    image = fopen(argv[1], "r+b");
    assert(image);
    EventLog::begin();
    EventLog::enqueue("must stay serial-only");
    now = 20000;
    EventLog::service(true);
    assert(writes == 0 && !pending);
    fclose(image);

    image = fopen(argv[2], "r+b");
    assert(image);
    EventLog::begin();
    EventLog::enqueue("dispense start");
    now = 36000;
    EventLog::service(false);
    assert(writes == 0 && !pending);
    EventLog::service(true);
    assert(pending && !EventLog::usbReady());
    for (int i = 0; i < 10; ++i) EventLog::service(true);
    assert(writes && !pending);
    assert(EventLog::usbReady());
    uint8_t sector[EventLog::UsbSectorSize];
    assert(EventLog::usbRead(0, 1, sector));
    assert(EventLog::usbRead(EventLog::UsbSectorCount - 1, 1, sector));
    assert(!EventLog::usbRead(EventLog::UsbSectorCount, 1, sector));
    assert(!EventLog::usbRead(EventLog::UsbSectorCount - 1, 2, sector));
    date = 20261206;
    now = 38000;
    EventLog::service(true);
    EventLog::enqueue("temperature\n23 C");
    now = 54000;
    const unsigned beforeEject = writes;
    EventLog::service(true);
    assert(writes == beforeEject && !pending);
    EventLog::usbEject();
    assert(!EventLog::usbReady() && !EventLog::usbRead(0, 1, sector));
    for (int i = 0; i < 10; ++i) EventLog::service(true);
    check("20261205.LOG", "2026-12-05T12:00:00 dispense start\n");
    check("20261206.LOG", "2026-12-06T12:00:00 temperature 23 C\n");
    if (argc == 4) {
        EventLog::enqueue("this batch loses power");
        now += 16000;
        EventLog::service(true);
        assert(pending);
        powerCut = strcmp(argv[3], "--half-programmed") == 0
                     ? PowerCut::HalfProgrammed : PowerCut::AfterErase;
        EventLog::service(true);
        const unsigned atFailure = writes;
        EventLog::enqueue("disk is disabled for this boot");
        now += 16000;
        EventLog::service(true);
        assert(writes == atFailure && !pending && !EventLog::usbReady());
    }
    EventLogFiles::unmount();
    fclose(image);
}
