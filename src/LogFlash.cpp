#include "LogFlash.h"

#include <Arduino.h>
#include <SPI.h>

namespace LogFlash {
namespace {

constexpr uint32_t ChipSelect = PA4;
constexpr uint8_t BusyBit = 0x01;
constexpr uint8_t WriteEnableBit = 0x02;
constexpr uint32_t EraseTimeoutMs = 500;
constexpr uint32_t ProgramTimeoutMs = 10;

static_assert(VolumeSize % EraseSize == 0, "Volume must end on an erase boundary");

SPIClass flashSpi(PA7, PA6, PA5);
const SPISettings settings(8000000, MSBFIRST, SPI_MODE0);
State state = State::Unavailable;
const uint8_t *blockData = nullptr;
uint32_t blockOffset = 0;
uint32_t pageOffset = 0;
uint32_t waitStarted = 0;
uint32_t timeout = 0;
bool verifying = false;

void select()
{
    flashSpi.beginTransaction(settings);
    digitalWrite(ChipSelect, LOW);
}

void deselect()
{
    digitalWrite(ChipSelect, HIGH);
    flashSpi.endTransaction();
}

void sendAddress(uint32_t offset)
{
    flashSpi.transfer(static_cast<uint8_t>(offset >> 16));
    flashSpi.transfer(static_cast<uint8_t>(offset >> 8));
    flashSpi.transfer(static_cast<uint8_t>(offset));
}

uint8_t status()
{
    select();
    flashSpi.transfer(0x05);
    const uint8_t value = flashSpi.transfer(0);
    deselect();
    return value;
}

bool writeEnabled()
{
    select();
    flashSpi.transfer(0x06);
    deselect();
    return (status() & (BusyBit | WriteEnableBit)) == WriteEnableBit;
}

State fail()
{
    state = State::Failed;
    blockData = nullptr;
    return state;
}

}

bool begin()
{
    if (state != State::Unavailable) {
        return state == State::Ready;
    }
    digitalWrite(ChipSelect, HIGH);
    pinMode(ChipSelect, OUTPUT);
    flashSpi.begin();

    select();
    flashSpi.transfer(0x9f);
    const uint8_t vendor = flashSpi.transfer(0);
    const uint8_t type = flashSpi.transfer(0);
    const uint8_t capacity = flashSpi.transfer(0);
    deselect();

    if (vendor != 0xef || type != 0x40 || capacity != 0x17 || (status() & BusyBit)) {
        return false;
    }
    state = State::Ready;
    return true;
}

bool read(uint32_t offset, uint8_t *data, size_t length)
{
    if (state != State::Ready || !data || offset >= VolumeSize ||
        length > PageSize || length > VolumeSize - offset) {
        return false;
    }
    select();
    flashSpi.transfer(0x03);
    sendAddress(offset);
    for (size_t i = 0; i < length; ++i) {
        data[i] = flashSpi.transfer(0);
    }
    deselect();
    return true;
}

bool replaceBlock(uint32_t offset, const uint8_t (&data)[EraseSize])
{
    if (state != State::Ready || offset % EraseSize || offset > VolumeSize - EraseSize) {
        return false;
    }
    if (!writeEnabled()) {
        fail();
        return false;
    }
    blockData = data;
    blockOffset = offset;
    pageOffset = 0;
    verifying = false;
    select();
    flashSpi.transfer(0x20);
    sendAddress(offset);
    deselect();
    waitStarted = millis();
    timeout = EraseTimeoutMs;
    state = State::Busy;
    return true;
}

State poll()
{
    if (state != State::Busy) {
        return state;
    }
    if (status() & BusyBit) {
        return millis() - waitStarted >= timeout ? fail() : state;
    }
    if (!verifying && pageOffset == EraseSize) {
        verifying = true;
        pageOffset = 0;
    }
    if (verifying) {
        bool matches = true;
        select();
        flashSpi.transfer(0x03);
        sendAddress(blockOffset + pageOffset);
        for (uint32_t i = 0; i < PageSize; ++i) {
            if (flashSpi.transfer(0) != blockData[pageOffset + i]) {
                matches = false;
            }
        }
        deselect();
        if (!matches) {
            return fail();
        }
        pageOffset += PageSize;
        if (pageOffset == EraseSize) {
            blockData = nullptr;
            state = State::Ready;
        }
        return state;
    }

    if (!writeEnabled()) {
        return fail();
    }
    select();
    flashSpi.transfer(0x02);
    sendAddress(blockOffset + pageOffset);
    for (uint32_t i = 0; i < PageSize; ++i) {
        flashSpi.transfer(blockData[pageOffset + i]);
    }
    deselect();
    pageOffset += PageSize;
    waitStarted = millis();
    timeout = ProgramTimeoutMs;
    return state;
}

}
