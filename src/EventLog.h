#pragma once

#include <Arduino.h>

namespace EventLog {

void begin();
void enqueue(const String &message);
void enqueue(const char *message);
void service(bool idle);
constexpr uint32_t UsbSectorSize = 512;
constexpr uint32_t UsbSectorCount = 14336;
bool usbReady();
bool usbRead(uint32_t sector, uint16_t count, uint8_t *buffer);
void usbEject();
void usbLoad();

}
