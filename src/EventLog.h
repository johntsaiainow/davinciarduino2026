#pragma once

#include <Arduino.h>

namespace EventLog {

void begin();
void enqueue(const String &message);
void service(bool idle);

}
