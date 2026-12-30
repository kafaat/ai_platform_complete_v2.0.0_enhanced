# VIS-01…20 | تأهيل الرؤية محليًا

30 ديسمبر 2026 • الأساس 58fccd2626ac0aa757365da3ba272f17d2dd3ff9 • القرار HOLD

تبقى خدمة field-segmentation وExG وخادم sam2-inference كما هي. راجع
[شروط المقارنة المزدوجة](../../docs/SAM2_REAL_FIELD_ACCEPTANCE.md).
أداة المختبر مستقلة عن مسارات التشغيل. لا ترفع صورًا أو تختار نموذج الإنتاج أو تصدر توصيات ري.

| البند | التنفيذ وحدّ الإثبات |
|---|---|
| VIS-01 | جرد محدد لمسار SAM 2 وExG وFTW وواجهة حدود الحقول وسجل فحص الدرون ومراجعة NDVI. أُعيد استخدام mask_to_polygons من services/ai_agronomist/field_boundary_backends.py بخيار exact مع الثقوب. |
| VIS-02 | مراجعة بطاقات الترخيص أدناه. اعتماد نسخ الأوزان والتوزيع معلق. |
| VIS-03 | واجهة Segmenter.predict مشتركة ومشغّل محلي يتحقق من البصمة والنطاق قبل التشغيل. |
| VIS-04 | SAM 3 عبر Transformers. اختبار العقد فقط. |
| VIS-05 | Molmo 3 بحجمي 4B و8B. اختبار العقد فقط. |
| VIS-06 | WeVisOne 4B عبر حزمة Tencent. المقارنة على الأوزان معلقة للنماذج الأربعة. |
| VIS-07 | فحص البيانات والفصل بين المزارع والمواقع والصور المكررة. لا مجموعة يمنية معتمدة هنا. |
| VIS-08 | correct يطبق قناعي إضافة وحذف ويعيد معاينة ووسمًا للمراجعة البشرية. لا يمنح موافقة تلقائية. |
| VIS-09 | تدريب field على صور اصطناعية. |
| VIS-10 | تدريب pivot على دوائر اصطناعية. |
| VIS-11 | تدريب emergence_gap داخل مناطق الزراعة المتوقعة فقط. لا تشخيص لسبب الفراغ. |
| VIS-12 | wheat_cover ومقارنة تغير البكسلات على شبكة متطابقة. لم تختبر سلسلة حقل حقيقية. |
| VIS-13 | قراءة ملفات Sentinel-2 والدرون بعد تصدير موثوق وفحص جودة مسبق. لا جلب حي أو اتصال مباشر بقاعدة البيانات. |
| VIS-14 | حفظ PNG وGeoTIFF وGeoJSON وبيان المصدر محليًا. لا كتابة PostGIS أو S3. |
| VIS-15 | إعادة استخدام هندسة المستشار وكتالوج حقائق المالك للمراجعة المحلية. إدخال الأدلة في المحادثة الحية ما زال معلقًا. |
| VIS-16 | UNKNOWN أو CONFLICT أو REVIEW_ONLY. عتبة IoU = 0.85 تجريبية عند تمرير مرجع إلى observe. لا معايرة ميدانية. |
| VIS-17 | انحدار لوجستي صغير على RGB وExG والسياق، مع تقطير اختياري من احتمالات المعلم. التحقق بمعلم اصطناعي. لا ضبط لأوزان النماذج الكبيرة. |
| VIS-18 | قياس الزمن بعد التحميل وذروة تخصيص CUDA. لا قياس GPU فعلي أو إثبات تسريع. |
| VIS-19 | Farm180 BLOCKED_INPUT حتى اعتماد حقل القمح والموسم والقياسات وصور المقارنة واتصال القراءة. |
| VIS-20 | A9 محلي محدود. لا إيصال مختبر خارجي أو اعتماد إنتاجي. |

## تشغيل التجربة

Use an isolated, network-disabled worker with one private directory per tenant.
CPU requires Python 3.11+, NumPy and Pillow. Use training.py's manifest schema.
The human reviewer, registration, QC and tenant identity must come from trusted exports.
No signatures are verified by the CLI. Never accept these files from an HTTP caller.
Prepare opaque, north-up, cloud-screened, aligned RGB PNG tiles of at most 2048 × 2048.
Example metadata for a synthetic 5 × 4 tile with full coverage (substitute actual file digest):

```json
{"tenant":"lab","field":"A","season":"2026","day":"2026-01-01","scene":"s1",
 "field_bits":"///w","valid_bits":"///w","source":"drone","drone_quality":{"accepted":true,"record_id":"qc1"},
 "accepted":true,"sha256":"REPLACE","crs":"EPSG:4326","bbox":[44,14,44.01,14.01]}
```

For sentinel2 omit drone_quality. Use drone_quality.after_read results for drone
exports and accepted native revisions for satellite exports. Do not infer parcel
area from the fraction of a tile. The exported geometry represents foreground
union, not individual instance IDs. Stencil edits are unsigned. Save corrected
labels as grayscale PNG (0/255) before external review. Training consumes only
approved entries. For soft targets export probability rasters separately.

```sh
python -m tools.vis_qualification.training manifest.json student.json
python -m tools.vis_qualification.run --scope lab A 2026 --model student \
  --checkpoint student.json --expected "$APPROVED_SHA256" --prompt field \
  --image tile.png --metadata tile.json --output review.zip
python -m pytest -m unit -q tests_v9/test_vis_*.py tests_v9/test_sam2_live_gpu_gate.py tests_v9/test_field_boundary_backends_v59_5.py
```

For CUDA set HF_HUB_OFFLINE=1 and TRANSFORMERS_OFFLINE=1 before startup.
Use approved immutable materialized snapshots and a trusted digest in the format
of models._checkpoint_digest. Select sam3, molmo3-4b, molmo3-8b or wevisone-4b
with a noun phrase such as "farm plot". Use native Transformers support for
SAM 3 and Molmo 3 and an isolated reviewed WeVisOne SDK for Tencent.
Runtime compatibility remains unverified. Keep SAM 2 as paired baseline.
Record identical scene bytes, reviewed truth, field groups, warm p50/p95,
peak memory, instance metrics and boundary F1 separately before any switch.

## Licenses and evidence

- [SAM License](https://github.com/facebookresearch/sam3/blob/main/LICENSE) and [gated weights](https://huggingface.co/facebook/sam3). Verify access and terms for the pinned revision.
- [Molmo 3 4B](https://huggingface.co/allenai/Molmo3-4B) and [8B](https://huggingface.co/allenai/Molmo3-8B) model cards list Apache-2.0.
- [WeVisOne 4B](https://huggingface.co/tencent/WeVisOne-VL-4B/blob/main/LICENSE) lists Apache-2.0 with third-party exceptions. No weights or SDK vendored.

Historical selected checkout only. 68 tests passed (46 new, 22 existing) plus 87 subtests.
Ruff clean. Local Uvicorn with ephemeral service token on loopback:
GET /healthz 200, POST /v1/segment manual 200, auto 503 model_not_configured.
The live SAM 2 GPU gate stopped on missing approved checkpoint digest.
No CUDA device, weights or Torch runtime available. A9 independently checked
512 exhaustive and 3,000 random masks for area and geometry, then retested
rejections for mixed tenants, invalid boxes, blank/replayed QC, re-encoded
pixels, transparency and orientation. CI status is tracked separately on the PR.

Parent #2270 superseded #2266 after #2269 changed shared inventories. #2267 and #2094
were reviewed for imagery compatibility. #2251 and #2252 share generated
inventories. No other branch was merged.

### Local spatial replay and owner context

run.run now returns the in-memory packet as well as exporting it. The private
archive includes mask.tif (EPSG:4326, area pixels, foreground 255, background 0).
A 5 by 4 hole fixture passed GDAL inspection and GeoJSON to GeoPackage to
raster replay with identical pixels. This is local GIS, not a PostGIS receipt.
Observation checksums detect edits, not authorship. Use trusted lab inputs only.

Call evidence.review_context(packet, scope=scope, load_owner=reader, today=utc_day)
with an authenticated fresh reader accepting tenant, field and season. Same-day
facts are separate from segmentation and do not establish same-scene identity.
The real canonical composer and fact catalog were exercised on synthetic data.
Each index requires matching dated validated provenance. Missing scope, owner
limitations or lack of eligibility withhold facts. Current live spectral outputs
may lack tenant/season binding. No live chat or production data was connected.
72 selected tests passed under C locale including the unmodified locale guard,
plus 87 subtests. Earlier run counts below are historical.

CPU end-to-end rerun with the four synthetic datasets from test_vis_training.py,
using both command-line entry points. Foreground pixels equalled the sum of
exported polygon pixels in every case. Field 425, pivot 377, wheat cover 580,
emergence gap 187. These are fixture counts, not field quality metrics.
Initial CI lint E402 and B905 corrected. Local checks use the repository ruff.toml.

The locale guard reproduced three offending tests on the first Carrier 20 revision.
Four explicit UTF-8 writes fixed all three files. Under LC_ALL=C PYTHONUTF8=0,
69 selected tests passed including the unchanged no-new-locale-debt check.
No change to the debt baseline. The first Carrier 20 governance run passed all four jobs.


## Follow-up to #2270 at 647d3e0d

Separate qualification branch for carrier 23. No service imports these tools.
For each trusted export supply field_bits (registered parcel footprint) and
valid_bits (owner QC excluding clouds, shadows, missing samples and invalid
sensor pixels). Use evidence.pack_bits on aligned boolean arrays, row-major,
MSB first with zero padding. Absent or malformed planes fail closed. Black fill
is removed even if marked valid. Require 60% of the field before inference and
60% common support before reporting gain or loss. Unknown pixels are excluded
from IoU, polygons and change. Read GeoTIFF 127 as NoData, 0 as observed
background and 255 as foreground. Binary training and manual correction require
fully observed crops. Never use PNG alone to infer loss.

Reproduced false loss of 340/400 before repair. Checked 239 versus 240 valid
pixels, disjoint validity, field denominators and five independent abstention
conditions. GDAL reported 60% valid at the boundary. Local run yielded 80 passes
and 87 subtests, with PostGIS and GPU deferred. The real advisor measurement
reader, canonical composer and Arabic evidence selection ran with synthetic
owner data and a scoped ai_context_pack. No deployed chat endpoint was used.

Run the PostGIS test in the disposable integration job with TEST_DATABASE_URL
and FIELD_GEOMETRY_CERTIFICATION_REQUIRED=1. It compares all pixel centres,
NoData, hole and CRS inside a rolled-back transaction. Run the GPU smoke test
separately per adapter with VIS_GPU_MODEL and VIS_GPU_CASE, as documented in
test_vis_models.py. No device or approved snapshots were available locally.
Hospital review and an external lab receipt are separate from CI. HOLD.

[PostGIS live run](https://github.com/kafaat/ai_platform_complete_v2.0.0_enhanced/actions/runs/52796209470/job/163421862197)
on e802dbe7 explicitly passed test_vis_postgis_mask_raster_and_vector.
The subsequent fix reads the mandatory certification switch before dependency imports
so missing dependencies cannot turn a required proof into a skip.
81 selected checks passed locally including the import-order guard. Recheck CI on this head.

## SHA-256

```
0aa27b3dcfc67cf3e71c154c959626175f92618ac46b11ffda9bb0f2f6fdd4dd  tools/vis_qualification/evidence.py
e1bc9b4d9d556fdd67ec95b9ee07d2e6dd5aedcdadfbcf5c5d2e5ae9916872c0  tools/vis_qualification/models.py
dc8040dea353100193b7540dcc206c0fa57585703c311af005f71277028c5817  tools/vis_qualification/run.py
e6d166bd61ff7563a88ba1fdfb3986736f9ef0064a3463c378d4769b8500a556  tools/vis_qualification/training.py
2ec89f4e50207f5ea69ee1c40b9a45fcb2b44443f39099da4c34b0e6d15e518f  tests_v9/test_vis_masks.py
e5ba92fd67f9cb241299fe5693a64e46fb803021db77e611278d06a60a6bd198  tests_v9/test_vis_models.py
62aceaa350f049cdf30da36516dd77b672d7ee6d4b5a85e13f235e85121c5236  tests_v9/test_vis_training.py
```
