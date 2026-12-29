# نشر خادم استدلال SAM2 (GPU/CUDA) — تفعيل التقطيع التلقائيّ/الهجين

> **سياسة الصدق:** هذا الدليل لتشغيل خادم استدلال **حقيقيّ** على عتاد GPU لديك
> (مثل RTX 4090). الكود مكتوب وصحيح لكنّه **لم يُختبَر على عتاد** في بيئة التطوير
> (لا GPU/CUDA ولا أوزان). يجب التحقّق من: تحميل النموذج، جلب الصورة، وجودة
> القناع→المضلّع، على عتادك. الخدمة **لا تُلفّق** أقنعة أو هندسة: غياب النموذج أو
> تعذّر جلب الصورة يُرجِع **503/422 صادقاً**، لا مضلّعاً اصطناعيّاً.

## ما الذي يفعله هذا

`services/field-segmentation` جاهزة للنموذج: مساراها `auto`/`hybrid` يرسلان طلب
HTTP إلى `SEGMENTATION_INFERENCE_URL` ويتحقّقان من الهندسة العائدة عبر
`normalize_polygon`. بدون خادم استدلال مُهيّأ تردّ **503 صادقاً**. هذا الدليل ينشر
خادم الاستدلال (`services/sam2-inference`) خلف **profile=gpu** فقط — الحزمة
الافتراضيّة (CPU فقط) لا تتطلّب GPU ولا تتأثّر.

العقد بين الخدمتين (مطابق بلا تغيير كود):

- **الطلب** (يرسله `field-segmentation._post_inference`، ترويسة `X-Agent-Token`):
  ```json
  {
    "mode": "auto" | "hybrid",
    "field_bbox": [min_lon, min_lat, max_lon, max_lat],
    "image_ref": "<COG URL أو null>",
    "user_polygon": [[lon, lat], ...]
  }
  ```
- **الاستجابة** (يتحقّق منها `field-segmentation.normalize_polygon`):
  ```json
  { "geometry": { "type": "Polygon", "coordinates": [[[lon, lat], ...]] } }
  ```

## المتطلّبات المسبقة

1. **GPU + NVIDIA Container Toolkit** على المضيف (تمرير GPU للحاوية):
   ```bash
   # تثبيت toolkit (Ubuntu/Debian) — راجع توثيق NVIDIA الرسميّ للإصدار الأحدث.
   sudo apt-get install -y nvidia-container-toolkit
   sudo nvidia-ctk runtime configure --runtime=docker
   sudo systemctl restart docker
   # تحقّق:
   docker run --rm --gpus all nvidia/cuda:12.1.1-base-ubuntu22.04 nvidia-smi
   ```
2. **Docker Compose v2** (لدعم `deploy.resources.reservations.devices`).

## الخطوة ١ — تنزيل أوزان SAM2

نزّل checkpoint من مستودع Meta الرسميّ (facebookresearch/sam2). الافتراض في الكود
هو **hiera large**:

- صفحة الأوزان: <https://github.com/facebookresearch/sam2#model-description>
- الرابط المباشر (large):
  <https://dl.fbaipublicfiles.com/segment_anything_2/072824/sam2_hiera_large.pt>

من جذر المستودع على مضيف GPU، استعمل مسار التزويد الذي يفرض البصمة قبل
نشر الملف في مجلد الأوزان:

```bash
python scripts/ops/provision_sam2_checkpoint.py --output-dir sam2-models
python scripts/ops/provision_sam2_checkpoint.py --output-dir sam2-models --check
```

البصمة المنشورة والمقيسة من الملف الرسمي:
`7442e4e9b732a508f80e141e7c2913437a3610ee0c77381a66658c3a445df87b`،
والحجم 897952466 بايت. [مصدر البصمة وقياسها](../certification/evidence/chatgpt_w5_20261017/sam2/README.md).
الأداة تكتب ملفاً مؤقتاً ثم تتحقق من الحجم والبصمة قبل الاستبدال الذري؛ عند انقطاع
التنزيل أو اختلافه يبقى الوزن السابق ولا يظهر ملف نهائي جديد. لا تستورد Torch.
احتفظ بمخرج JSON مع إيصال النشر؛ نجاح التنزيل لا يثبت استدلال GPU.

التحقق مخصص لـ **SAM2 Hiera Large (July 2024)** فقط. الأوزان الأخرى تحتاج
بصمة مستقلة معروفة المصدر وإعداداً مطابقاً؛ لا تستخرج بصمة من تنزيل مجهول ثم تعتمدها.

## الخطوة ٢ — مجلد الأوزان

المسار الفعلي في `docker-compose.v9.yml` هو bind mount للقراءة فقط:
`./sam2-models:/models:ro`. الأمر السابق يضع الملف في هذا المجلد مباشرة؛ لا تحتاج
إلى إنشاء volume منفصل أو نسخ ملف غير متحقق منه إلى الحاوية.

## الخطوة ٣ — اضبط البيئة (`.env`)

```dotenv
# توكن خدمة-لخدمة (نفس قيمة field-segmentation).
SAHOOL_AGENT_TOKEN=<توكن قويّ عشوائيّ>

# تفعيل المسار من field-segmentation نحو خادم SAM2.
SEGMENTATION_BACKEND=sam2
SEGMENTATION_INFERENCE_URL=http://sahool-sam2-inference:8080/v1/predict

# إعداد الوزن الذي تحققت منه أداة التزويد.
SAM2_CHECKPOINT=/models/sam2_hiera_large.pt
# Published and independently measured July 2024 Hiera Large digest.
SAM2_CHECKPOINT_SHA256=7442e4e9b732a508f80e141e7c2913437a3610ee0c77381a66658c3a445df87b
SAM2_MODEL_CFG=sam2_hiera_l.yaml
```

> **مهمّ:** `SEGMENTATION_BACKEND`/`SEGMENTATION_INFERENCE_URL` لا تؤثّران إلّا حين
> ترفع profile=gpu (خادم SAM2 قيد التشغيل). بدونه `field-segmentation` تردّ 503
> صادقاً كالمعتاد — لا انكسار في الحزمة الافتراضيّة.

## الخطوة ٤ — البناء والتشغيل (profile=gpu)

البناء لا يحتاج GPU ولا أسرار التشغيل؛ الاستدلال يحتاج CUDA فعليّاً. استعمل
`docker-bake.gpu.hcl` لبناء الصورة وحدها، لأنّ `docker compose build` يستوفي
متغيّرات المكدّس كلّه قبل البناء. `SAM2_UBUNTU_MIRROR` أدناه هو أصل مرآة Ubuntu
موثوقة وقابلة للوصول من مضيف البناء، دون لاحقة `/ubuntu`؛ يمرّره الأمر إلى
`DEBIAN_MIRROR` الموجود في Dockerfile. لا يغيّر هذا تثبيت SAM2 أو بصمة الأوزان.

```bash
# من جذر المستودع. استعمل اسم مشروع Compose القائم نفسه. الصدفة لا تقرأ .env:
# إن ضُبط COMPOSE_PROJECT_NAME أو SAM2_INFERENCE_HOST_PORT هناك وحده فصدِّرهما أوّلاً
# (لا تستورد .env كاملاً بـsource: بعض قيمه غير مقتبسة للصدفة، مثل METNO_USER_AGENT)،
# وإلّا بحث --no-build عن صور sahool-* وفحص الجاهزيّة المنفذَ 8080.
for key in COMPOSE_PROJECT_NAME SAM2_INFERENCE_HOST_PORT; do
  value="$(sed -n "s/^${key}=//p" .env | tail -n 1)"
  case "$value" in
    \"*\") value="${value#\"}"; value="${value%\"}" ;;
    \'*\') value="${value#\'}"; value="${value%\'}" ;;
    *) value="${value%% #*}" ;;
  esac
  [ -n "$value" ] && export "$key=$value"
done
export COMPOSE_PROJECT_NAME="${COMPOSE_PROJECT_NAME:-sahool}"
: "${SAM2_UBUNTU_MIRROR:?اضبط أصل مرآة Ubuntu الموثوقة والقابلة للوصول}"
export TESTED_SHA="$(git rev-parse HEAD)"
export SAHOOL_BUILD_ID="local-$TESTED_SHA"
docker buildx bake -f docker-bake.gpu.hcl --progress=plain \
  --set "sahool-sam2-inference.args.DEBIAN_MIRROR=${SAM2_UBUNTU_MIRROR}" \
  --set "sahool-sam2-inference.args.PIP_INDEX_URL=https://pypi.org/simple" \
  sahool-sam2-inference
```

يتطلّب التشغيل ملفّ بيئة v9 الصحيح وتوكن الخدمة وبصمة الوزن من الخطوة السابقة.
يجب أن تكون صورة `sahool-field-segmentation` مبنيّة مسبقاً بالاسم نفسه عند استخدام
`--no-build`. لا تضع أسراراً وهميّة لتجاوز فحص Compose.

```bash
# v9 + GPU overlay — يربط مسار الاستدلال ويعرض فحص SAM2 على loopback المضيف:
docker compose -p "$COMPOSE_PROJECT_NAME" \
  -f docker-compose.v9.yml -f docker-compose.v9.gpu.yml --profile gpu up -d --no-build \
  sahool-sam2-inference sahool-field-segmentation
```

تحقّق من تحميل النموذج:

```bash
# داخل الشبكة الداخليّة (أو عبر exec):
docker exec -it sahool-v9-sam2-inference \
  python -c "import urllib.request,json; print(urllib.request.urlopen('http://localhost:8080/readyz').read().decode())"
# المتوقّع: status=ready، model_loaded=true، implemented_runtime=true،
# artifact_digest_verified=true، وartifact_digest يطابق البصمة المعتمدة.
# عند 503 راجع reason_code وreason وسجلّ الخدمة (لا CUDA؟ أوزان مفقودة؟).

# البوّابة تقرأ البصمة من بيئة عمليّتها؛ وجودها في .env وحده لا يصدّرها إلى Python.
SAM2_CHECKPOINT_SHA256=7442e4e9b732a508f80e141e7c2913437a3610ee0c77381a66658c3a445df87b \
  SAM2_BASE_URL="http://127.0.0.1:${SAM2_INFERENCE_HOST_PORT:-8080}" \
  python scripts/e2e/sam2_live_gpu_gate.py
```

نجاح البوّابة يثبت استجابة جاهزيّة متّسقة مع هويّة الوزن، ولا يثبت نجاح التنبّؤ
أو جودة الحدود. يلزم طلب حقيقيّ وصورة حقل مثبتة المصدر بعده؛ اتّبع
[خطة التشغيل وقبول الحقول](SAM2_REAL_FIELD_ACCEPTANCE.md).

## الخطوة ٥ — التحقّق عبر مسار المنصّة

المسار العامّ هو `POST /api/segmentation/v1/segment` مع JWT مستخدم؛ تمرّره المنصّة
إلى خدمة التقطيع بتوكن الخدمة. يستخدم العقد العامّ `bbox` و`hints`، بينما أمثلة
العقد الداخليّ أدناه تستخدم `field_bbox` و`user_polygon`. شغّل
`scripts/e2e/segmentation_platform_live_gate.py` مع `SEGMENTATION_REQUIRE_MODEL=true`
و`SEGMENTATION_MODE=auto` أو `hybrid` للتحقّق من المسار العامّ بعد جاهزيّة SAM2.
يمكن استدعاء `field-segmentation` مباشرة بمسار `/v1/segment` للتشخيص الداخليّ:

```bash
# auto: تقطيع كامل من صورة الـbbox.
curl -s -X POST http://sahool-field-segmentation:8000/v1/segment \
  -H "X-Agent-Token: $SAHOOL_AGENT_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "mode": "auto",
    "field_bbox": [44.20, 15.30, 44.22, 15.32],
    "image_ref": null
  }'

# hybrid: مُوجَّه ببادرة المستخدم (مركز/مربّع user_polygon).
curl -s -X POST http://sahool-field-segmentation:8000/v1/segment \
  -H "X-Agent-Token: $SAHOOL_AGENT_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "mode": "hybrid",
    "field_bbox": [44.20, 15.30, 44.22, 15.32],
    "user_polygon": [[44.205,15.305],[44.215,15.305],[44.215,15.315],[44.205,15.315]]
  }'
```

النجاح يردّ:
```json
{ "mode": "auto", "geometry": { "type": "Polygon", "coordinates": [[...]] }, "source": "sam2" }
```

## مصدر الصورة

- يقبل `image_ref` رابط COG عبر **HTTPS فقط** إلى مضيف مسموح في
  `SAM2_IMAGE_HOST_ALLOWLIST`؛ الافتراض مضيفا دلو `sentinel-cogs` العامّ. يرفض
  HTTP وS3 والمسارات المحلّيّة وروابط المضيفين غير المسموحين بـ422 قبل GDAL.
  لا تعطّل هذا القيد لأجل الاختبار؛ استعمل أصلاً مسموحاً أو اضبط مضيف اختبار
  موثوقاً بعينه على الحاوية المعزولة.
- إن كان `image_ref=null` يستعلم الخادم **Element84 STAC**
  (`sentinel-2-l2a`) عن أحدث صورة صافية للـ`field_bbox` ويستخدم أصل `visual` (RGB).
- للمقارنة، ثبّت رابط الأصل وتاريخ الصورة وبصمة بايتاتها. لا تستعمل بحث
  «أحدث صورة» لكلّ نموذج، فقد تختلف الصورتان.
- تعذّر إيجاد/قراءة صورة ⇒ **503 صادق** (`no_imagery_for_bbox` /
  `image_read_failed`)، لا اختراع.

## مصفوفة الأخطاء الصادقة (لا تلفيق)

| الحالة | الردّ |
|---|---|
| النموذج غير محمّل (لا CUDA / أوزان مفقودة) | `503 model_not_loaded` مع `load_error_present`؛ التشخيص في `/readyz` عبر `reason_code` و`reason` |
| لا توكن صالح | `401` |
| لا `image_ref` ولا `field_bbox` | `422 no_image_and_no_bbox` |
| رابط صورة غير مسموح | `422 image_ref_not_allowed` |
| لا صورة Sentinel صافية للنطاق | `503 no_imagery_for_bbox` |
| تعذّرت قراءة COG (شبكة/مصدر) | `503 image_read_failed` |
| SAM2 لم يُنتج قناعاً / قناع فارغ | `500 no_mask` / `500 empty_mask` |
| تعذّر تحويل القناع لمضلّع صالح | `500 no_polygon` / `degenerate_polygon` |

## ملاحظات الجودة (يجب التحقّق على عتادك)

- **جودة التقطيع تعتمد على النموذج + الصورة:** الغيوم، الدقّة (Sentinel-2 = 10م)،
  وتوقيت الصورة كلّها تؤثّر. SAM2 عامّ (segment-anything) لا مُدرَّب على الحقول
  تحديداً — البادرة (نقطة مركز/مربّع user_polygon) توجّهه، لكن دقّقها على بياناتك.
- **البادرة:** تبدأ `auto` من مركز الصورة. مع `exg` أو `auto_exg` قد تستبدلها
  `_apply_preprocessing` بنقطة ومربّع لمكوّن غطاء نباتيّ متّصل واحد. في الهجين
  يُستخدم المكوّن تحت النقرة إن وجد؛ أمّا بادرة مضلّع المستخدم فتُحفظ.
  سجّل الإعداد الفعليّ والبادرة الناتجة عند قياس الجودة.
- **decimation:** نحدّ أبعاد القراءة بـ`MAX_IMAGE_DIM` (افتراضاً 1024px) لحماية
  ذاكرة GPU. ارفعها لو احتجت تفاصيل أدقّ وذاكرتك تكفي.
- **pip-audit:** شغّله على صورة الـGPU النهائيّة لديك بعد البناء
  (`pip-audit` على `services/sam2-inference/requirements.txt` + ما يثبّته
  Dockerfile من torch/sam2). فحص التبعيات وبناء الصورة لا يثبتان استدلال CUDA؛
  إثباته يحتاج تشغيل النموذج على GPU.
