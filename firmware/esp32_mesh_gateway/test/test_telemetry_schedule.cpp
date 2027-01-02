#include "../telemetry_schedule.h"
#include <cassert>
#include <string>
#include <vector>

int main() {
  using namespace telemetry;
  Schedule schedule;
  schedule.soilMin = 60;
  schedule.imageMin = 30;
  assert(schedule.poll(minute - 1) == 0);
  assert(schedule.poll(minute) == Schedule::AIR);
  assert(schedule.poll(30 * minute) == (Schedule::IMAGE | Schedule::AIR));
  schedule.urgent = true;
  assert(schedule.poll(35 * minute) == (Schedule::AIR | Schedule::IMAGE));
  assert(schedule.poll(60 * minute) == 7);
  assert(minutes(0, false) == 1 && minutes(61, false) == 1);
  assert(minutes(29, true) == 30 && minutes(60, true) == 60);
  Timer rollover;
  rollover.last = UINT32_MAX - minute + 1;
  assert(rollover.due(0, 1));
  assert(!rollover.due(1, 1));
  Failover link;
  assert(!link.switchDue(minute, false, false));
  assert(link.switchDue(minute, false, true) && link.secondary);
  assert(!link.switchDue(2 * minute, true, true));
  assert(link.switchDue(3 * minute, false, true) && !link.secondary);
  Backlog<std::string, 2> queue;
  std::vector<std::string> seen;
  for (const char* reading : {"sample-1", "sample-2"}) {
    assert(queue.push(reading));
    assert(!queue.sendOne([](const std::string&) { return false; }));
  }
  assert(!queue.push("over-capacity"));
  auto publish = [&](const std::string& msg) { seen.push_back(msg); return true; };
  assert(queue.sendOne(publish));
  assert(queue.push("sample-3"));
  assert(queue.sendOne(publish) && queue.sendOne(publish));
  assert(!queue.sendOne(publish) && queue.empty());
  assert((seen == std::vector<std::string>{"sample-1","sample-2","sample-3"}));
}
