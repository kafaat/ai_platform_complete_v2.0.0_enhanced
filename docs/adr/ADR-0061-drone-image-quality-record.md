# ADR-0061 — A reviewed inspection may stand in place of the cloud mask of one drone image

- **Status:** Accepted. The owner decided the exception on 2026-12-26 and accepted this form of the
  record the same day («نعم أعتمد نموذج سجل فحص الدرون كما هو»): kept by the server under the
  inspector's verified identity, reviewed by a second person, not editable, and without a digital
  signature. Later that day the owner decided that the lab has a specialty of its own («نعم أوافق على
  تخصص مستقل للمختبر لمراجعة صور الدرون»). Neither merges, applies v336, grants a specialty or deploys.
- **Date:** 2026-12-26
- **Base:** `main` at `edf876f11`.
- **Scope:** raster-service (`drone_quality.py`, `routers/drone_quality_records.py`, the shared
  evidence rule and its readers); migration v336; two names in `shared/security/specialty_authority.py`.
- **Not in it:** a screen for the inspector, any platform route, a change in indicators-service.

## Context

raster-service accepts an index image as evidence only when its cloud is accounted for (a mask from
the allow-list) and at least 60 % of the field's own pixels are valid by raster's measurement. A
drone camera has no cloud mask, so every drone image is refused.

A drone index layer can be produced today: a two-band orthomosaic sent to `/v1/process` with
`source_format=drone_orthomosaic` is computed, stored and listed. It is only refused as evidence.

The owner decided that a geospatial data quality officer (GIS/QA) records an inspection and the lab
reviews it independently: «الاستثناء يخص طريقة إثبات الجودة، ولا يعفي الصورة من قاعدة التغطية البالغة 60٪.»

## Decision

1. **The record replaces the mask and nothing else.** For an image raster knows as a drone's, only an
   accepted inspection removes `cloud_not_accounted_for`. A reported cloud share of 0 or a known mask
   name does not: no strategy measures cloud in a drone image, so such a value is not a measurement.
   The pipeline stores none today, but a row that carried a 0 used to pass (raised by the owner's
   independent review). Satellite and radar images keep their rule. The 60 % share is still raster's own measurement;
   the share written in the record is what raster had measured then, and no reader uses it.
2. **One record speaks for one stored index image:** tenant, field, index, capture day, scene,
   boundary revision and hash, stored address, and the SHA-256 of the bytes. The bytes are hashed
   again when the image is read; the hash is kept only while the store names the same file version.
   The pixels are read after that, so every reader then asks the store whether it is still that
   version. If not, the values are refused with `drone_quality_image_bytes_differ`. An image on the
   local disk with a side file (`.aux.xml`, `.ovr`, `.msk`) is refused with
   `drone_quality_image_has_side_files`: it changes what GDAL reads, and the digest does not cover it.
3. **Five checks are mandatory:** cloud and shadow, spatial resolution, calibration, georeferencing,
   spectral bands. A failed one cannot be recorded as a pass. An unknown one is not recorded at all.
   These five are the inspector's own statement. Beside them raster writes what it finds itself in the
   stored file: pixel size in metres, reference system, digest, the field's area and its valid share.
   None of these is taken from the request, and a file without a georeference is not recorded. raster
   does not check the calibration or the bands: nothing in the stored index image shows them.
4. **The person is the verified caller.** Gateways already pass the user's JWT to raster-service on
   `/api/raster/`, and raster verifies it itself. `X-User-Id` and the body never name the author, and
   a service token alone cannot record.
5. **Authority is a grant that is held now.** `geospatial_quality` (the inspector) and
   `geospatial_lab_review` (the lab's reviewer) join the specialties of ADR-0052 (v317). Neither stands
   in for the other. The table's trigger looks for the grant and writes which one it was.
6. **The review is another person's, and the lab's:** only a holder of `geospatial_lab_review` gives
   it, once, with its own evidence. Without it the image stays refused. Another inspector is refused
   with `drone_quality_lab_specialty_required`.
7. **Append-only.** UPDATE, DELETE and TRUNCATE are refused to everyone, the table's owner included.
   A correction is a new record and the newest one decides. The recorder, or any
   holder of either specialty, may withdraw.
8. **The verdict is asked of the database on every read** and is not kept in memory, so a withdrawal
   takes effect on the next read. Not being able to ask is a refusal named
   `drone_quality_record_not_read`, and the validated series returns 503. In the NDVI batch only the
   field with the drone image goes without an answer, and no older day stands in for it; the
   satellite fields beside it keep theirs. This protection is for a failed question only. Where the
   answer is a refusal (no record, a file whose version cannot be read, a side file, v336 not
   applied), the batch and the validated series go on to an older approved day, a satellite's too,
   and give it under its own date, as they do for any refused image.
9. **Only a drone image can use it.** The kind of image is the stored `satellite` column. A satellite
   image without a mask stays refused, even with a record written for it directly in SQL.
10. **What a tenant sent as a drone's is not processed for it as anything else.** `/v1/upload/drone`
   keeps the digest of each mosaic under that tenant (request header or form, which must
   name the same tenant; an upload without a valid tenant UUID gets 422 and nothing is kept). A job
   of the same tenant that declares another source for the same bytes fails with
   `drone_upload_declared_as_another_source`, whatever the file is called and wherever it was copied
   or sent again. Another tenant's job neither fails for it nor shows that such an upload exists.
   Uploads from before this are known by the name raster gave them. Without this, a mosaic with a
   constant "no cloud" band passed as a satellite scene in every reader. A mark does not reach back:
   an image already processed as another source before the upload was marked stays as it is. Marks
   written by the earlier commit of this branch (`79b3f48cd`, not kept by tenant) are ignored; it
   never ran anywhere.
11. **An upload made there by mistake can be taken back** by the same tenant: send the same file to
   `/v1/upload/raster` with `not_a_drone_image=true` and the tenant in the header or the form, and
   process the address it returns. The answer says `withdrawn`, or `none_by_this_tenant` where the
   caller's own tenant had no such mark; it says nothing of another's. The mark is renamed
   `.withdrawn.<time>`, not deleted, and the tenant is logged. The first copy stays refused by its
   name. An operator can do the same by hand in the storage folder, under
   `drone_uploads/<SHA-256 of the tenant id>/<size>-<SHA-256 of the file>`.
12. **The canonical observation store hears of it** (asked for in the owner's A9 report of 2026-12-26;
   it was a limit of the first form). An image is offered to the store when it is published, before
   anyone can have inspected it, so that offer is a refusal. A review that makes the image accepted
   offers the same published payload again, in the review's own transaction, with
   `drone-quality-record/<record id>` where the mask version stands and the verdict of the shared
   rule. The store keeps both: another mask version is another revision of the same observation. That
   name is also what raster's answers about the image carry, so indicators-service finds the accepted
   row while the inspection holds, and the refused one before and after.
   - A withdrawal offers a further revision, `…/withdrawn`, refused; so does a newer record of the
     same image, `…/superseded`. They are copied from what was offered, without reading the image, and
     only for an acceptance that has no end yet, so the late withdrawal of an older record says nothing
     after a newer acceptance (unless the outbox was down when the newer record was made: then the
     store's last row is that withdrawal, while its readers still find the newer acceptance).
   - A review and its offer are kept together or not at all. An image that cannot be read at that
     moment, or an outbox that cannot be written, answers 503 and records no review; it can be sent
     again. While the image stays unreadable it can be reviewed as failed, or withdrawn.
   - What ends an acceptance is kept even when its offer cannot be written: refusing the withdrawal
     would leave the image accepted everywhere. raster's readers refuse the image at once, and
     indicators-service with them, because it looks for the revision raster names. The platform keeps
     a copy of the field's newest NDVI mean (alerts, field state, completeness and the ETc page read
     it). Once an hour it asks raster about every kept one still within its age limit, beginning
     no other field after two minutes and in another order each time, and clears or replaces what is
     not approved any more; an older one waits for the daily scan. Then it computes again every kept field state that names
     another NDVI than the stored one, whoever changed it, so a failed or stopped pass is made good by
     the next. A withdrawal therefore shows there after about an hour, later when raster does not
     answer, the platform restarts or the fields are too many for two minutes. The copy does not say
     which camera took the image, and its source line says so. The answer to the withdrawal then says
     `observation_end_pending`, an error is logged, and the next record of the image offers the missing
     end. Nothing sends it by itself before that.
   - Offered once per record: the outbox keeps one row per exact content. Events about one image wait
     for each other, so a review cannot offer an image whose newer record is being written.
   - The answer to a review says `observation_offered`. It is false for a failed review, a file that
     changed, a record that is not the newest, an image no longer current, and an image published
     before its payload was kept with it; the last is still accepted by raster's readers. The same
     holds where the stored observation was altered or cannot be read: the review is kept, and only a
     new record with a new review offers the image after the row is repaired. It is also
     false when the stored observation is of another product or day than the row it is kept with (the
     service's log says so): a scene processed again with a corrected capture day keeps the old day
     on its row (RASTER-REPROCESS-KEEPS-OLD-CAPTURE-DAY-01).

## What may change while an image is read

The verdict comes first and the pixels second (raised by the owner's audit, round 3).

- **The file is replaced: refused.** raster names a product `<index>_<8 random hex digits>.tif` and
  does not mean to reuse a name, but nothing enforces it: both the local write (`os.replace`) and the
  S3 upload overwrite what is there. Values of pixels nobody inspected would have gone out as
  inspected, which a test showed. The version is therefore compared after the read in
  `grid_from_cog` and in `ndvi_batch.read_stats`, the only two places that read a drone image's
  pixels for evidence, and `/v1/indices` judges by the verdict of that moment.
- **The record is withdrawn, or the image gets another boundary: this one answer stands.** It is the
  answer of a read just before the change. raster-service keeps no verdict: the next read asks the
  database again and refuses. Asking twice would only move the same moment a little later.
- Other services store what they read as dated evidence (for example
  `decision_vegetation_snapshots`, `field_evidence_snapshots`). A withdrawal does not reach those
  copies, whether it comes during the read or a day later. That is so for every image today, and
  asking again here would not change it.

## Alternatives

- **Signed files (the A9 draft, two Ed25519 signatures).** Its list of what a record is bound to was
  used. The signatures were not: the record is made and kept on the server under a verified identity,
  in a table nobody can rewrite. Signatures would add keys to issue, guard and revoke, and would say
  nothing about whether the person holds the specialty. They fit a record that arrives from outside.
- **A flag on the image row.** It can be overwritten, and has no author, date or reason.
- **A platform route.** The platform's routes are at their ceiling (623 of 623), and the image and
  its measurement belong to raster-service.
- **Reusing v321 or `raster_assets.provenance`.** v321 holds valve tests of another service;
  provenance is mutable.

## Limits

- **An accepted drone image is stored, and still not used to infer change over time.** That rule
  (`shared/contracts/remote_sensing/admission.py`) wants a measured cloud share, which a drone image
  does not have, so indicators-service gives it as `not_evaluated`. raster-service holds to the same:
  a drone's point is answered in a series with the mark `drone_image`, and no trend, monthly value,
  anomaly or common mask is drawn through it. Two grids of different cameras are refused
  (`change_grid_different_cameras`) by `/v1/fields/{id}/change`, and by `/v1/change/detect` when each
  grid comes with its `grid_identity`, which says `camera: drone`. The field card neither counts such
  an image as history nor measures it against the satellite's; the platform's reader of a history,
  the MCP change tool, the web's lines and changes and the phone's line leave it out, and the web's
  strip shows it labelled. A reader of one image, such as the twin, still gets the newest one, a
  drone's included. Comparing a drone's camera with a satellite's in one series is a question for an
  agronomist, and is not decided here.
- **The store's table does not say by itself what is accepted now.** What it holds of an image whose
  field gets another boundary, or that is processed again, is not ended there; and the image processed
  again has the first one's revision name, so the store notes a conflict and keeps the first. Ask
  through indicators-service, which serves only the revision raster names at that moment.
- What was offered for a record is looked up without an index of its own: 36 ms among 100,000 outbox
  rows on a local PostgreSQL 16. Nothing deletes delivered rows today.
- The record is about the stored index image, one per index, not about the original mosaic.
- Beyond its own drone uploads, raster believes the `source_format` the calling service declared. It
  does not notice a mosaic that was saved again (other bytes), that came by another way (a remote
  address, or only `/v1/upload/raster`), an index image cut from it and sent in as a source, a
  `.vrt` written into the storage folder that points at the upload, or one processed under another
  name before this change.
- The rule about uploads guards against mistakes, not against the calling service. A service that
  holds the token and acts for the tenant can take a mark back with a false statement; what remains is
  a log line and the renamed mark. And if one tenant sent a mosaic as a drone's, a second tenant that
  has the same file may still declare it a satellite's: telling it would disclose the first upload.
- The name raster gave an old upload names no tenant, so it refuses whoever uses that address. The
  name is random and only its uploader was told it.
- A side file that is there only while the pixels are read, and gone before the version is asked for
  again, is not noticed. This, and the `.vrt` above, need write access to the disk of raster-service.
- An image without a scene id, a known boundary revision or a measured share cannot be recorded.
- raster checks that the field belongs to the tenant. It does not check the person's farm scope.
- One person may be granted both specialties. They still cannot review their own record, but two such
  people could review each other's. Whom to grant is the owner's decision.
- The system proves that the reviewer holds the lab's specialty, not where they work.
- Losing the specialty later does not undo a record; withdrawing it does.
- Tiles and thumbnails do not use the evidence rule. They show a drone image as before.
- On S3, GDAL serves a file it read earlier from its own memory. If somebody overwrites an object
  under the same name and the new bytes are then inspected, a process still reads the old ones.
  raster-service itself does not reuse a name; a person with write access to the bucket could. PR
  #2094 sets `CPL_VSIL_CURL_NON_CACHED` for the bucket. Tried here with GDAL 3.12.2 on a local
  stand-in for S3: without it the old pixels came back, with it the new ones. Not tried on a real S3.
  Superseded on 30 December 2026: PR #2275 reads every stored image through
  `object_store.open_image`, which asks the store at each open and pins one version, so GDAL's
  memory no longer answers for it.
- Each drone evidence read checks the latest history revision matching the tenant's current field
  geometry in the same query as the inspection. A missing or different revision disqualifies that
  record even while the invalidation worker has yet to mark the asset `stale`. An in-flight query
  still sees its own snapshot. This check applies to evidence readers, not tiles or thumbnails.
- Re-inspecting takes a new record for every index of the flight.

## Before enabling

1. Apply v336. Before it, a drone image is refused as today, with `drone_quality_record_not_read`.
2. Deploy raster-service.
3. An owner of the tenant grants `geospatial_quality` to the inspector and
   `geospatial_lab_review` to the lab's reviewer, two different people. **There is no route or screen for this today:** `grant_specialty`
   (`services/sahool-platform/api/routers/rbac.py`) exists and is called by nothing. Granting needs a
   script or a separate approved change; neither is built here. v317 refuses a grant to oneself.
4. There is no screen: the inspector and the reviewer use the raster-service routes.
