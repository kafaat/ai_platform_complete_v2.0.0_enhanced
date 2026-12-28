# Valve rule clocks

A new rule uses `farm_local`. The service converts a UTC instant using the IANA
zone of the sensor field's farm under the same tenant, including for a rule with
no field filter. Neither the client nor the machine's time zone supplies it.
Check the farm's stored zone against the site before enabling irrigation.

Window endpoints are inclusive. After midnight an overnight window belongs to
its starting weekday and daily quota. A skipped spring hour is never replayed.
A repeated autumn hour permits no second-fold OPEN. If the clock is unavailable,
automatic OPEN is withheld. A matched safety CLOSE can bypass the unavailable
window and weekday, retaining cooldown and quota checks with a UTC date label.
Existing manual and emergency close paths are unchanged.

Only the schedule's calendar label (`last_reset_date`, a DATE) and wall-clock
window use civil time. Audit instants, command times and cooldown comparisons
stay in UTC. Duration and sustained trigger timers are independent of wall time.
This does not change water accounting.

## Upgrade and rollback

1. Suspend rule creation and stop old evaluators before applying v338. Old
   binaries cannot interpret the new clock. Verify tzdata in the new image.
2. Apply the migration before starting the new evaluator. Existing rows retain
   `legacy_utc`, including disabled ones. A manifest replay preserves both bases.
3. Review each legacy window, weekday, overnight boundary and active daily
   counter with the operator. Disable the rule during conversion. Set approved
   local hours, weekdays and `schedule_basis = 'farm_local'` together under the
   owning tenant. Preserve any consumed quota and cooldown. Verify the next
   firing instant before re-enabling. Review again before changing a farm zone.
4. For rollback, stop evaluators and writes. The down migration refuses while
   any local rules remain. Review and explicitly convert those schedules to UTC
   first. A single fixed offset cannot represent seasonal time changes.
