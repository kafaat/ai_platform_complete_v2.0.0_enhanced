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

## Addendum (2026-12-23, branch `claude/valve-close-path-safety-20261223`): the close path, a second OPEN, plan binding

These changes follow the independent review of #2012.

7. **A CLOSE is not refused for liveness, risk or an unreachable registry.**
   - Every successful registry read records the device's owner, type and field in a bounded
     per-process cache (`_remember_device`).
   - When the registry cannot be read, the four close paths (manual, dispatch, rules, and the
     publisher's v2 field) accept a CLOSE to a device that the **same tenant** owned at that last
     read. The fallback is recorded: dispatch writes `device_validation: ok_close:<reason>` in the
     receipt, rules record `ok_close:device_registry_error`, and the manual route logs a warning.
   - A dispatch CLOSE is no longer refused for `device_not_online`, `device_telemetry_stale`,
     `device_last_seen_missing` or a declared risk level.
   - An OPEN never uses the cache and is refused as before.
   - The tenant check is unchanged. A read that shows another owner, or no row, replaces or
     forgets the cached entry.
   - The manual route consults the kill switch through a seam inside `routers/commands.py`. For a
     CLOSE that seam borrows no connection, so an exhausted pool cannot hold the close.
8. **A second OPEN is refused while the first may still be running.** The code is
   `device_already_open`.
   - The firmware lets a second OPEN replace the running duration without restarting the open
     timer. So, inside the queue transaction, the server refuses an OPEN when the same tenant's
     device has an OPEN with all of the following:
     - its state is `published`, `device_acked` or `expired` (an expired OPEN was never acked, so
       the valve may still have opened);
     - `published_at + duration_sec` (capped at the ceiling; the ceiling itself if there is no
       duration) is still in the future;
     - no CLOSE was sent after it.
   - A transaction-scoped advisory lock per (tenant, device) serialises concurrent OPENs.
   - A recovered republish of the same command id is excluded.
   - The rules path treats this refusal as a skip, not a failure, so it does not compensate.
9. **Refused rule commands are recorded once per window.** The window is the rule's
   `cooldown_sec` or the dedup window, whichever is longer. A refused rule consumes no cooldown,
   so before this change every matching reading wrote another `rejected` row.
10. **`sahool.actuator.dispatch.requested` is pinned.**
    - The message carries `command_id`, `protocol` and `target_id`, not the command or its
      duration. Nothing consumes it today.
    - A test fails if a production module other than its producer names the subject (or a
      wildcard that covers it) without calling the duration rule. A second test fails if the
      producer starts sending more fields.
    - The producer (`phase_runtime_workers.py`) is owned by another open PR and is not changed.
11. **Plan binding (N4).**
    - The dispatch consumer records the claimed request's `execution_plan_id` in the command
      payload, replacing any value the requester sent, or dropping it when the request has none.
    - decision-service refuses an execution request whose command names a different
      `execution_plan_id` in either layer (`command_plan_mismatch`).

Limits that remain:
- Without a master key, a CLOSE cannot be signed and is not sent. It is not sent unsigned.
- A manual CLOSE still needs the token's role and revocation checks. In production, an unreachable
  revocation store answers 503.
- The cache lives in one process. After a restart, a CLOSE through an unreachable registry is
  refused until the device has been read once. A device moved to another tenant can still be
  closed from the cache by its former owner until the next successful read.
- A CLOSE sent without a queue row (an emergency close while the queue is unavailable) is not in
  the log. A later OPEN is then refused until the earlier OPEN's duration elapses, which is the
  safe direction.
