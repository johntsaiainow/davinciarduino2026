#include "EventLogFiles.h"
#include <ff.h>
#include <diskio.h>
#include <cassert>
#include <cstdio>
#include <cstring>

static FILE *image;

DSTATUS disk_initialize(BYTE) { return 0; }
DSTATUS disk_status(BYTE) { return 0; }
DRESULT disk_read(BYTE, BYTE *buffer, LBA_t sector, UINT count)
{
    return !fseek(image, sector * 512, SEEK_SET) &&
           fread(buffer, 512, count, image) == count ? RES_OK : RES_ERROR;
}
DRESULT disk_write(BYTE, const BYTE *buffer, LBA_t sector, UINT count)
{
    return !fseek(image, sector * 512, SEEK_SET) &&
           fwrite(buffer, 512, count, image) == count ? RES_OK : RES_ERROR;
}
DRESULT disk_ioctl(BYTE, BYTE cmd, void *)
{
    return cmd == CTRL_SYNC && !fflush(image) ? RES_OK : RES_PARERR;
}

void check(const char *name, const char *expected)
{
    FIL file;
    char buffer[64] = {};
    UINT read = 0;
    assert(f_open(&file, name, FA_READ) == FR_OK);
    assert(f_read(&file, buffer, sizeof buffer - 1, &read) == FR_OK);
    assert(f_close(&file) == FR_OK);
    assert(strcmp(buffer, expected) == 0);
}

int main(int argc, char **argv)
{
    assert(argc == 3);
    image = fopen(argv[2], "r+b");
    assert(image && !EventLogFiles::mount());
    fclose(image);
    image = fopen(argv[1], "r+b");
    assert(image && EventLogFiles::mount());
    assert(EventLogFiles::append(20261205, "first\n", 6));
    EventLogFiles::unmount();
    assert(EventLogFiles::mount());
    assert(EventLogFiles::append(20261205, "second\n", 7));
    assert(EventLogFiles::append(20261206, "next day\n", 9));
    check("20261205.LOG", "first\nsecond\n");
    check("20261206.LOG", "next day\n");
    FIL filler;
    assert(f_open(&filler, "KEEP.DAT", FA_CREATE_NEW | FA_WRITE) == FR_OK);
    FATFS *volume;
    DWORD freeClusters;
    assert(f_getfree("0:", &freeClusters, &volume) == FR_OK && freeClusters > 2);
    static char cluster[4096];
    for (DWORD n = 0; n < freeClusters - 2; ++n) {
        UINT written = 0;
        assert(f_write(&filler, cluster, sizeof cluster, &written) == FR_OK);
        assert(written == sizeof cluster);
    }
    assert(f_close(&filler) == FR_OK);
    assert(EventLogFiles::append(20261206, "again\n", 6));
    FILINFO info;
    assert(f_stat("20261205.LOG", &info) == FR_NO_FILE);
    assert(f_stat("KEEP.DAT", &info) == FR_OK);
    check("20261206.LOG", "next day\nagain\n");
    EventLogFiles::unmount();
    assert(fclose(image) == 0);
}
