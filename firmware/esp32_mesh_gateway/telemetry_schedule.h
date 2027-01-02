#pragma once

#include <stdint.h>
#include <stddef.h>

namespace telemetry {
constexpr uint32_t minute = 60000UL;
inline uint8_t minutes(uint8_t requested, bool image) {
  return requested >= (image ? 30 : 1) && requested <= 60 ? requested : (image ? 30 : 1);
}

struct Timer {
  uint32_t last = 0;
  bool due(uint32_t now, uint8_t interval) {
    if (uint32_t(now - last) < minute * interval) return false;
    last = now;
    return true;
  }
};

struct Schedule {
  uint8_t airMin = 1, soilMin = 1, imageMin = 30;
  bool urgent = false;
  Timer air, soil, image;
  enum { AIR = 1, SOIL = 2, IMAGE = 4 };
  uint8_t poll(uint32_t now) {
    uint8_t mask = 0;
    if (air.due(now, minutes(airMin, false))) mask |= AIR;
    if (soil.due(now, minutes(soilMin, false))) mask |= SOIL;
    if (image.due(now, urgent ? 5 : minutes(imageMin, true))) mask |= IMAGE;
    return mask;
  }
};

// At most one packet per loop. No waiting inside the valve safety loop.
// Keep original bytes and observed time through disconnects and retries.
template <class Payload, size_t Capacity>
class Backlog {
  Payload rows[Capacity];
  size_t head = 0;
  size_t count = 0;
 public:
  bool empty() const { return count == 0; }
  bool push(const Payload& data) {
    if (count == Capacity || data.length() == 0) return false;
    auto& slot = rows[(head + count) % Capacity];
    slot = data;
    if (slot != data) return false;
    ++count;
    return true;
  }
  template <typename Sender>
  bool sendOne(Sender send) {
    if (empty() || !send(rows[head])) return false;
    rows[head] = Payload();
    head = (head + 1) % Capacity;
    --count;
    return true;
  }
};

struct Failover {
  bool secondary = false;
  uint32_t last = 0;
  bool switchDue(uint32_t now, bool healthy, bool configured) {
    if (healthy) last = now;
    if (!configured || uint32_t(now - last) < minute) return false;
    last = now;
    secondary = !secondary;
    return true;
  }
};
}  // namespace telemetry
