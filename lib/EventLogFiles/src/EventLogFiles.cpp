#include "EventLogFiles.h"

#include <ff.h>
#include <stdio.h>
#include <string.h>

namespace EventLogFiles {
namespace {

constexpr char VolumeLabel[] = "DAVINCILOG";
constexpr size_t BatchLimit = 512;
constexpr DWORD FreeClusterReserve = 2;
FATFS volume;
bool mounted = false;

bool isLogName(const char *name)
{
    if (strlen(name) != 12 || strcmp(name + 8, ".LOG") != 0 ||
        name[0] != '2' || name[1] != '0') {
        return false;
    }
    for (size_t i = 2; i < 8; ++i) {
        if (name[i] < '0' || name[i] > '9') {
            return false;
        }
    }
    return true;
}

bool removeOldest(const char *activeName)
{
    DIR dir;
    if (f_opendir(&dir, "0:/") != FR_OK) {
        return false;
    }
    FILINFO entry;
    char oldest[13] = {};
    FRESULT result;
    while ((result = f_readdir(&dir, &entry)) == FR_OK && entry.fname[0]) {
        if (!(entry.fattrib & AM_DIR) && isLogName(entry.fname) &&
            strcmp(entry.fname, activeName) < 0 &&
            (!oldest[0] || strcmp(entry.fname, oldest) < 0)) {
            strcpy(oldest, entry.fname);
        }
    }
    const FRESULT closeResult = f_closedir(&dir);
    return result == FR_OK && closeResult == FR_OK && oldest[0] &&
           f_unlink(oldest) == FR_OK;
}

}

bool mount()
{
    if (mounted) {
        return true;
    }
    char label[12] = {};
    mounted = f_mount(&volume, "0:", 1) == FR_OK &&
              volume.fs_type == FS_FAT12 && volume.csize == 8 &&
              f_getlabel("0:", label, nullptr) == FR_OK &&
              strcmp(label, VolumeLabel) == 0;
    if (!mounted) {
        unmount();
    }
    return mounted;
}

void unmount()
{
    f_mount(nullptr, "0:", 0);
    mounted = false;
}

bool append(uint32_t date, const char *data, size_t size)
{
    if (!mounted || date < 20000101 || date > 20991231 ||
        !data || size == 0 || size > BatchLimit || data[size - 1] != '\n') {
        return false;
    }
    char name[13];
    snprintf(name, sizeof name, "%08lu.LOG", static_cast<unsigned long>(date));
    DWORD freeClusters;
    FATFS *filesystem;
    if (f_getfree("0:", &freeClusters, &filesystem) != FR_OK) {
        return false;
    }
    if (freeClusters <= FreeClusterReserve && !removeOldest(name) && freeClusters == 0) {
        return false;
    }

    FIL file;
    FRESULT result = f_open(&file, name, FA_OPEN_APPEND | FA_WRITE);
    if (result == FR_DENIED && removeOldest(name)) {
        result = f_open(&file, name, FA_OPEN_APPEND | FA_WRITE);
    }
    if (result != FR_OK) {
        return false;
    }
    UINT written = 0;
    result = f_write(&file, data, static_cast<UINT>(size), &written);
    const FRESULT closeResult = f_close(&file);
    return result == FR_OK && closeResult == FR_OK && written == size;
}

}
