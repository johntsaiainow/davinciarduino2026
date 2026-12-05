#pragma once
#include <algorithm>
#include <cstdint>
#include <cstring>
#include <string>
using std::min;
class String : public std::string {
public:
    using std::string::string;
    bool startsWith(const char *prefix) const { return find(prefix) == 0; }
};
uint32_t millis();
inline void noInterrupts() {}
inline void interrupts() {}
