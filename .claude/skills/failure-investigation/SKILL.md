---
name: failure-investigation
description: "Root cause with a fails-before, passes-after witness. Use when a test, build or service failure has an unknown cause, is intermittent, or a fix already failed. Not for known one-line fixes."
metadata:
  version: "4.2.1"
  package: uwrp-professional
---
# Root-cause investigation

**Use when** a test, build, service or document failure has an unknown cause, is intermittent, or a previous fix failed. **Skip** for a known, obvious one-line fix.

1. Separate symptom, environment, time, version, input and first hypothesis. Keep the original error evidence, without secrets.
2. Find the smallest safe reproduction. Compare against a working baseline and recent changes. For intermittent failures, separate flakiness, resource exhaustion and deterministic regressions; measure, do not re-run until green. A test that waits a fixed time for asynchronous work depends on timing: make it wait for the condition itself, with a bounded timeout, not for a longer sleep.
3. Write competing hypotheses, each with a discriminating probe. Change one variable at a time. Read-only probes first on hazardous systems. When the failure crosses components (process, service, configuration or environment), first record what enters and leaves each boundary, once and without secret values, to find the layer that breaks.
4. Name the failing contract and why it fails. Trace a wrong value back to where it is first produced and correct it there, not where it surfaces. Keep a **negative witness** that fails before the fix, apply the smallest authorized correction, then run the same witness after it.
5. Widen tests by impact and run the mandatory gates. If the fix fails, reopen the investigation; no serial speculative edits. After two failed fixes, stop and question the design with the owner or an independent reviewer before trying a third.
6. Record `failure → evidence → cause (confidence) → correction → regression` with exact versions ([`assets/verification-receipt.example.json`](assets/verification-receipt.example.json)). A passing targeted test is not deployment acceptance.

Pattern adapted from Superpowers systematic debugging, without its blanket rules. Steps 2 to 5 add four of its points (v7.0.2, MIT): waiting on conditions, recording component boundaries, tracing back to the source, and stopping after repeated failed fixes. Its advice to handle a failure with no root cause by adding retries or timeouts is not adopted, and the stop comes after two failed fixes here, not three.

**Authority boundary:** this skill grants no permission to push, merge, deploy, delete, upload or bypass project rules. The user's instructions and project policy win.
