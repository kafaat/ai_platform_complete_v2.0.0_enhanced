# Knowledge Graph — خلفيّة PostgreSQL الاختياريّة (opt-in)

SQLite هو الافتراضيّ ولا يتغيّر. PostgreSQL **اختيار صريح** لقاعدة بيانات **مخصّصة وخاصّة**
للـKG — لا قاعدة الأعمال أبداً. لا ترحيل من SQLite ولا نسخ بيانات: أوّل إقلاع يُنشئ جداول فارغة
ويُدرج بذور المراجع إن غابت. لا يمسّ هذا التغيير المصادقة ولا المسارات العامّة ولا الارتباطات.

## الضبط (يُقرأ من البيئة ولا يُكتب إليها)

| المتغيّر | الأثر |
|---|---|
| `KG_STORE_BACKEND` غير مضبوط (أو `sqlite`) و`KG_DATABASE_URL` فارغ | SQLite عبر `KG_SQLITE_PATH` (الافتراضيّ) |
| `KG_STORE_BACKEND=postgres` **و**`KG_DATABASE_URL=postgresql://…` | خلفيّة PostgreSQL (مفعّلة صراحةً بالمفتاحين) |
| `KG_DATABASE_URL` وحده بلا `KG_STORE_BACKEND` | **فشل إقلاع**: الـURL وحده ليس اختياراً، ولا يُتجاهَل صامتاً |
| `KG_STORE_BACKEND=postgres` بلا URL | **فشل إقلاع** (`KGStoreConfigError`) |
| `KG_STORE_BACKEND=sqlite` مع URL | **فشل إقلاع** (تعارض) |
| `KG_DATABASE_URL` يطابق `DATABASE_URL` (مضيف+منفذ+اسم قاعدة بعد تحليل libpq: `%73ahool` و`?dbname=` و`localhost`/`127.0.0.1`/`::1` تُطبَّع) | **فشل إقلاع**: قاعدة الأعمال مرفوضة |
| القاعدة تحوي أيّ جدول مستخدم غير `kg_nodes`/`kg_edges` (عدا جداول الإضافات) | **فشل إقلاع**: فحص من جهة الخادم لا يخدعه اسم مضيف بديل أو DNS |

- مُعلَن مسبقاً: عند ضبط `KG_DATABASE_URL` وتعذّر استخدامه **لا رجوع إلى SQLite** — تنهار العمليّة
  عند الإقلاع برسالة ثابتة (`knowledge graph PostgreSQL store unavailable`) بلا DSN ولا مضيف ولا نصّ
  السائق ولا SQL (والاستثناء الأصليّ لا يبقى حتّى كـ`__context__`). وفي التشغيل: `503
  knowledge_graph_store_unavailable`؛ و`/readyz` يعيد `503 knowledge graph store not ready` لكلّ
  الخلفيّات (كان يُدرج نصّ الاستثناء).
- **`DATABASE_URL` بصيغة لا يفهمها libpq** (مثل `postgresql+asyncpg://` أو `sqlite:///`) يوقف إقلاع الـKG برسالة
  «could not be parsed» حين `KG_STORE_BACKEND=postgres`: لا يمكن مقارنة الوجهتين فيُفشَل مغلقاً. هذه الصيغ لا تظهر إلا في
  ملفّات compose تاريخيّة؛ اضبط `DATABASE_URL` بصيغة `postgresql://` على الخدمة إن ظهر ذلك.
- **حدود مقارنة العنوان (بقايا معروفة):** `hostaddr=` و`service=` واسم مضيف بنقطة ختاميّة و`127.0.0.2` و`0.0.0.0` و`::ffff:127.0.0.1`
  قد تفلت من المقارنة النصّيّة بعد التحليل. الحماية الفعليّة لها **فحص الخادم** (قاعدة فيها جدول غير `kg_*` تُرفض؛ أوقف
  `hostaddr=` على PostgreSQL حيّ في مراجعة المستشفى) **والدور المخصّص** أدناه. مقارنة العنوان دفاع في العمق لا الحدّ الوحيد.
- **دور مخصّص (حماية مستقلّة عن الشيفرة):** اتّصل بدور يملك قاعدة الـKG وحدها ولا يملك `CONNECT` ولا أيّ صلاحية كتابة
  على قاعدة الأعمال، فلو أخطأ الضبط وأفلت من فحصَي الوجهة (تحليل libpq ورفض قاعدة فيها جداول غير `kg_*`)، لرفض
  الخادم إنشاء الجداول والبذر. مثال: `CREATE ROLE kg_app LOGIN; CREATE DATABASE kg OWNER kg_app; REVOKE CONNECT ON DATABASE <business> FROM PUBLIC, kg_app;`
- TLS: ضمّن `?sslmode=require` (أو أقوى) في الـDSN حين لا تكون الشبكة خاصّة. الشيفرة لا تُضعف شيئاً.
- على Railway: عند وجود قاعدة مخصّصة، اضبط `KG_STORE_BACKEND=postgres` و`KG_DATABASE_URL` على الخدمة
  (الثاني بمتغيّر مرجعيّ `${{<KG-Postgres>.DATABASE_URL}}` عبر الشبكة الخاصّة)، **بعد دمج هذا التغيير
  وبإذن المالك فقط**. ملاحظة نَسَب: الالتزام الأصليّ `5095e1f8` نُشر على `sahool-integration` (نشر
  `2ccbb51a`) قبل أيّ PR أو مراجعة؛ قرّر المالك إيقاف ذلك النشر مع إبقاء قاعدة `kg-postgres` ووحدة SQLite.

## ما يُحفَظ (تكافؤ مع SQLite، مُثبَت باختبارات خادم حقيقيّ)

حارس «مرجع عامّ فقط» نفسه (دالّة واحدة لا نسخة) · صفحات محدودة ومرتّبة حتميّاً (`COLLATE "C"` ليطابق
BINARY في SQLite) · هويّة `edge_id` ذرّيّة (`INSERT … ON CONFLICT … WHERE`، 409) · مفاتيح أجنبيّة
وCHECK (`confidence='reference'`, `prescriptive=0`) تفرضها القاعدة · `properties_json` نصّ فتتطابق أشكال REST/GraphQL.

التهيئة والبذر في معاملة واحدة خلف `pg_advisory_xact_lock` فتتقارب إعادات التشغيل المتزامنة. البذر
**insert-if-absent** (`ON CONFLICT DO NOTHING`) فتعديلات المستخدم على صفوف قائمة تبقى بعد كلّ إعادة تشغيل.
جداول `kg_*` موجودة بشكل مخالف ← فشل إقلاع مغلق: يُشترط مفتاحان أجنبيّان مُتحقَّقان على `subject_id` و`object_id`
بالضبط نحو `kg_nodes(node_id)` بسلوك حذف/تحديث NO ACTION أو RESTRICT (لا CASCADE ولا SET NULL)، وCHECK مُتحقَّق مستقلّ يطابق
تعريفه حرفيّاً لكلّ من `confidence='reference'` و`prescriptive=0` (لا قيد مدمج بـOR)، وكلّ الأعمدة NOT NULL.

المدخلات: حرف NUL في أيّ معرّف أو قيمة ← `422` على الخلفيّتين، وفي فلاتر القراءة: `GET /v1/edges` ← `422`، و`/graphql` ← `400` (كلاهما متطابق على الخلفيّتين) (كان 503 على PostgreSQL)؛ وكلّ `DataError` من السائق
← `ValueError` ثابت النصّ لا انقطاع. المسارات التي تنادي المخزن `def` لا `async def` فيُنفّذها threadpool ولا يحجب
استدعاءٌ بطيء حلقةَ الأحداث. ومُصدِّر OpenAPI يفرض `KG_STORE_BACKEND=sqlite` ويحذف `KG_DATABASE_URL` فلا يفتح التصديرُ قاعدةً حيّة.

## قبول هويّة المصدر (Source identity)

`GET /readyz` يعيد `source_identity` بأربع بصمات sha256: `main_sha256` · `kg_store_sha256` ·
**`kg_pg_store_sha256`** (جديد) · `gateway_deps_sha256`. تُحسَب من بايتات الملفّات المشحونة في الصورة.

1. على المستودع عند الـSHA المُراجَع: `sha256sum services/knowledge-graph/{main.py,kg_store.py,kg_pg_store.py} shared/security/gateway_deps.py`
2. على الخدمة الحيّة: `curl -fsS $KG_URL/readyz | jq .source_identity` — يجب أن تتطابق الأربع حرفيّاً.
3. أو آليّاً: `scripts/staging/kg_runtime_parity_collector.py` ثمّ `scripts/architecture/s4_kg_runtime_parity_receipt_guard.py`
   (كلاهما يتوقّع الآن المفاتيح الأربعة؛ **إيصالات قديمة بثلاثة مفاتيح تُرفَض عمداً** وتُعاد توليدها).
4. أنّ الخلفيّة PostgreSQL فعلاً: لا يكشفها `/readyz` عمداً (لا معلومة بنية داخليّة)؛ اثبتها من سجلّ
   النشر (إقلاع ناجح مع `KG_DATABASE_URL` مضبوط، وإلّا لانهارت العمليّة) أو من القاعدة نفسها (`SELECT count(*) FROM kg_edges` = 4 على الأقلّ).

## الاختبارات

```bash
# بلا خادم (تعمل في CI العاديّة):
pytest tests_v9/test_kg_postgres_backend_unit.py -m unit
# تكافؤ على PostgreSQL حقيقيّ (قاعدة رخيصة مخصّصة؛ تُسقَط جداول kg_* قبل كلّ اختبار):
docker run -d --name kgpg -e POSTGRES_PASSWORD=pw -e POSTGRES_DB=kgtest -p 127.0.0.1:55432:5432 postgres:16-alpine
pip install 'psycopg[binary]==3.3.6'
KG_TEST_POSTGRES_URL=postgresql://postgres:pw@127.0.0.1:55432/kgtest pytest tests_v9/test_kg_postgres_parity.py -m integration
# انحدار SQLite:
pytest tests_v9/test_kg_*.py -m unit
```

بلا `KG_TEST_POSTGRES_URL` يُتخطّى ملفّ التكافؤ محلّيّاً. في CI يشغّله وظيفة **Live PG Proofs**
على قاعدة مخصّصة `kg_parity` في خادم PostgreSQL 16 نفسه، مع `KG_POSTGRES_CERTIFICATION_REQUIRED=1` فيصير غياب الـURL
فشلاً لا تخطّياً، ويُرفض تقرير junit فيه صفر مُنفَّذ أو أيّ مُتخطّى.

## قيود معروفة

- إدراج حافة يتيمة: الخلفيّتان ترفضانها بـ`OrphanEdgeError` نفسه، و`POST /v1/edges` يعيد `422
  edge_references_missing_node` ولا يُخزَّن شيء (كانت 500 على الخلفيّتين قبل هذا التغيير).
- اتّصال لكلّ عمليّة (بلا pool)؛ كافٍ لحجم المرجع العامّ، وقابل للتحسين لاحقاً.
