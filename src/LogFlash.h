#pragma once

#include <stddef.h>
#include <stdint.h>

namespace LogFlash {

constexpr uint32_t VolumeSize = 0x700000;
constexpr uint32_t EraseSize = 4096;
constexpr uint32_t PageSize = 256;

enum class State { Unavailable, Ready, Busy, Failed };

// Call from the main loop or setup. The SPI bus belongs to the main loop.
bool begin();
bool read(uint32_t offset, uint8_t *data, size_t length);

// The caller must hold exclusive volume access and keep the erase block
// buffer valid and unchanged until poll() returns Ready or Failed.
bool replaceBlock(uint32_t offset, const uint8_t (&data)[EraseSize]);
State poll();

}
