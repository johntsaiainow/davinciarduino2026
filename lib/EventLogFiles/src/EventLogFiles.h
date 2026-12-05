#pragma once

#include <stddef.h>
#include <stdint.h>

namespace EventLogFiles {

// The disk backend must hold exclusive access before either call.
bool mount();
void unmount();
bool append(uint32_t date, const char *data, size_t size);

}
