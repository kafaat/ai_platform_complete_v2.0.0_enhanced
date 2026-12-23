# ADR-0048 — A valve opens only with a bounded duration; a close is never held

- **Status:** Proposed. It changes physical-control behaviour, so it needs the owner's acceptance.
- **Date:** 2026-12-23
- **Scope:** `shared/actuation_duration.py` (new), `services/actuator-service/actuator_runtime.py`,
  `services/decision-service/persistence.py`.
- **Gaps:** ACTUATOR-OPEN-WITHOUT-DURATION-01, ACTUATOR-KILLSWITCH-BLOCKS-CLOSE-01.
- **Origin:** branch `claude/valve-open-requires-duration-20261223` (local; no PR yet).
- **Owner instruction:** 2026-12-23, "start with opening valves only with a duration".
  GATE-01 is OPEN by the owner's ruling of 2026-11-12 (`docs/architecture/gate01_policy.json`).

## Decision

1. **Every command that opens water carries `duration_sec`.** It must be a JSON number (not a
   string or a boolean), finite, positive, a whole number of seconds, and no more than the
   firmware ceiling. Otherwise the command is refused with one of four codes:

   | Code | When |
   |---|---|
   | `open_command_requires_duration_sec` | no `duration_sec` (`dose_command_requires_duration_sec` for `irrigate`) |
   | `invalid_duration_sec` | not a number, a boolean, NaN, ±inf, zero or negative |
   | `duration_sec_not_whole_seconds` | a fraction of a second (`600.0` is accepted) |
   | `duration_exceeds_device_max` | above 1800 s |

   The other spellings (`duration_minutes` and so on) keep their existing codes:
   `non_canonical_duration_field:<field>` and `conflicting_duration_fields`.

2. **One number.** The ceiling is `MAX_OPEN_DURATION_SEC = 1800` in `shared/actuation_duration.py`.
   It equals `VALVE_MAX_OPEN_MS` in `firmware/esp32_mesh_gateway/esp32_mesh_gateway.ino`, and a test
   checks that they match. The repository has no irrigation policy that sets a per-valve maximum, so
   the firmware ceiling is the bound.

3. **The refusal comes before anything is done, on every path that can emit an opening:**

   | Path | Where it is refused | What is recorded |
   |---|---|---|
   | Manual `POST /v1/command` | before authorization, the kill switch, the queue and the broker | 422 `unsupported_actuator_command` with the reason |
   | Rules (`evaluate_rules`) | before the registry, dedup, the kill switch, the queue and the broker | `device_commands_log` row with `status='rejected'` and `{"reason": …}` |
   | Compensation (`_compensate`) | an inverse OPEN, before the kill switch, the queue and the broker | `rejected` row, `triggered_by='compensation'`; manual compensation is needed |
   | Decision dispatch, at creation (`create_execution_request`) | before the request is inserted or queued | 409 with the reason |
   | Decision dispatch, in the actuator consumer | after the claim, before the device registry, the queue and the broker | failed receipt `unsupported_command:<reason>` |
   | The publisher itself (`send_mqtt_command`) | before simulation and the broker | logged, returns `False` |

   The consumer keeps its claim: the claim is what lets it write the failed receipt that ends the
   request. Without one the request would stay queued and be re-read every cycle. Requests created
   after this change never reach that point, because decision-service refuses them at creation.

4. **The duration reaches the device.** The publisher signs `duration_ms = duration_sec × 1000` into
   the v2 message and sends it as `payload.duration_ms`. The firmware reads that field and closes the
   valve when it elapses (`requested_duration_elapsed`). It does this in `loop()`, so it does not
   need the network.

5. **A close is never held,** neither by this rule nor by the kill switch. The duration rule returns
   before it reads any duration on a CLOSE, and the CLOSE wire payload is sent without duration
   fields. Before this change, a NaN in a close payload became invalid JSON, and the device dropped
   the close. The rules path now consults the kill switch through `_consult_killswitch`. That call
   does not borrow a connection for a CLOSE, so a failing pool cannot hold one.

6. **Rule payloads are decoded.** asyncpg returns `jsonb` as text. Before this change, every rule
   command reached the wire check as a string and raised. The rule was then recorded as failed and
   compensation was triggered. The payload is now decoded, and a payload that cannot be read is
   refused as `invalid_action_payload`.

## Alternatives considered

- **A server-side default duration (for example 30 minutes) when none is given.** Rejected: that is
  the behaviour this gap describes, moved from the firmware into the server.
- **A second, irrigation-specific maximum.** Rejected for now: the repository has none, and a
  second number would differ from the firmware. A per-plan bound already exists
  (`duration_exceeds_plan`, `duration_exceeds_plan_window`) and still applies.
- **Refusing in the dispatch consumer before the claim.** Rejected: without a claim there is no
  receipt, so the request would stay queued. The earlier refusal is at creation.
- **Changing the firmware to refuse an OPEN without `duration_ms`.** Not done here: it needs
  flashing and a field test. It is listed as a limit.

## Limits (not proven by this change)

- **Firmware.** An OPEN without `duration_ms` (from a v1 legacy device, or from a sender other than
  this server) is still accepted by the device and closes only at the 30-minute ceiling. A second
  OPEN while the valve is open replaces `valveRequestedMs` without restarting the open timer, so a
  second OPEN with a longer duration, or with none, can extend the first one, up to the ceiling.
  The server does not send a CLOSE when the duration ends, and it does not record an expected-close
  time. It relies on the device timer.
- **What is proven.** Server tests prove what would be sent. What the firmware does is read from its
  source. That the valve closes is NOT VERIFIED until a real device has been tested in the field.
- **Manual route with the database down.** A manual close needs the device registry to authorize
  it, so it is refused (503) when the database is unreachable. This is an authorization limit, not
  the kill switch.
