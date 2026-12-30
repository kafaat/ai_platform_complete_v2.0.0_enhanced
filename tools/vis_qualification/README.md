# VIS-01…20 | تأهيل الرؤية محليًا

30 ديسمبر 2026 • الأساس 1b791d94e813c06f67873c6602425fd45603791e • القرار HOLD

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
| VIS-14 | حفظ PNG وGeoJSON وبيان المصدر محليًا. لا كتابة PostGIS أو S3. |
| VIS-15 | إعادة استخدام هندسة المستشار. إدخال الأدلة في المحادثة الحية ما زال معلقًا. |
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
Example metadata for a synthetic tile (substitute the actual file digest):

```json
{"tenant":"lab","field":"A","season":"2026","day":"2026-01-01","scene":"s1",
 "source":"drone","drone_quality":{"accepted":true,"record_id":"qc1"},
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

Selected checkout only. 68 tests passed (46 new, 22 existing) plus 87 subtests.
Ruff clean. Local Uvicorn with ephemeral service token on loopback:
GET /healthz 200, POST /v1/segment manual 200, auto 503 model_not_configured.
The live SAM 2 GPU gate stopped on missing approved checkpoint digest.
No CUDA device, weights or Torch runtime available. A9 independently checked
512 exhaustive and 3,000 random masks for area and geometry, then retested
rejections for mixed tenants, invalid boxes, blank/replayed QC, re-encoded
pixels, transparency and orientation. CI status is tracked separately on the PR.

Open PR file inventories checked for direct collisions (none). No branch imported.
#2094 changes raster handling and #2116 concerns advice. Recheck both before live integration.

- #2264 @ 6a11f95716a7ed83a84613d29a2c7f5f6f466a5f (26 paths)
- #2260 @ 60f0834b68d7ca2c8c1600c2b0eb17b9c81355d1 (23 paths)
- #2254 @ f0c19dca491254d6dab1687bad8fe3d1fcd6d422 (89 paths)
- #2252 @ ce560b407b9a8ffa44114bfb2495e80205810385 (94 paths)
- #2251 @ a5bbdecc838ec1cecb8d1072ab24fd31d5fbb1f6 (91 paths)
- #2241 @ b619b85421c84b5604b05640485bf8883e23852a (1 paths)
- #2116 @ 02ea30b4fde4f498d086b82b5d0f1900d78b1970 (42 paths)
- #2094 @ 2dac7aecf69395be5277ff515cce0d4a978dbf8e (71 paths)

## SHA-256

```
ab5091257e97a7789cacf455708203efa0778b4fa2ece1459962ee9aac715873  tools/vis_qualification/evidence.py
24c4f478272448b288654faa0c3c64eeb0b0659eb09766287b57af6e48928765  tools/vis_qualification/models.py
d90d216f0c9233fab94eac6c78c78d70b17ee27c783355b2cb7997d0bd3a88ae  tools/vis_qualification/run.py
e6ab24bf29ddf8503f0041a014dc288a48b714bcbcdc3f02ac0570f8ee57fc08  tools/vis_qualification/training.py
98305e2cf08b1379cd27b1565d70f21ead5963dff01dab58348bf9cc5fc2ceb8  tests_v9/test_vis_evidence.py
c56031b0e59e9121b1005ba905c9a329c9c24a65dca879f2d0ba7bc637be9b6e  tests_v9/test_vis_models.py
86a22872dc19d80e7798885f2c4d0cf3ea80aeaed7fec8ac571855199188f259  tests_v9/test_vis_training.py
```
