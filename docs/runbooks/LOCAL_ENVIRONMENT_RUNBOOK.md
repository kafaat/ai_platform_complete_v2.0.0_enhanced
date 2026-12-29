# تشغيل المنصّة في البيئة المحليّة — Runbook قابل للنسخ

مرجعه شجرة main بعد دمج ARCH-S3 (#864). كلّ كتلة أوامر هنا **قابلة للّصق كما هي**
من جذر المستودع. المرجع القانونيّ للطوبولوجيا `docker-compose.v9.yml`
ومعه `docker-compose.v9.gpu.yml` عند استخدام GPU. يعرض
`docker compose -f docker-compose.v9.yml -f docker-compose.v9.gpu.yml --profile gpu config --services`
الخدمات المختارة بعد تجهيز البيئة. يرتّب هذا الدليل
إقلاعه مرحليّاً ويسمّي نقاط التحقّق.

> **قاعدة أمن غير قابلة للتفاوض**: ملفّ `.env` الحقيقيّ لا يُلتزم أبداً
> (`.gitignore` يمنعه ويستثني `.env.example` وحده). لا تطبع قيمه في سجلّات
> ولا تلصقه في محادثات. عند الشكّ افحص **المفاتيح فقط**.

---

## ٠) المتطلّبات

- Docker Engine + Docker Compose v2 (`docker compose version`).
- Python **3.12** لاختبارات المضيف. لا تستعمل Python 3.13 مع
  `tests_v9/requirements-test.txt`: الحزمة المثبّتة `scipy==1.13.1` لها عجلة
  Windows لـ3.12 ولا تملك عجلة لـ3.13، فيحاول `pip` البناء عبر Meson ويفشل إن لم
  توجد سلسلة C/C++؛ هذا عدم توافق إصدار، لا عطل PostgreSQL.
- ≥ 8 GB RAM للنواة (المراحل أ+ب)، و≥ 16 GB لجناح RAG والأجنحة الاختياريّة.
- منافذ حرّة محليّاً: `80` و`443` (nginx) و`127.0.0.1:5432` (postgres)
  و`127.0.0.1:9000/9001` (MinIO).

```bash
docker compose version
git rev-parse --short HEAD   # وثّق الشجرة التي تشغّلها
```

### Windows/PowerShell — تعذّر الاتصال بـ `dockerDesktopLinuxEngine`

إذا عرض Compose أسماء الصور ثم ظهر `The system cannot find the file specified`
عند فتح قناة `dockerDesktopLinuxEngine`، فقد توقف الاتصال بالمحرّك قبل بناء الصور.
افتح Docker Desktop من قائمة Start، أو شغّل `docker desktop start` إذا كان الأمر متاحاً.
انتظر جاهزية المحرّك ثم افحص الوجهة من نافذة PowerShell نفسها.

```powershell
docker context ls
docker info --format '{{.OSType}}'
```

المتوقّع `linux` ورمز خروج صفر. إذا ظهر `windows`، اختر **Switch to Linux containers**
من قائمة Docker Desktop. إذا بقي الاتصال متعذراً، تحقّق من `wsl --status` ومن تشغيل
**Use the WSL 2 based engine** في إعدادات Docker Desktop عند استخدام GPU.
تحقّق أيضاً مما إذا كان `DOCKER_CONTEXT` أو `DOCKER_HOST` يوجّه هذه النافذة إلى
محرّك آخر. [دليل Docker Desktop على Windows](https://docs.docker.com/desktop/features/wsl/)

لإعادة محاولة بناء GPU، جهّز ملف `.env` المحلي وفق القسم ١ ثم نفّذ الأمر
التالي من نسخة Git نظيفة في الإصدار المطلوب. يستخرج السكربت معرّف البناء من Git
ويتحقّق من نموذج Compose قبل بدء البناء.

```powershell
.\scripts\build-immutable.ps1 -Gpu -NoCache
```

#### بناء صور GPU بلا أسرار التشغيل (`docker-bake.gpu.hcl`)

`docker compose -f docker-compose.v9.yml -f docker-compose.v9.gpu.yml --profile gpu build`
يستوفي نموذج Compose **كاملاً** قبل أن يبني: كلّ `${VAR:?}` في كلّ خدمة (نحو ٥٧ سرّاً،
وخدمات الملفّات الأخرى غير المفعّلة ضمنها) يجب أن يُضبط لبناء صورتين، ويتوقّف Compose
عند **أوّل** متغيّر ناقص فيتكرّر الفشل سرّاً بعد سرّ (GPU-BUILD-NEEDS-RUNTIME-SECRETS-01).
المسار البنائيّ وحده هو Buildx Bake: يقرأ `docker-bake.gpu.hcl` فقط، فلا يحتاج `.env`
ولا سرّاً. هدفاه `sahool-edge` (`services/edge-inference/Dockerfile.arm64` مع
`EDGE_REQUIREMENTS=requirements-gpu.txt`) و`sahool-sam2-inference`
(`services/sam2-inference/Dockerfile` مع `PYTORCH_CUDA_IMAGE`)، بالوسائط والقيم الافتراضيّة
نفسها في `docker-compose.v9.gpu.yml`. وتسجّل كلّ صورة الالتزام الذي بُنيت منه، فيلزم ضبط
`TESTED_SHA` (٤٠ خانة) و`SAHOOL_BUILD_ID` قبل البناء، وإلّا رفضه Dockerfile. ويفشل
`tests_v9/test_gpu_bake_matches_compose_overlay.py` إن افترق الملفّان.

```powershell
# PowerShell، من جذر المستودع
$env:COMPOSE_PROJECT_NAME = 'sahool'   # الاسم نفسه الذي ستشغّل به Compose
$env:TESTED_SHA = git rev-parse HEAD
$env:SAHOOL_BUILD_ID = "local-$($env:TESTED_SHA.Substring(0,12))"
docker buildx bake -f docker-bake.gpu.hcl --print   # التعريف المحلول، بلا بناء
docker buildx bake -f docker-bake.gpu.hcl            # الصورتان
docker buildx bake -f docker-bake.gpu.hcl sahool-sam2-inference
# مرآة PyPI أو صورة PyTorch أخرى (فارغ = الافتراضيّ، كـ${VAR:-default} في Compose):
$env:PIP_INDEX_URL = 'https://pypi.org/simple'; docker buildx bake -f docker-bake.gpu.hcl
```

```bash
# bash، من جذر المستودع
export COMPOSE_PROJECT_NAME=sahool TESTED_SHA="$(git rev-parse HEAD)"
export SAHOOL_BUILD_ID="local-${TESTED_SHA:0:12}"
docker buildx bake -f docker-bake.gpu.hcl --print
docker buildx bake -f docker-bake.gpu.hcl
PIP_INDEX_URL=https://pypi.org/simple docker buildx bake -f docker-bake.gpu.hcl sahool-edge
```

تُوسَم الصورتان `<COMPOSE_PROJECT_NAME>-<service>`، وهو الاسم الذي يعطيه Compose لخدمة
مبنيّة بلا `image:`. Bake يقرأ المتغيّرات من الصدفة لا من `.env`، فاضبط
`COMPOSE_PROJECT_NAME` نفسه للأداتين (أو مرّر `-p sahool` إلى Compose)، ثمّ يشغّل
`docker compose ... --profile gpu up -d --no-build` هذه الصور بدل إعادة بنائها. وصورة
`build-immutable` تبقى طريق الإصدار: هذا المسار للبناء المحلّيّ على جهاز المطوّر.

**قبل التشغيل** (`up` يحتاج الأسرار فعلاً)، اعرض **كلّ** الناقص في تقرير واحد بدل
اكتشافه واحداً بعد واحد. يطبع الأسماء ومواضعها (`file:line (service)`) ولا يطبع قيمة:

```powershell
py scripts\runtime\env_doctor.py --mode compose-vars -f docker-compose.v9.yml -f docker-compose.v9.gpu.yml
```

```bash
python scripts/runtime/env_doctor.py --mode compose-vars -f docker-compose.v9.yml -f docker-compose.v9.gpu.yml
# --env-file <path> لملفّ غير .env، و--format json للآلة. رمز الخروج 1 ما بقي ناقص.
```

لاختبار إتاحة البطاقة للحاويات وتشغيل SAM2 بعد البناء، اتّبع
[دليل تشغيل GPU](../backend/RTX5090_GPU_ENABLEMENT_REPORT_20260702.md#windows--wsl2-runbook-rtx-5090-laptop--blackwell-sm_120).

### Windows/PowerShell — تثبيت Python الصحيح جنباً إلى جنب

PostgreSQL المثبّت على Windows **ليس** قاعدة هذا التشغيل. الصورة القانونية في
`docker-compose.v9.yml` هي `postgis/postgis:15-3.4`، وكل الخدمات تتصل باسم
`sahool-postgres:5432` داخل شبكة Compose. لا تحدّث PostgreSQL المضيف ولا تمرّر
مساره إلى الاختبارات؛ تحقّق فقط أنه لا يحتجز المنفذ المضيف `5432`.

نفّذ الكتلة التالية من PowerShell في جذر المستودع. هي تُبقي Python 3.13 كما هو
وتنشئ بيئة مستقلة بـ3.12، ولا تعتمد على `py` launcher:

```powershell
$ErrorActionPreference = 'Stop'

winget install --exact --id Python.Python.3.12 --scope user

$Py312 = Join-Path $env:LOCALAPPDATA 'Programs\Python\Python312\python.exe'
if (-not (Test-Path $Py312)) {
  throw "Python 3.12 was not found at $Py312. Reopen PowerShell after winget finishes."
}

& $Py312 -c "import sys; assert sys.version_info[:2] == (3,12), sys.version; print(sys.executable, sys.version)"
& $Py312 -m venv .venv-py312
$VenvPython = Join-Path $PWD '.venv-py312\Scripts\python.exe'

& $VenvPython -m pip install --upgrade pip setuptools wheel
# حاجب مبكر: يجب تنزيل wheel، ولا يجوز السقوط إلى Meson/source build.
& $VenvPython -m pip install --only-binary=:all: scipy==1.13.1
& $VenvPython -m pip install -r requirements-dev.txt -r tests_v9/requirements-test.txt
& $VenvPython -c "import sys, scipy; assert sys.version_info[:2] == (3,12); assert scipy.__version__ == '1.13.1'; print('host-test-runtime=OK', sys.version, scipy.__version__)"
```

تحقّق من ملكيّة المنفذ قبل تشغيل الحاوية:

```powershell
Get-NetTCPConnection -LocalPort 5432 -State Listen -ErrorAction SilentlyContinue |
  Select-Object LocalAddress,LocalPort,OwningProcess
docker compose -f docker-compose.v9.yml config --quiet
docker compose -f docker-compose.v9.yml up -d sahool-postgres
docker compose -f docker-compose.v9.yml ps sahool-postgres
docker compose -f docker-compose.v9.yml exec -T sahool-postgres `
  psql -U sahool_user -d sahool -c "SELECT version(), postgis_version();"
```

إذا كشف الأمر الأول خدمة PostgreSQL مضيفة على `5432`، أوقف **تلك الخدمة مؤقتاً**
أو حرّر المنفذ قبل `compose up`. لا تغيّر صورة PostgreSQL ولا تثبّت خادماً جديداً
على Windows لمعالجة هذا التعارض.

## ١) تهيئة البيئة

```bash
[ -e .env ] || (umask 077; set -C; cat .env.example > .env)
# عدّل الأسرار المحليّة على الأقلّ:
#   POSTGRES_PASSWORD / DB_PASSWORD / APP_DB_PASSWORD / JWT_SECRET
#   MINIO_ROOT_USER / MINIO_ROOT_PASSWORD
# يشترط ملف v9 قيمتين غير فارغتين لخدمة Sentinel Hub MCP حتى عند تشغيل خدمة أخرى.
# SH_CLIENT_ID وSH_CLIENT_SECRET مطلوبان لتصيير Compose. اعتماد CDSE للراستر منفصل.
```

ملاحظتان مقيستان من عقد compose↔env:

- `RAG_RETRIEVAL_SHADOW` افتراضيّه `false` — **أبقِه كذلك محليّاً**؛ حارس
  التقارب (`scripts/architecture/rag_authority_convergence_guard.py`) يفرض
  أنّ الظلّ معطَّل افتراضيّاً في مرحلة parity، وفشل القناة القانونيّة تسجيل
  صريح لا سقوط صامت.
- كلّ متغيّر يستهلكه compose مُعلَن في `.env.example` — بوّابة
  `compose_env_contract_gate` تحجب أيّ متغيّر غير مُعلَن.

### معالجة خدمتين اختياريتين في مشروع v27 محلي قائم

شغّل الفحص من جذر المشروع الأصلي على Docker Desktop المحلي. استخدم بيئة
المشغّل نفسها. أضف `--env-file` متبوعاً بالمسار إذا كانت القيم محفوظة في
ملف آخر. احذف `--gpu` إن لم تُستخدم إضافة GPU.

```powershell
py scripts\runtime\v27_optional_services.py --gpu
```

يعرض الفحص أسماء المدخلات الناقصة فقط. استعد القيم الأصلية من مخزن
أسرار النشر مع هوية البناء الفعلية. لا تستبدل ملف البيئة ولا تغيّر
مفاتيح Redis أو إثبات المستأجر على جانب واحد. بعد نجاح تصيير Compose،
يعرض `stop_candidates` الخدمات التي ينطبق عليها العطل. لإيقافها فقط
استخدم الأمر التالي.

```powershell
py scripts\runtime\v27_optional_services.py --gpu --apply
```

إذا تعذّر تصيير Compose وتكرّر خروج البوت، يمكن حصر الإيقاف بالحالة
الحيّة قبل استرداد الإعدادات.

```powershell
py scripts\runtime\v27_optional_services.py --gpu --stop-unconfigured
```

يتحقق هذا الخيار من هوية المشروع ودليله ومعرّفات الحاويات العاملة.
يوقف البوت في حالة `restarting` مع غياب الرمز، وعامل التعلم في حالة
`unhealthy` إذا كان النشر معطلاً في العامل والمنصة معاً. تعني
`stopped` أنه أُعيد فحص حالة الخروج. يبقى رمز الخروج 1 عند وجود
`blocked` حتى إن نجح الإيقاف. لا ينشئ أيّ خيار أسراراً أو حاويات.
أعد الفحص بعد استرداد البيئة. تحقق من ثبات الحالة خلال الدقائق التالية.

لمنع إعادة تشغيل الخدمتين في الإقلاع اللاحق أضف تراكب v27 صراحةً عند
كل أمر تشغيل. المثال التالي يفحص التكوين فقط. احتفظ بالوسائط نفسها
مع أمر التشغيل المعتاد. احذف سطر إضافة GPU عند عدم استخدامها.

```powershell
$stack = @('-p', 'v27', '--env-file', '.env', '-f', 'docker-compose.v9.yml')
$stack += @('-f', 'docker-compose.v9.gpu.yml', '--profile', 'gpu')
$stack += @('-f', 'docker-compose.v27.local.yml')
docker compose @stack config --quiet
```

تأكد من أن `COMPOSE_PROFILES` لا يختار الخدمتين تلقائياً. استهداف
خدمة باسمها يفعّلها ولو غاب ملف تشغيلها. يستمر Compose في طلب متغيّرات
`${VAR:?}` الإلزامية حتى للخدمات المستبعدة، ومنها `TELEGRAM_WEBHOOK_SECRET`.
لا تفعّل `v27-telegram` قبل ضبط رمز حقيقي والتحقق من نبضة البوت.
لا تفعّل `v27-learning` أو ناشري NATS استجابةً لفحص صحة فاشل وحده.
يستطيع العامل فتح الاشتراكات بينما يرفض فحص الجاهزية لغياب الناشرين.
قد يُعيد تشغيل الناشر إرسال أحداث قديمة. راجع [ضوابط الإعادة](NATS_PUBLISHERS_STAGING_ENABLEMENT.md)
وتحقق في بيئة معزولة من المستهلكين وتراكم الرسائل قبل التفعيل، ثم
من وصول الحدث وإقراره وعدم تكرار أثره.

## ٢) المرحلة أ — نواة البنية التحتيّة + الهجرات

```bash
docker compose -f docker-compose.v9.yml up -d \
  sahool-postgres sahool-redis sahool-redis-state sahool-nats \
  sahool-minio sahool-minio-init
docker compose -f docker-compose.v9.yml up sahool-migrate   # يخرج 0 عند اكتمال الهجرات
```

تحقّق:

```bash
docker compose -f docker-compose.v9.yml ps --format 'table {{.Name}}\t{{.Status}}'
docker compose -f docker-compose.v9.yml exec sahool-postgres \
  psql -U sahool_user -d sahool -c 'SELECT postgis_version();'
```

## ٣) المرحلة ب — المنصّة والبوّابة

`sahool-platform` يعتمد على `sahool-field-segmentation` (بناء ثقيل أوّل مرّة —
انتظر اكتمال البناء قبل الحكم على الصحّة):

```bash
docker compose -f docker-compose.v9.yml up -d --build sahool-platform sahool-nginx
```

تحقّق (مسارات البنية القانونيّة عبر البوّابة):

```bash
curl -fsS http://localhost/healthz && echo OK-liveness
curl -fsS http://localhost/readyz  && echo OK-readiness
curl -fsS http://localhost/runtime-identity   # git_sha/build_id — طابق git rev-parse
```

## ٤) المرحلة ج — جناح RAG (دلالات S3: تكافؤ لا قطع)

الخدمتان `sahool-rag-retrieval` و`sahool-local-ai-rag` تعتمدان على
`sahool-qdrant` و`sahool-ollama`، وعقد التضمين الواحد
(`docs/architecture/rag_embedding_contract.json`) يفرض `nomic-embed-text`
عبر Ollama — **البُعد يُقرأ من الاستجابة الحيّة لا من ثابت**:

```bash
docker compose -f docker-compose.v9.yml up -d sahool-qdrant sahool-ollama
docker compose -f docker-compose.v9.yml exec sahool-ollama ollama pull nomic-embed-text
docker compose -f docker-compose.v9.yml up -d --build sahool-rag-retrieval sahool-local-ai-rag
```

تُحجر نقاط `sahool-qdrant-seed` افتراضياً. أبقِها محجورة، ولا تُعد
البذر لإصلاح خطأ غياب المعرفة المقروءة. استخدم `/v1/ingest` للمراجع
المعتمدة مع مصدرها وإصدارها. لا تبدأ الشهادة الحية قبل نجاح `/readyz`
لخدمة الاسترجاع برمز 200. راجع [دليل القبول](ADVISOR_REPAIR_ACCEPTANCE_20261208.md).

تحقّق من موقف السلطة الصادق (يطبع `stage=parity · NOT_YET_AUTHORITATIVE`):

```bash
python scripts/architecture/rag_authority_convergence_guard.py
```

## ٥) الأجنحة الاختياريّة (profiles)

لا تعمل إلّا عند طلبها صراحةً:

| profile | الخدمة | متى تحتاجه |
|---|---|---|
| `gpu` | `sahool-sam2-inference` | استدلال تجزئة الحقول على GPU (مع `docker-compose.v9.gpu.yml`) |
| `odoo` | `sahool-odoo` | تكامل ERP |
| `model-lifecycle` | `sahool-model-lifecycle-adapter` | دورة حياة النماذج |
| `irrigation-runtime` | عامل حجوزات الريّ | تشغيل الريّ الحيّ |
| `relay` | عامل ترحيل الحجوزات | نفسه |

```bash
docker compose -f docker-compose.v9.yml --profile odoo up -d sahool-odoo
# GPU (يتطلّب nvidia-container-toolkit):
docker compose -f docker-compose.v9.yml -f docker-compose.v9.gpu.yml --profile gpu up -d sahool-sam2-inference
```

والمراقبة عند الحاجة:

```bash
docker compose -f docker-compose.v9.yml up -d \
  sahool-prometheus sahool-grafana sahool-jaeger sahool-alertmanager
```

## ٦) الاختبارات محليّاً

Linux/macOS مع Python 3.12:

```bash
python3.12 -m venv .venv-py312
. .venv-py312/bin/activate
python -m pip install --upgrade pip setuptools wheel
python -m pip install --only-binary=:all: scipy==1.13.1
python -m pip install -r requirements-dev.txt -r tests_v9/requirements-test.txt
python -m pytest -m unit             # الافتراضيّ السريع — بلا خدمات
python -m pytest -m integration      # فقط بعد المرحلتين أ+ب (يتطلّب Postgres+PostGIS وRedis)
PATH="$PWD/.venv-py312/bin:$PATH" bash scripts/ci/preflight.sh --fast
```

Windows/PowerShell بعد كتلة 3.12 أعلاه:

```powershell
$VenvPython = Join-Path $PWD '.venv-py312\Scripts\python.exe'
& $VenvPython -m pytest -m unit
& $VenvPython -m pytest -m integration
# preflight.sh يحتاج Git Bash؛ مرّر venv في PATH ولا تدعه يعود إلى Python 3.13.
$env:PATH = "$(Join-Path $PWD '.venv-py312\Scripts');$env:PATH"
bash scripts/ci/preflight.sh --fast
```

## ٧) الإيقاف والتنظيف

```bash
docker compose -f docker-compose.v9.yml down            # يوقف ويبقي البيانات
docker compose -f docker-compose.v9.yml down --volumes  # ⚠ يمحو قواعد البيانات والمجموعات
```

## ٨) أعطال شائعة مقيسة

| العرض | السبب المقيس | العلاج |
|---|---|---|
| `readyz` أحمر بعد الإقلاع مباشرة | الاعتماديّات ما تزال تُبنى/تُهاجَر | انتظر `sahool-migrate` يخرج 0 ثمّ أعد الفحص |
| `local-ai-rag`/`rag-retrieval` لا تجهز | نموذج التضمين غير مسحوب في ollama | `ollama pull nomic-embed-text` (خطوة المرحلة ج) |
| رفض بُعد المتّجهات عند البذر/الاستعلام | مجموعة Qdrant قديمة ببُعد مختلف | العقد يقرأ البُعد حيّاً — أعد إنشاء المجموعة أو أعد البذر |
| منفذ 80/5432/8554 مشغول (`ports are not available`) | خدمة مضيف محليّة، أو نطاقٌ محجوز على Windows | `python scripts/check_compose_host_ports.py` يسمّي المنفذ ومتغيّر نقله؛ انقله في `.env` (القسم ٨أ) — لا تعدّل compose |
| تفعيل `RAG_RETRIEVAL_SHADOW=true` محليّاً ثمّ فشل بوّابة | مخالفة عقد مرحلة parity | أرجعه `false`؛ الظلّ يُقاس لا يُشغَّل افتراضيّاً |

### ٨أ) Windows: `ports are not available … Only one usage of each socket address`

العرض كما أبلغ عنه المالك (2026-11-03) عند `docker compose -f docker-compose.v9.yml up`:

```text
Error response from daemon: ports are not available: exposing port TCP 127.0.0.1:8554 -> 127.0.0.1:0:
listen tcp4 127.0.0.1:8554: bind: Only one usage of each socket address (protocol/network address/port) is normally permitted.
```

`8554` كان منفذ RTSP على المضيف لـ`sahool-zlmediakit` (خادم الوسائط، بلا profile ⇒ يُقلِع افتراضيّاً).
**الافتراضيّ صار `18554` منذ #1343** (يتصادم 8554 مع Android Emulator)؛ فإن ظهر هذا الخطأ اليوم فالأرجح
أنّ `.env` قديمٌ يثبّت `ZLM_RTSP_HOST_PORT=8554`، أو أنّ 18554 نفسه محجوز — والفحص أدناه يميّز الحالتين.
سببان شائعان: (١) عمليّةٌ أخرى تستمع عليه (خادم RTSP/كاميرا/VLC، أو حاوية SAHOOL قديمة ما زالت
تعمل)، (٢) المنفذ داخل **نطاقٍ يحجزه winnat** لـHyper-V/WSL2/Docker Desktop — فلا تجد له عمليّة.

**١. الفحص المسبق (بلا bash، يعمل في PowerShell/cmd):**

```powershell
py scripts\check_compose_host_ports.py            # أو: python scripts\check_compose_host_ports.py
py scripts\check_compose_host_ports.py -f docker-compose.v9.yml -f docker-compose.v9.gpu.yml
```

يقرأ كلّ `ports:` ويستوفي `${VAR:-default}` كما يفعل Compose (البيئة أوّلاً ثمّ `.env`)، ثمّ يجرّب
ربط كلّ منفذ ويطبع المشغول (`BUSY`) أو المرفوض (`DENIED`، نطاق winnat غالباً) أو المنشور مرّتين
(`CONFLICT`) مع الخدمة و`الملفّ:السطر` و**المتغيّر الذي ينقله** ومنفذاً حرّاً مقترحاً. يخرج بـ1 إن
وُجد ما سيُفشِل `up`. وحدوده مذكورة في رأسه (منفذٌ تحمله حاويات المكدّس نفسه وهي تعمل يُعَدّ مشغولاً).

**٢. من يحمل المنفذ:**

```powershell
netstat -ano | findstr :8554                       # آخر عمود = PID
tasklist /FI "PID eq <PID>"                        # اسم العمليّة
docker ps --filter publish=8554                    # حاوية (من هذا المكدّس أو غيره)؟
netsh interface ipv4 show excludedportrange protocol=tcp   # هل 8554 داخل نطاقٍ محجوز؟
```

**٣. العلاج — بالترتيب:**

- **انقل المنفذ (الأسلم، لا يمسّ النظام):** أضِف إلى `.env` ثمّ أعِد `up`:

  ```dotenv
  ZLM_RTSP_HOST_PORT=18554   # الافتراضيّ الآن؛ اختر منفذاً حرّاً آخر إن كان 18554 مشغولاً
  ```

  كلّ منفذ مضيف في `docker-compose*.yml` صار قابلاً للنقل بمتغيّر (الافتراضيّ = القيمة السابقة،
  والربط يبقى `127.0.0.1` عدا بوّابة nginx): `ZLM_HTTP_HOST_PORT` · `ZLM_RTSP_HOST_PORT` ·
  `ZLM_RTMP_HOST_PORT` · `ZLM_RTP_HOST_PORT` · `POSTGRES_HOST_PORT` · `MINIO_API_HOST_PORT` ·
  `MINIO_CONSOLE_HOST_PORT` · `NGINX_HTTP_HOST_PORT` · `NGINX_HTTPS_HOST_PORT` … والقائمة الكاملة
  بتعليقها في `.env.example` تحت «منافذ المضيف المنشورة». **تنبيه:** `ZLM_RTP_HOST_PORT` (WebRTC/UDP)
  يغيّر منفذ المضيف فقط ومرشّحو ICE يعلنون 10000 — نقلُه يكسر WebRTC ما لم يُضبط `rtc.port` معه.
- **أوقف الحائز** إن كان حاوية قديمة (`docker compose -f docker-compose.v9.yml down`) أو عمليّة لا تلزمك.
- **نطاق winnat المحجوز** (لا عمليّة في `netstat` والمنفذ داخل `excludedportrange`) — في PowerShell
  **كمسؤول**، وهو يقطع الشبكة لحظيّاً عن WSL/Hyper-V:

  ```powershell
  net stop winnat
  docker compose -f docker-compose.v9.yml up -d     # يحجز Docker منافذه قبل أن يعيد winnat حجز النطاقات
  net start winnat
  ```

  وإن تكرّر بعد كلّ إقلاع فنقلُ المنفذ بالمتغيّر أعلاه هو الحلّ الدائم (لا تعدّل نطاقات النظام لأجل منفذ واحد).

### ٨ب) حدّ المعدّل خلف البوّابة: كلّ العملاء في دلوٍ واحد (`429` مبكّر)

منذ DT-07 (#1764) لا تثق بوّابة v9 بأيّ نطاقٍ خاصّ: أُزيل `real_ip` (`nginx/nginx.v9.conf:20-26`)،
والإعفاء من الحدّ صار loopback الحاوية فقط (`nginx/nginx.v9.conf:54-58`)، ومفتاح `limit_req` هو
`$binary_remote_addr` أي **نظير اتّصال TCP** (`nginx/nginx.v9.conf:62-65`). هذا يفترض أنّ nginx يرى
عنوان كلّ عميلٍ الحقيقيّ على منفذَي 80/443 المنشورين (`docker-compose.v9.yml:79-80`).

**متى لا يصحّ الافتراض:** حين يمرّ الاتّصال عبر وكيل مستخدِم يُنهي TCP ويفتح اتّصالاً جديداً —
`docker-proxy` لمنفذٍ منشور على IPv6، وDocker بلا root (rootless/slirp4netns)، وDocker Desktop
(Windows/macOS) — يرى nginx عنوان ذلك الوكيل لكلّ العملاء، فيتشاركون دلو `api_limit` (60/د) و
`auth_limit` (5/د) نفسه (`nginx/nginx.v9.conf:69-70`). التشخيص: `docker compose -f docker-compose.v9.yml logs sahool-nginx` — إن كان
العنوان الأوّل في سطر الوصول واحداً (بوّابة شبكة Docker مثل `172.x.0.1`) لعملاءَ مختلفين، فهذه الحالة.
العلاج على المضيف لا في الإعداد: انشر على IPv4 بلا `userland-proxy`، أو ضع أمام nginx وكيلاً يُسمّى
عنوانُه صراحةً في `set_real_ip_from` (عنوانه الدقيق لا نطاقاً — التعليق في `nginx/nginx.v9.conf:25-26`).
لا تُعِد نطاقاً خاصّاً كاملاً: ذاك ما سمح لعميلٍ خاصّ بتزوير مفتاحه.

**عدم تطابق `PLATFORM_EDGE_TOKEN`:** المنصّة تقرأ `X-Forwarded-For` فقط حين يحمل الطلب رمز الحافّة
المطابق (`shared/security/forwarded_client.py:264-275`). إن اختلفت القيمة بين `sahool-nginx` و
`sahool-platform` (ملفّ `.env` تغيّر وأُعيد تشغيل واحدةٍ فقط) يسقط المفتاح إلى عنوان حاوية nginx،
فيصير كلّ العملاء خلفها دلواً واحداً بحدّ المنصّة `SAHOOL_RATE_LIMIT_PER_MIN` (120/د افتراضيّاً،
`services/sahool-platform/api/main.py:635`). تُسجِّل المنصّة تحذيراً **واحداً** لكلّ عمليّة
(`DT-07: trusted peer … X-Sahool-Edge-Token header is …`، `shared/security/forwarded_client.py:233-261`)
بلا قيمة الرمز. العلاج: قيمة واحدة في `.env` (٣٢ محرفاً فأكثر من `[A-Za-z0-9_-]` فقط —
`.env.example:420-424`؛ غيرها يرفضه الإقلاع، `shared/security/forwarded_client.py:122-138`) ثمّ
`docker compose -f docker-compose.v9.yml up -d sahool-nginx sahool-platform` معاً.

---

**حدود هذا الدليل**: تشغيل محليّ للتطوير والقياس فقط — لا يمنح أيّ ادّعاء
production (ذاك مساره `docs/runbooks/PRODUCTION_CERTIFICATION_CHECKLIST.md`
وسلسلة التصديق L5). وقبل أيّ دفع: بروتوكول
[`CI_GATES_AND_PRE_PUSH_PROTOCOL.md`](CI_GATES_AND_PRE_PUSH_PROTOCOL.md).
