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
   - One registry read, the pool's loan included, is limited to 5 s. An exhausted pool then
     behaves like an unreachable registry and cannot hold a CLOSE.
   - The manual route now reads `iot_devices` in a transaction with the tenant context. The table
     is FORCE RLS and, by default, the service refuses to start on a role that bypasses it, so the earlier read
     saw no device: every manual command, a CLOSE included, was answered 404.
   - The manual route consults the kill switch through a seam inside `routers/commands.py`. For a
     CLOSE that seam borrows no connection, so an exhausted pool cannot hold the close.
8. **A second OPEN is refused while the first may still be running.** The code is
   `device_already_open`. The firmware lets a second OPEN replace the running duration without
   restarting the open timer, so the server refuses it inside the queue transaction. The rule is:
   **an unknown state counts as "may be open".**
   - **What holds.** Every OPEN of the same tenant and device, except one known not to have opened
     the valve: `publish_failed` (never handed to the broker), `simulated`, `device_rejected` (the
     device did not know the command), or an untracked row that was refused. `queued` holds: from
     the queue insert until the outcome is recorded, the message may already be on the wire.
     `expired` holds, whether or not a publish was recorded.
   - **How long.** Until the last moment it could have been published, plus its `duration_sec`,
     capped at the ceiling (the ceiling itself when the stored duration is not a positive number).
     That last moment is `published_at` when recorded. When it was not recorded, it is the end of
     the publish window: `OPEN_PUBLISH_WINDOW_SEC` = 30 s after the row was queued. The publisher
     enforces the window: an OPEN is not handed to the broker after it. A later device ack moves
     the start to the ack. So the longest hold for a lost outcome is 30 + 1800 s.
   - **Known failure and unknown outcome are separate.** The publisher answers `False` only when
     nothing was handed to the broker; the row becomes `publish_failed` and a retry is allowed at
     once. When the message was handed over and no broker confirmation came, it answers `None`:
     the row stays `queued`, expires as `publication_unconfirmed`, and holds. Before this, a lost
     PUBACK was recorded as `publish_failed`.
   - **What ends it sooner.** Only a CLOSE that the **device** applied (`device_acked`) and that was
     queued after the OPEN's last possible publish moment. A CLOSE that is queued, published,
     expired, rejected, failed or simulated does not. See "Why an unacknowledged CLOSE does not
     release the hold" below.
   - **Two OPENs at once.** A transaction-scoped advisory lock per (tenant, device) makes the check
     and the insert one step. It ends with that transaction, before the publish. The lock alone
     does not keep a second OPEN out: the committed `queued` row does, from then on.
   - A CLOSE takes no lock and runs no check, so none of this delays or refuses it.
   - A republish of the same command id is excluded and is classified as itself.
   - The rules path treats this refusal as a skip, not a failure, so it does not compensate.
   - **One spelling.** Commands are stripped and lower-cased once (`_canonical_command`) before they
     are checked, stored and published. Before this, Python stripped a tab or a no-break space and
     SQL `btrim` did not, so `open_valve` followed by a tab opened the valve and was not counted. The
     query applies the same rule to rows stored earlier.

   **Why an unacknowledged CLOSE does not release the hold.** The delivery contract
   (`command_delivery.py`, v238) says that `published` is the broker's receipt, not the device's,
   and that `expired` means the outcome is unknown. Only a signed `applied` ack says the device
   acted. If a CLOSE is lost and the hold is released, the next OPEN extends a valve that is still
   open. If a CLOSE did work and its ack is lost, the next OPEN waits at most the rest of the first
   duration (30 minutes at most). The second error is the safe one. The cost is real: the firmware
   sends acks at QoS 0, and a device whose acks do not arrive cannot be reopened early after a CLOSE.
   *Alternatives rejected:* releasing on `published` (the previous behaviour, and the reviewer's
   reproduction: a CLOSE the device rejected still released); releasing after the CLOSE's ack
   deadline (no ack is not evidence of closing).
9. **Refused rule commands are recorded once per window.** The window is the rule's
   `cooldown_sec` or the dedup window, whichever is longer. A refused rule consumes no cooldown,
   so before this change every matching reading wrote another `rejected` row.
10. **`sahool.actuator.dispatch.requested` is pinned.**
    - The message carries `command_id`, `protocol` and `target_id`, not the command or its
      duration. Nothing consumes it today.
    - A test fails if a production module other than its producer spells the subject, or any NATS
      wildcard that covers it, without calling the duration rule. It reads string literals in
      either quote style, concatenation, f-strings and module constants. A subject that comes from
      configuration is not visible to it. A second test fails if the producer starts sending more
      fields.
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
  refused until the device has been read once.
- The cache holds one entry per device id. Under RLS another tenant's read of the device finds no
  row and evicts the owner's entry. This fails closed: a CLOSE through an unreachable registry is
  then refused until the owner's next successful read.
- A device moved to another tenant can still be closed from the cache by its former owner until
  the next successful read. It cannot be opened from the cache.
- A CLOSE sent without a queue row (an emergency close while the queue is unavailable) is not in
  the log. A later OPEN is then refused until the earlier OPEN's duration elapses, which is the
  safe direction.
- The hold compares `published_at` (the service's clock) with the database's clock. A service clock
  that runs behind cannot move the start before the row was queued (`sent_at`, the database's
  clock), but it can shorten the hold by up to the publish window. Clocks are assumed synchronised,
  as the v2 `exp` field already assumes.
- For an OPEN that was published and never acked, the hold does not add the time the message spent
  between the broker and the device. The firmware connects with a clean session, so the broker
  does not keep messages for a device that is offline.
- An OPEN sent to the device by anything other than this service is not in the log and is not seen.
