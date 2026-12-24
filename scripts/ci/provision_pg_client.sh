#!/usr/bin/env bash
# عميل PostgreSQL **من الصورة المسحوبة أصلاً**، لا من مرآة Ubuntu وقت التشغيل.
#
# CI-PG-CLIENT-VIA-HOST-APT-IS-A-NETWORK-BET-01
# ─────────────────────────────────────────────
# كان `resilient_apt_install.sh postgresql-client` هو الطريق، وسقط مقيساً: ثلاث
# مرّات في ٢٠٢٦-٠٨-١٧ (موثَّقة داخل ذلك السكربت)، ومرّتين في تشغيلٍ واحد
# ٢٠٢٦-٠٨-١٩. والسكربت نفسه يقول إنّ المهلة «تحوّل الحرق إلى فشل، ولا تُنجح
# التثبيت» — احتواءُ عَرَضٍ لا علاج.
#
# ولم يقف الأثر عند وظيفةٍ حمراء: خطوة إنشاء الدور تحتاج `psql`، فغيابه جعل
# `sahool_app` غير موجود، فطبع حارس الإغلاق `RESTRICTED_ROLE_NOT_FOUND` — رسالةً
# **عن schema** عن قاعدةٍ لم تبلغ حالةً تُقاس. فتنكّر عطلٌ بنيويّ عطلاً في المجال.
#
# ── ثلاثة عيوبٍ في هذا الغلاف نفسه، كلٌّ مقيسٌ بتشغيل ────────────────────────
# ① `docker exec` داخل حاوية الخادم ⇒ `psql: error: migrations/init_v8.sql: No
#    such file or directory` (32280469751). الرايةُ `-f` يحلّها **العميل** من
#    نظام ملفّاته، وشجرةُ المستودع لا وجود لها داخل الحاوية. فصار حاويةً عابرة من
#    **الصورة نفسها** بـ`--network host` وتركيبِ شجرة العمل — فلا سحبَ إضافيّ، ولا
#    حاجة إلى إعادة كتابة `-h/-p` إطلاقاً.
# ② `export PATH` هنا يموت مع عمليّة هذا السكربت، و`GITHUB_PATH` يخدم الخطوات
#    **التالية** وحدها. فبقيت الأداة مفقودة وسقطت `Integration Tests`. فالتصدير
#    لازمٌ في الخطوة نفسها، ويحرسه `test_provision_pg_client.py`.
# ③ `docker run -i` **يستنزف stdin** (32285597465): خطوة الهجرات كانت تُعدّد
#    بيانها من مجرى حيّ، فالتهم أوّلُ استدعاءٍ الـ225 الباقية وتوقّفت عند 1/226.
#    وأوّلُ إصلاحٍ جرّبتُه كان نزعَ `-i` عند وجود `-f` — ورفضه المالك بحقّ: الغلاف
#    عميلٌ عامّ، وشرطُه يكسر `psql -f -` ويُقيّد استعمالاتٍ مشروعة. فبقي `-i` كما
#    هو، وانتقل العلاج إلى مالك التعداد: `scripts/ci/apply_migration_manifest.sh`
#    يأخذ لقطةً بـ`mapfile` ويُعطي كلّ استدعاءٍ `</dev/null`. فصل سلطاتٍ لا ترقيع.
#
# ── ④ حاويةٌ لكلّ استدعاء كانت أغلى من SQL نفسه ──────────────────────────────
# مقيسٌ في المهمّة 159221010801 (42د من 45): وسيطُ الهجرة الواحدة 0.20ث، منها
# ≈0.15ث إقلاعُ حاوية؛ والبيانُ (307 ملفّات) يُطبَّق في المهمّة ثماني مرّات فأكثر. فيُنسَخ العميلُ
# ومكتباتُه ومُحمِّلُه **من الصورة نفسها** مرّةً واحدة ويُشغَّل مباشرةً، ببيئة الحاوية ذاتها: متغيّراتُ PG
# الخمسةُ وحدها (فلا يعبر PGOPTIONS) والمستخدمُ الافتراضيّ `postgres`. ولا يُعتمَد إلّا إن طابق
# إصدارُه إصدارَ عميل الصورة؛ وإلّا بقي غلافُ الحاوية كما كان، مع تحذيرٍ يُسمّي ذلك.
#
#   الاستعمال (والتصدير **لازم** في الخطوة نفسها):
#     bash scripts/ci/provision_pg_client.sh <container>
#     export PATH="${RUNNER_TEMP:-/tmp}/pg-client-shims:$PATH"
set -euo pipefail

container="${1:?container name required}"
bin_dir="${RUNNER_TEMP:-/tmp}/pg-client-shims"

image="$(docker inspect --format '{{.Config.Image}}' "$container" 2>/dev/null || true)"
if [ -z "$image" ]; then
  echo "::error::الحاوية '$container' غير قائمة — لا صورة تُشتقّ منها أدوات العميل"
  exit 1
fi

mkdir -p "$bin_dir"

client="$bin_dir/client"
rm -rf "$client"
mkdir -p "$client"

# الثنائيّ الحقيقيّ لا `/usr/bin/psql` (غلافُ Perl في صور Debian). والأسماءُ تُسطَّح عند الفكّ.
# shellcheck disable=SC2016 # يُوسَّع داخل الصورة
extract='set -e
for tool in psql pg_isready; do
  bin="/usr/lib/postgresql/${PG_MAJOR:-none}/bin/$tool"
  [ -x "$bin" ] || bin="$(command -v "$tool")"
  echo "$bin"
  ldd "$bin" | tr " \t" "\n\n" | grep "^/"
done | sort -u | tar --hard-dereference -chPf - -T -'

native_client() {
  local tool loader
  docker run --rm "$image" sh -c "$extract" 2>/dev/null |
    tar -xf - -C "$client" --transform='s,.*/,,' 2>/dev/null || return 1
  loader="$(find "$client" -name 'ld-*' | head -n 1)"
  [ -n "$loader" ] || return 1
  for tool in psql pg_isready; do
    local expected actual
    expected="$(docker run --rm "$image" "$tool" --version 2>/dev/null)" || return 1
    actual="$("$loader" --library-path "$client" "$client/$tool" --version 2>/dev/null)" || return 1
    [ -n "$expected" ] && [ "$actual" = "$expected" ] || return 1
  done
  printf '%s\n' "$loader"
}

if loader="$(native_client)"; then
  for tool in psql pg_isready; do
    cat >"$bin_dir/$tool" <<'SHIM'
#!/usr/bin/env bash
# غلافٌ مولَّد — @@TOOL@@ منسوخٌ من '@@IMAGE@@' ويعمل بلا حاوية، بمتغيّرات PG الخمسة وحدها.
set -euo pipefail
pg=("PGPASSWORD=${PGPASSWORD:-}" "PGUSER=${PGUSER:-postgres}")
for name in PGHOST PGPORT PGDATABASE; do
  if [ -n "${!name+set}" ]; then pg+=("$name=${!name}"); fi
done
exec env -i PATH="$PATH" LANG=C.UTF-8 "${pg[@]}" \
  '@@LOADER@@' --library-path '@@CLIENT@@' '@@CLIENT@@/@@TOOL@@' "$@"
SHIM
    sed -i "s|@@IMAGE@@|${image}|g; s|@@TOOL@@|${tool}|g; s|@@LOADER@@|${loader}|g; s|@@CLIENT@@|${client}|g" \
      "$bin_dir/$tool"
    chmod +x "$bin_dir/$tool"
  done
  if [ -n "${GITHUB_PATH:-}" ]; then echo "$bin_dir" >>"$GITHUB_PATH"; fi
  echo "عميل PostgreSQL منسوخٌ من صورة '$image' في $bin_dir ويعمل بلا حاوية (صدِّر PATH في هذه الخطوة)"
  exit 0
fi
echo "::warning::تعذّر نسخُ عميل PostgreSQL من '$image' — غلافُ الحاوية (≈0.15ث لكلّ استدعاء)"

# المستند **مقتبس** فلا يُوسَّع شيءٌ وقت التوليد — وهو العيب الذي جعل جسد الغلاف
# يُنفَّذ في المُولِّد بدل أن يُكتَب. والنائبان يُستبدلان بعده بـ`sed`.
for tool in psql pg_isready; do
  cat >"$bin_dir/$tool" <<'SHIM'
#!/usr/bin/env bash
# غلافٌ مولَّد — @@TOOL@@ من '@@IMAGE@@' بشبكة المضيف وشجرة العمل مركَّبة كما هي.
set -euo pipefail
exec docker run --rm -i --network host \
  -v "$PWD:$PWD" -w "$PWD" \
  -e PGPASSWORD="${PGPASSWORD:-}" \
  -e PGHOST -e PGPORT -e PGUSER -e PGDATABASE \
  '@@IMAGE@@' @@TOOL@@ "$@"
SHIM
  sed -i "s|@@IMAGE@@|${image}|g; s|@@TOOL@@|${tool}|g" "$bin_dir/$tool"
  chmod +x "$bin_dir/$tool"
done

if [ -n "${GITHUB_PATH:-}" ]; then echo "$bin_dir" >>"$GITHUB_PATH"; fi

echo "عميل PostgreSQL من صورة '$image' في $bin_dir (صدِّر PATH في هذه الخطوة)"
