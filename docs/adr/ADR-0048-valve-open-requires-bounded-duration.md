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
   - The tenant check is unchanged. The entry changes hands when the registry shows the row to
     another tenant, and goes when the registry shows no row to the tenant it belongs to. *(Changed
     2026-12-24: any read without a row used to erase it, so a tenant that only named the device in
     a request could make the owner's CLOSE fail during an outage.)*
   - One registry read, the pool's loan included, is limited to 5 s. An exhausted pool then
     behaves like an unreachable registry and cannot hold a CLOSE. Point 12 makes this bound hold
     when the database goes silent, too, and states it for the whole path.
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
     the start to the ack. The longest hold is therefore:
     - 30 + 1800 s when the outcome was never recorded;
     - the ack timeout + 1800 s when the device acks at the last moment: 1920 s with the default
       timeout (120 s) and 5400 s with the longest one that can be configured (3600 s). The ack
       deadline is set on the service's clock and checked on the database's, so a service clock that
       runs ahead adds its difference.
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
- The cache holds 4096 devices per process. When it is full, the tenant that holds the most entries
  loses the one it read longest ago. Ids that are not registered to the tenant that names them take no
  room. With more devices than that in use, or several tenants that each register very many, a device
  can be missing: its CLOSE through an unreachable registry is refused until it is read again.
- A device moved to another tenant can still be closed from the cache by its former owner until this
  process has read it successfully for either of the two. It cannot be opened from the cache.
- A CLOSE sent without a queue row (an emergency close while the queue is unavailable) is not in
  the log until it is repeated with a row (point 18). A later OPEN is then refused until the earlier
  OPEN's duration elapses, which is the safe direction.
- The hold is kept per tenant and device. If a device moves to another tenant while an opening
  runs, the new owner cannot see the former owner's row, so its first OPEN is not held and can
  extend that opening, up to the firmware's ceiling. Close the valve before moving a device.
- A CLOSE to a device this process has never read, with the registry silent or unreachable, is
  not sent: 503 on the manual route after 5 s, a `rejected` row on rules. On dispatch it is tried
  again in every cycle (point 19). The service cannot know whose device it is.
- For an OPEN that was published and never acked, the hold does not add the time the message spent
  between the broker and the device. The firmware connects with a clean session, so the broker
  does not keep messages for a device that is offline.
- An OPEN sent to the device by anything other than this service is not in the log and is not seen.

## Addendum 2 (2026-12-23, second independent review of #2017): a silent database, a full queue, one clock

12. **A CLOSE is sent within a stated time whatever the database does.**
    - *Cause.* `asyncio.timeout` cancels a statement once. asyncpg then waits, with no limit, for the
      server to confirm the cancellation, both in the rollback and in the return to the pool. With
      the connection up and the server silent, a CLOSE was still not sent after 80 s.
    - *Rule.* Every database step on a command's path runs in `_db()`: one connection for at most
      `_DB_STEP_TIMEOUT_SEC` = 5 s, counting the loan, the statements, the commit and the return. At
      the deadline the connection is terminated, so whatever waits on it fails at once and the pool
      opens a new one for the next loan. A cancelled step drops its connection the same way. No task
      is left behind.
    - *Correction (2026-12-24).* A caller that gave up during the return itself was not covered:
      asyncpg shields the return, so on a silent line it waited for ever in its own task and kept its
      place in the pool. The CLOSE at the end of an opening gives up after 2 s, before the cut is
      due, so a long silence could take all the places. The connection is now cut there as well. And
      asyncpg no longer closes a connection returned after 50,000 statements, because that close has
      no bound on a silent line. Idle connections are still replaced after five minutes.
    - *Bounds before the publish, with the database silent, unreachable or exhausted:*

      | Path | Steps a CLOSE waits for | Bound |
      |---|---|---|
      | Manual | registry read, queue insert | 10 s, plus the token's revocation check |
      | Dispatch | registry read, queue insert | 10 s after decision-service answers the claim |
      | Rules | registry read, queue insert | 10 s after the rules were read; 15 s with cluster dedup |

      The broker's own limits come on top. The kill switch adds nothing: a CLOSE does not consult it.
    - A CLOSE sent without its row is reported as such: `queue_recorded: false` and
      `delivery_state: untracked` on the manual route, `queue_recorded: false` on rules, `reason:
      emergency_close_without_queue` in the dispatch receipt, and a warning in the log on all three.
    - A step cut during its commit may have been committed. Such a CLOSE is still sent, under an id
      of its own. Such an OPEN is not sent, and its row, if it was committed, holds the next one
      for 30 s plus its duration.
13. **A CLOSE does not wait for an OPEN.**
    - *Dispatch.* Each cycle handles the CLOSE requests first, all at the same time; only the calls to
      decision-service are limited, to 10 at once. Openings follow one by one, and none is started
      after 10 s in the cycle, so that the next cycle can look for a CLOSE. Each tenant has its own
      loop.
    - *Rules.* The CLOSE rules of one reading run first, each on its own. An opening that fails can no
      longer skip them or trigger compensation for them.
    - *Consequence.* The CLOSE no longer waits its turn, so an OPEN that was **requested before** it, to
      the same device, must not be sent after it. On dispatch it is refused with a failed receipt,
      `superseded_by_close`. An OPEN with no request time counts as earlier; one requested later is a
      new decision and is handled as usual. On rules, an OPEN to a device that the same reading closes
      is skipped with the same reason.
14. **Openings held by the kill switch do not hide a CLOSE.** They stay queued, and the feed returned
    the ten oldest requests, so ten held openings hid every CLOSE behind them.
    - decision-service now orders both feeds with CLOSE/stop commands first, then by age as before.
      The SQL and the actuator share one list of commands and one spelling rule
      (`shared/actuation_killswitch.py`). The answer says so: `closes_first: true`.
    - The actuator asks for 100 requests, the feed's maximum.
    - When it talks to an older decision-service, a full page with no CLOSE in it may hide one. The
      openings that the kill switch holds are then refused with a receipt
      (`killswitch_held_and_queue_full`) and an error is logged. *Alternative rejected:* leaving them
      queued, because the older feed has no second page. With the current service nothing is refused.
15. **A dispatched CLOSE has its own identity.** Its command id is the execution request's id, not the
    requester's `idempotency_key`. A key already used by an OPEN refused the CLOSE
    (`command_id_conflict`), and one used by an earlier CLOSE read as a replay and sent nothing. Both
    happened before #2012 too. The request id is as stable across a recovery as the key. If the id of
    a CLOSE is still held by a different command, the CLOSE goes out under an emergency id and the
    recorded row is not touched.
16. **The hold runs on the database's clock and on READ COMMITTED.** `published_at` is written with
    `clock_timestamp()`. The check-and-insert transaction names its isolation level: on a server that
    defaults to REPEATABLE READ, the snapshot was taken before the wait for the lock, and two
    openings were both sent.
17. **Numbers JSON cannot carry** (NaN, ±Infinity, at any depth). An OPEN that has one anywhere in its
    payload is refused: `payload_not_storable_as_json`, 422 on the manual route. The record of a CLOSE
    leaves the field out, the CLOSE is sent and recorded, and the manual reply names the field in
    `dropped_fields`. The same holds for text PostgreSQL cannot store in jsonb (a NUL character, a
    lone surrogate): it used to cost the CLOSE its row.

Limits that remain after addendum 2:
- A CLOSE that is queued while a cycle is handling openings waits for the next cycle: at most 10 s
  plus the opening in progress, plus the poll interval. Repeating earlier CLOSEs adds nothing to this
  since point 18 moved it out of the cycle; it could add another 10 s before.
- A dispatched CLOSE needs decision-service to list it and to answer the claim. If that service, or
  its database, is silent, each call gives up after 15 s and the CLOSE is retried in the next cycle.
- A CLOSE rule can fire only if the rules can be read. With the database silent, no rule fires.
- *Corrected by point 18.* This list said that an OPEN superseded by a CLOSE stays in the feed only
  when its refusal could not be recorded or the kill switch holds it. That was false: with more than
  one page of openings the CLOSE is listed first and the older OPEN is not in view at all. It was
  sent in a later cycle, after the CLOSE.
- Compensation is still a sequence: each CLOSE in it waits for the one before it.
- asyncpg logs `unexpected connection_lost() call` when a new connection is given up during its
  handshake. The socket is closed; the message is noise.

## Addendum 3 (2026-12-23, third independent review of #2017): order across pages, a CLOSE that is not given up

18. **An OPEN requested before a CLOSE is not left as the last word** once the database answers and
    the broker takes the CLOSE, as long as the process that sent the OPEN lives until then. The
    limits below say what is not covered. Point 13 compared only the requests of one page.
    - *Rule.* When a dispatched OPEN is queued, inside the same locked transaction as the check of
      point 8, it is refused (`superseded_by_close`, failed receipt, no row) if a CLOSE to that tenant
      and device came at or after the OPEN's request time. Three sources are read, and any one is
      enough:

      | Source | Covers |
      |---|---|
      | The rows of `device_commands_log` | every page, a restart, every replica; a CLOSE from dispatch, the manual route, rules or compensation, and one that was not repeated (point 31) |
      | The process's memory (4096 devices for the closes noted, 4096 for those waiting for a row; when full, the tenant with the most gives up its own oldest) | a CLOSE that has no row yet, and one that is still being retried |
      | `later_close_requested_at` in decision-service's answer to the claim | a dispatched CLOSE that left no row, after a restart or on another replica |

    - *Overtaking.* A CLOSE takes no lock, so it can be recorded and sent while an OPEN is on its way:
      between the check and the publish or, for a manual or rule OPEN, while that OPEN waits for the
      registry, the row or the broker. After the publish of **every** OPEN (dispatch, manual, rules,
      compensation) the sender looks again, and sends a CLOSE of its own if one came. The row of a
      CLOSE is committed before the CLOSE is sent, so the later publisher always sees it, provided
      that the database answers.
    - *A check that got no answer is owed.* If the database fails between the OPEN's publish and the
      check (a restart, silence, an exhausted pool), a CLOSE that went out through another replica is
      not visible, and the valve may be open against it. The process keeps the check and repeats it
      until the database answers, then closes the valve if a CLOSE came after the OPEN was asked for.
      - *Evidence only.* Only a CLOSE on record closes a valve. An outage alone closes nothing,
        however long it lasts.
      - *It still decides correctly later.* It compares with the time the OPEN was asked for, not with
        the time of the check. A CLOSE that a newer OPEN followed does not count: point 8 let that
        OPEN through only because the first opening was over, and the newer OPEN has a check of its
        own. A newer OPEN that is known not to have opened the valve changes nothing.
      - *Identity.* One check per tenant and command id. It reads that tenant's rows only.
      - *Bounds.* 1800 s from the failed check, because the device has then closed the valve itself,
        and 4096 checks. A check given up at either bound is an error in the log, and closes nothing.
        In practice there are few: an OPEN needs its row before it is sent, so an outage leaves only
        those that were on their way when it began.
      - *The reply is not delayed for it.* The manual route answers `sent: true` for such an OPEN; the
        valve may be closed again afterwards, and `/v1/commands` then lists the service's CLOSE.
    - *A CLOSE to repeat.* A CLOSE sent without a row (the database gave no answer) is recorded and
      sent once more when the database answers: until then only this process knows of it, and another
      replica may have sent an older OPEN meanwhile. A CLOSE of the sender's own that the broker did
      not take is sent again too. One row per attempt, for at most one hour each.
    - *Who repeats.* One loop per process (`repeat_loop`), every 5 s, for every tenant that has a check
      or a CLOSE outstanding. It is started when any command path is enabled. It was part of the
      dispatch cycle before, which does not run with dispatch off or for a tenant that is not on its
      list, and which ends early when decision-service does not answer: exactly the paths with this
      hole. It does one thing at a time, so it takes at most one connection of the pool, and no
      dispatch cycle waits for it. For each tenant it takes the checks, then the CLOSEs. Each of the
      two lists ends for this pass at the first failure of the database, and no work is started in it
      after 10 s. Whatever failed goes last, so one device cannot keep the others from their turn.
    - *Decisions.*
      - **Clock.** Two requests of decision-service are compared by its own `requested_at`; the row of
        a dispatched CLOSE keeps it (`close_requested_us` in the payload, written by the service and
        believed only in dispatch rows; no schema change). A CLOSE of any other origin has the time
        of its row, on the database's clock, or of its arrival in the process, on the service's clock.
        That comparison crosses clocks, and its error is the difference between them.
      - **Equal times.** The OPEN is refused.
      - **A CLOSE without a request time** counts from the time it was handled, which is later. **An
        OPEN without one** counts as earlier than every CLOSE. decision-service always has both.
      - **A rejected, failed, expired or simulated CLOSE counts.** Somebody asked for a closed valve
        after asking for this OPEN; whether the CLOSE arrived does not bring the older wish back.
        (Point 8 is the opposite question, whether the valve *is* closed, and there only
        `device_acked` counts.)
      - **An OPEN requested after the CLOSE is not refused** by this rule.
      - **A CLOSE whose plan has not started yet does not count** in decision-service's answer: a stop
        scheduled for later says nothing about an opening now.
      - **A manual or rule OPEN** counts from its arrival in the service, a compensating one from the
        moment it is queued. It is not refused beforehand, only closed again if a CLOSE came after
        that. The comparison needs no common clock: the database's own clock is read with the rows,
        and the service adds only how long ago the OPEN arrived. It is exact to the time that one
        answer takes: an OPEN that arrives within that time after a CLOSE can be closed again.
    - *Alternatives rejected:* closing the valve when the check gets no answer (every database
      restart would end legitimate openings); not answering or refusing the OPEN (it is already with
      the broker); making the CLOSE take the lock (it would wait for an OPEN); keeping the
      refused request ids (the previous rule: it forgets on restart and never sees the next page);
      a table of its own (a migration for what the rows already say).
19. **A dispatched CLOSE is not given up.** A receipt is final, so one is written only when the CLOSE
    was sent or can never be sent.
    - No receipt is written when the broker was down, when it gave no confirmation, or when the
      registry gave no answer for a device not read before. The request stays on the recovery feed
      and is tried again in every cycle, with an error in the log each time.
    - The retry uses the row it left `queued`. When that row has ended (`expired` after a crash,
      `publish_failed` by an earlier version), the CLOSE goes out under an id of its own and the row
      is not touched. Before this, both were answered with a failed receipt and nothing was sent.
      The same holds for a row that ended as `simulated`, once the service runs in real mode. While
      it is in simulation, such a CLOSE counts as handled and nothing is published.
    - A refusal by the registry (unknown device, other tenant, other field, not an actuator) is still
      final, and so is `ACTUATOR_MODE=disabled`.
    - *Consequence.* A CLOSE, this one or one repeated under point 18, can be sent more than once,
      and later than an OPEN that was requested after it. It then ends that opening early. Both end
      with less water, not more.
20. **A CLOSE carries no payload.** The firmware's MQTT buffer is 1024 bytes and a longer message is
    dropped without an answer; a CLOSE with a long note was 3341 bytes. The message now has an empty
    payload and is 334 bytes long in that case. The signature covers no payload field but the
    duration, which a CLOSE does not have. The record keeps what the requester sent.
21. **The receipt of a refused full page names the real reason** (point 14):
    `killswitch_held_and_queue_full` when the switch is engaged,
    `killswitch_unreadable_and_queue_full` when it could not be read. The openings are refused in both
    cases: a CLOSE may be hidden behind them, and none of them could be sent.
22. **Rollout order: every actuator-service replica first, then decision-service. Rollback in the
    reverse order.** Measured with the real code of both sides (`5ed0bfe8` as the old one):

    | actuator-service | decision-service | An OPEN, then a CLOSE for the same valve |
    |---|---|---|
    | new | old | the CLOSE is the last word, also behind a full page and across a restart |
    | **old** | **new** | **CLOSE, then OPEN: the valve ends open.** The new feed lists the CLOSE first and the old consumer sends in the feed's order |
    | new | new | the CLOSE is the last word |

    An old actuator-service replica beside new ones is the second row for the requests it claims.

Limits that remain after addendum 3:
- **A manual, rule or compensation CLOSE sent while the database is down, followed by a restart before
  the CLOSE was repeated with a row, is known to nobody.** An older dispatched OPEN that is still
  queued is then sent. A dispatched CLOSE is covered by decision-service's answer. Point 31 says what
  can be recovered.
- The clocks of the two databases and of the service must agree. A dispatched OPEN requested within
  their difference of a manual, rule or compensation CLOSE can be taken for the other side of it.
- A manual, rule or compensation CLOSE that the broker did not take is reported to its caller and not
  repeated. It still refuses the older dispatched openings.
- The check after an OPEN's publish, its repetition, and the repeating of a CLOSE need the process to
  live until then: what is owed is kept in memory only. A crash or a restart in between leaves an
  overtaken valve open for at most the OPEN's duration. Protocol v2 devices refuse such an OPEN by its
  counter; v1 devices do not.
- While the database gives no answer, an overtaken valve stays open. After it answers, the CLOSE is
  sent once the step in progress has ended (5 s at most), the pause is over (5 s) and the turns of the
  other tenants and devices with something outstanding are done.
- An OPEN that is owed a check is measured on the service's clock until the check succeeds. A step of
  that clock during the outage moves the comparison by as much.
- A repeated check or CLOSE does not read again who owns the device. If the device was moved to
  another tenant meanwhile, a v2 device refuses the CLOSE and a v1 device closes. The command can
  only be a CLOSE.
- **A stalled link to the broker (v1 devices only).** The bounds here end when the message is handed to
  the broker's connection. An OPEN whose bytes are held in a stalled link after that can be delivered
  after a later CLOSE, and after the service's own check. A v2 device refuses it by its counter or its
  expiry. A v1 device opens, for at most the OPEN's duration.
- A manual OPEN counts from the start of its route handler, after the request was read and its token's
  signature was checked, not from its arrival. A CLOSE recorded in between is taken for an earlier one
  and does not close it. The gap is normally milliseconds; it grows when the process is overloaded.
- That counter also refuses an OPEN that was requested after a CLOSE but before the CLOSE was sent. It
  is published, a v2 device drops it as a replay, and no ack comes.
- An OPEN requested now for a later planned start is refused if a CLOSE comes in between. It needs a
  new request.
- An OPEN whose message is longer than 1024 bytes is dropped by the device. The valve stays closed and
  the hold of point 8 applies.

**Conditions before activation** (in addition to the ones above):
- *A CLOSE that could not be sent must raise an alarm.* decision-service stops listing a request when
  it is older than `DECISION_EXECUTION_REQUEST_MAX_AGE_S` (3600 s by default) or its plan has ended.
  A CLOSE that was not sent by then stays `delivering` with no receipt, and nobody retries it. The
  error in the log is the only signal today. A stop that must outlive its request, or a state that
  says "not sent", needs a schema change in decision-service and is not built here.
- The recovery feed holds 100 requests. More than 100 CLOSE requests that can never be sent (for
  example devices whose id cannot be signed) would hide the ones behind them for that hour.
- Clock synchronisation (NTP) on the two databases and the service hosts, with an alarm.
- The rollout order of point 22.

## Addendum 4 (2026-12-24, branch `claude/valve-end-close-20261224`): the service closes at the end of an opening

Until now only the device's own timer ended an opening. The decisions here add a second stop, say when
nobody confirmed it, and close the gaps an independent review found. Physical behaviour stays **NOT
VERIFIED**: an acknowledgement says that the device ran the relay command, never where the valve is.

23. **At the end of every opening the service sends CLOSE itself** (`FEATURE_ACTUATOR_END_CLOSE`, off by
    default). The end is the OPEN's acknowledgement plus its duration; without an acknowledgement, the
    latest moment it can have been published plus its duration. Only an OPEN known not to have opened
    the valve is left out. The CLOSE is repeated every 5 s in the first minute and every 30 s after
    that, for one hour, until the device acknowledges one. The hour counts from the first try of the
    process that sends it.
    - *State.* The existing rows of `device_commands_log`; no migration. The CLOSE has
      `triggered_by = 'open_end'` and `payload.ends_command_id` = the OPEN's `command_id`. Its own
      `command_id` is a hash of tenant and OPEN plus a number, so replicas and a restarted process use
      the same row. The next number is used only when a row can no longer be acknowledged.
    - *Nothing holds it up.* One loop finds openings, another ends them, each in a task of its own. A
      closing waits at most 2 s for each of its two database steps (the check for a newer OPEN or an
      acknowledged CLOSE, and its row) and then goes out without them.
    - *It is not a stop someone asked for.* The checks of points 18 and 19 leave these rows out, so they
      neither refuse nor close an opening requested earlier and sent later, and a person's CLOSE stays
      visible as their own.
    - *Its counter lies right after its OPEN's*, not at the present moment. A device therefore still
      accepts an OPEN that was requested before this CLOSE and is sent after it, and refuses this CLOSE
      if it arrives after that OPEN. After a dispatched OPEN it takes the next of the 1000 slots inside
      the millisecond of the request, one more for each repeat, so that an OPEN requested in the same
      millisecond can still follow. If the device refuses the CLOSE, or has not acknowledged it after a
      minute of trying, and the database says it is still wanted, it is sent with a present counter:
      when unsure, close.
    - *It is also sent late.* When the service or the database was away at the end, however long (up to
      seven days), the next process that finds the opening sends the CLOSE then. A valve that nobody
      ended may still be open, and a CLOSE to a closed one changes nothing. The database is asked for a
      newer OPEN right before. An OPEN queued between that question and the CLOSE's arrival (another
      path, or a slow connection to the broker) is protected on a v2 device only while the CLOSE carries
      the counter next to its own OPEN's. With a present counter (after a minute of trying, or a refusal)
      the CLOSE can end a newer dispatched OPEN, and on a v1 device, which has no counter, any newer one.
      That is the side on which this decision errs.
    - *After a restart* only the tenants listed in `ACTUATOR_END_CLOSE_TENANT_IDS` or
      `ACTUATOR_DISPATCH_TENANT_IDS` are covered, because row-level security lets the service read a
      tenant only by name. An OPEN for any other tenant is logged as such.
    - In simulation the CLOSE is one row with the state `simulated`, and nothing is published.
24. **A CLOSE nobody confirmed is counted, logged and listed.** One minute after an opening's end without
    an acknowledged CLOSE: `sahool_actuator_unconfirmed_closes` on the service's new `/metrics` (valves,
    each once), one `UNCONFIRMED CLOSE` error line, and `GET /v1/openings/unconfirmed-closes` for the
    tenant, with the opening that has waited longest.
    - *Only an acknowledged CLOSE later than the opening clears it*, a person's or that of a newer
      opening. A newer OPEN does not, acknowledged or not. After seven days it is not looked for any
      more, which is logged as an error.
    - *Age is no reason to be silent.* Every OPEN queued while the feature is on carries
      `payload.end_close`. Without that mark it is from before the feature was switched on (or from a
      process that has it off): it is listed with `raises_alarm: false`. It does raise the alarm if it
      ended within the last hour or if the service tried to end it.
    - *With the database silent* the openings this process knows of are counted from memory, also after
      it stopped repeating their CLOSE.
    - *A process that has not read the openings yet reports no number*, because a zero would clear the
      alert of the process before it. With the feature off the number is 0.
    - Four rules are in `prometheus/alerts.yml`: unconfirmed, given up, openings not read, and the
      service gone. The first and the third use the last value of the past seven days, so they do not
      resolve because the service died. The third also fires when the feature is on and no number was
      reported for ten minutes, as when the service keeps restarting with the database down. **Who receives them is the owner's decision and is open.**
25. **The kill switch is read again after an OPEN was published**, on all four paths. It may have been
    engaged during the connection to the broker. If so the valve is closed at once. If it cannot be
    read, the check is owed (point 18) and asked until it is answered; an outage alone closes nothing.
26. **An OPEN in between ends the deduplication of a CLOSE rule.** A second CLOSE within 60 s was dropped
    even if the valve had been opened meanwhile. If the database does not answer, the CLOSE is sent.
27. **A CLOSE does not wait for an OPEN of another reading.** Readings of one field are looked at in
    order, those of different fields side by side (eight at most). What they open runs in one line per
    tenant. An OPEN that waited there does not run if a CLOSE came after its reading, nor if the reading
    is older than 30 s. A CLOSE that is not sent because the same one went out a moment ago (point 26)
    counts as one that came. Its row (point 31) says so after a restart and on every replica: a dispatched
    OPEN is then refused, a manual or rule OPEN that is already on its way is closed again (point 18).
28. **An OPEN must still fit in its plan's window when it is sent.** decision-service already defined the
    window that way at creation (`duration_exceeds_plan_window`: the whole duration ends before
    `planned_end`). The claim now returns `plan_window_remaining_s`, and the actuator refuses with the
    same name, before the row and again before the hand-over to the broker. An OPEN already on record is
    not refused when its receipt is recovered.
29. **decision-service refuses an equipment request whose device id has surrounding spaces**
    (`device_id_not_canonical`). It used to accept it, and the actuator then refused it for good.
30. **The log tells a message that was never handed over from one that nobody confirmed**
    (`device_commands_log.delivery_reason`):

    | `delivery_state` | `delivery_reason` | The OPEN |
    |---|---|---|
    | `publish_failed` | `not_handed_to_broker` | never sent |
    | `publish_failed` | NULL | possibly sent (written by an earlier version) |
    | `queued` | `publish_outcome_unknown` | possibly sent: handed over, no confirmation |
    | `queued` | NULL | possibly sent: on its way, or the process died |
    | `expired` | `publication_unconfirmed` | possibly sent |
    | `expired` | `no_device_ack_before_deadline` | sent, not acknowledged |
    | `expired` | `ack_after_expiry` | sent, acknowledged too late to settle it |

    The device's signed `applied` now settles a row that is still `queued`: at once with
    `publish_outcome_unknown`, otherwise after the short wait for the publish to be recorded. The row
    passes through `published`; `published_at` is then the row's own `sent_at`, the earliest moment it
    can have gone out. A signed `rejected` still settles nothing.
31. **What a recorded CLOSE forbids does not depend on what another tenant sends, nor on this process's
    memory.** Only a CLOSE that has no row yet still depends on it (the table below). Measured on `8e964c83`: 4,200 made-up ids in another tenant's dispatch feed (21 cycles of
    200) pushed the owner's entry out of the memory of closes. A restart does the same. An OPEN held by the
    kill switch was then sent after a later CLOSE rule that had not been repeated (point 26: no row),
    with no CLOSE after it; and after a CLOSE that still waited for its row, until the repeat.
    - *A CLOSE that is not repeated has a row.* One per device, with the status `close_asked_again` and
      no delivery state, moved to the latest time the CLOSE was asked for; no migration. It appears in
      `/v1/commands`. It is committed before the service asks whether the valve was opened meanwhile, so
      an OPEN of another replica sees the row, or the CLOSE sees the OPEN. If the row cannot be written,
      the CLOSE is sent. Both steps share one database step, so the bounds of point 12 are the same.
    - *For readers of `device_commands_log`:* a `close_asked_again` row was never sent. A reader that
      treats a status it does not know as a command must list this one as not sent.
    - *A CLOSE that waits for its row* refuses older openings from the list it waits in, too.
    - *The memory is shared fairly.* When it is full, the tenant with the most entries gives up its own
      oldest one. A dispatched CLOSE is still noted before the registry is asked, so that no OPEN slips
      in between, and forgotten when the registry says that the tenant has no such device.
    - *A CLOSE sent while the database was silent, then a restart:*

      | The CLOSE | The older dispatched OPEN after the restart |
      |---|---|
      | repeated with a row before the restart | refused |
      | dispatched | refused, by decision-service's answer to the claim |
      | manual, rule or compensation, v2 device | sent; the device refuses it by its counter |
      | manual, rule or compensation, v1 device | **sent, and nothing refuses it**; it runs for at most its duration |

      Nothing the service can read after the restart tells the last case from an ordinary one.
      *Alternatives, for the owner to decide:* refusing after a restart every opening requested before
      it (safe, but each deployment would drop the openings that wait, and a restart of another replica
      is not seen); a retained message on the broker for each such CLOSE (a new contract with its own
      access rules). Neither is built.

**Alternatives.** A column or table for the end of an opening: refused, the rows already say it. A
present counter for every end CLOSE: simpler, but devices would drop every opening approved before that
moment. Sending the CLOSE only after its row exists: refused, a database outage would keep a valve open.

Limits of addendum 4:
- With the database silent the CLOSE can be up to 4 s late, and it cannot be recorded or confirmed until
  the database answers. A restart during that time forgets openings until it does.
- While the database is down, a process that has just started knows of no opening. It reports no number;
  the alert keeps the last one, and `SahoolValveOpeningsNotRead` follows after five minutes.
- An opening of a tenant that is not listed is forgotten by a restart, and so is its alarm.
- Two OPENs requested in the same millisecond get their order from their ids. The device refuses the
  second one if its slot is the lower one, with or without this CLOSE, or if it is among the few slots
  that the repeats of the CLOSE have used.
- A CLOSE rule that does not fire (its own cooldown, daily limit or time window) is no CLOSE for points
  27 and 31.
- A CLOSE rule that fires on every reading moves its row each time. Every dispatched OPEN requested
  before the latest reading is refused, on every replica, for as long as the readings go on (measured:
  20 of 20).
- With a database that can be read but not written, the row of point 31 fails and every such reading
  sends a CLOSE (measured).
- With the database silent, a CLOSE sent without a row is known only to the process that sent it, until
  its repeat about 5 s after the database answers. Another replica can send an older OPEN in that time;
  the repeat then sends CLOSE again.
- With more than 4096 closes in memory, an entry can still be lost: that of a tenant with very many
  devices, or of any tenant when several others fill it together. The rows are not affected.
- A device that was removed or replaced keeps the alarm until its last such OPEN is seven days old. There
  is no way to clear it by hand.
- The scenarios of the alert rules (`prometheus/tests/valves.test.yml`) passed with `promtool` 2.53.0.
  CI does not have that tool and skips them. An alert keeps the last value of a scrape target that was
  renamed for up to seven days, and `SahoolValveOpeningsNotRead` does not see a single tenant or replica
  that cannot read while another one reports a number and restarts keep its age low.
- A device with protocol v1 has no counter. A repeated or late CLOSE that arrives after a newer OPEN ends
  that opening early. The same holds for v2 once the CLOSE carries a present counter.
- The CLOSE at a present counter makes a v2 device refuse an OPEN requested before it (as with any
  other CLOSE).
- The end follows the service's and the database's clocks; they must agree (conditions above).

## Addendum 5 (2026-12-29, branch `claude/gaps-20261229-k`): no new opening after a CLOSE nobody confirmed

The hold of point 8 ended with the opening's duration. After it, a CLOSE without an answer was counted
and listed (point 24), and the same valve could be opened again. The owner's valve-closing study
(28 December 2026, priority P1) asks that it cannot.

32. **An OPEN is refused while the CLOSE of the opening before it is not confirmed.** The code is
    `earlier_close_unconfirmed`. It is asked in the queue transaction, after `device_already_open` and
    under the same lock, so all four paths have it: manual (409), rule, dispatch, compensation. Nothing
    is sent. A rule skips and undoes nothing, and its refusal has a row once per window (point 9),
    because this hold does not end by itself. A dispatched OPEN gets a failed receipt with
    `nothing_sent`, which returns its water; an automatic run that ends by it asks for a CLOSE and
    sends people to look at the valve, as for a CLOSE it could not confirm.
    - *A CLOSE must have been due.* Either the OPEN carries the end-CLOSE mark (point 23), or somebody
      sent a CLOSE after it (one that this service refused was not sent). An opening that the device's own timer ended, with no CLOSE at all, holds
      nothing: with `FEATURE_ACTUATOR_END_CLOSE` off that is the normal end, and nobody ever answers for
      it.
    - *Only an acknowledged CLOSE is an answer*, by the rule of point 8. One that is queued, published,
      expired, refused, or was never handed over is not. Simulated rows count on neither side.
    - *Only the last opening is asked about.* A confirmed CLOSE after it answers the earlier ones too.
    - *Age does not release it.* The list of point 24 forgets an opening after seven days; this does not.
    - *A CLOSE is never asked about, refused or delayed by this.*
33. **A person can answer instead of the device**: a manual CLOSE whose payload has
    `valve_seen_closed: true`. They looked at the valve and it is closed. The row keeps the verified
    caller as `valve_seen_closed_by`; what the request says about that is dropped. It counts from the
    end of the opening on, from the manual route only. The CLOSE itself is sent like any other, without
    these fields. It does not clear the alarm of point 24, which waits for the device.

**Alternatives.** A route or a table for the person's answer: refused, the manual CLOSE already has the
role check, the registry check and a row. A grace time after the end: refused, it would let through
exactly the opening this is about. Sending a CLOSE for each refused OPEN: not built; with the end CLOSE
on, the service already repeats it for an hour.

Limits of addendum 5:
- **It concerns one valve.** Valves on the same line are not held, because no network map says which
  they are. And an acknowledgement speaks of the relay, not of the water.
- With the end CLOSE off, one lost acknowledgement (QoS 0) of a rule's CLOSE holds that valve's opening
  rules until a CLOSE is confirmed or a person answers. A device whose acknowledgements never arrive
  needs a person for each opening.
- An OPEN that asks in the moment between the end and the acknowledgement of the CLOSE is refused, as it
  was a moment earlier with `device_already_open`. A dispatched one is not tried again.
- A manual CLOSE that could not be recorded (`queue_recorded: false`) does not keep the person's answer.
- **The person's answer needs the manual route**, which is off (`FEATURE_MANUAL_ACTUATOR_COMMANDS`), is
  reachable from private networks only and has no screen. Without it only an acknowledged CLOSE ends
  the hold. Decide who can use it before openings by rules or plans are switched on.
- Old rows count too. A valve whose last opening before the upgrade was followed by a CLOSE without an
  answer needs one confirmed CLOSE. Before v238 no CLOSE had an answer.
- An answer given before the end of the opening is accepted as a CLOSE and does not end the hold.
- An OPEN whose publish was never recorded counts from the end of its publish window: a CLOSE sent
  before that, although acknowledged, is no answer to it.
- With the end CLOSE off, a CLOSE sent while the database was away is not known here until its repeat
  has a row.
