"""SAHOOL agriai-engine — replay.py (وحدة صرفة، بلا FastAPI).

حتميّة إعادة التشغيل: من (طلب توصية + حزمة أدلّة) نُنتج مظروف نتيجة حتميّاً، مع
``replay_hash`` = hash(canonical(inputs) + engine_version). لا ساعة جدار ولا عشوائيّة
في المحتوى المُبصَم — أيّ طوابع زمنيّة تُحقن من المُستدعي.

verify_replay(inputs, prior_hash) ⇒ True فقط إذا طابقت إعادة الحساب البصمة السابقة.

حدود ما تُثبته (AGR-05، ADR-0056): ``verify_replay`` **إعادةُ حسابٍ لبصمة مدخلات** يقدّمها المُنادي،
لا برهانٌ على أنّ المحرّك أنتج مخرَجاً سابقاً بعينه — فالمحرّك لا يحفظ مخرجاته ولا يوقّعها.
المقارنة الممكنة: المُنادي الذي احتفظ بالردّ السابق يُعيد حساب ``compute_output_hash`` عليه
ويقارنه بـ``output_hash`` الذي أعاده المحرّك حينها، مع ``engine_version`` نفسها.
"""

from __future__ import annotations

import hashlib
import os
import sys
from typing import Any

# مجلّد الخدمة في مسار الاستيراد كي تعمل الوحدة قائمةً بذاتها (تحميل عبر spec في الاختبارات).
_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from evidence_bundle import canonical_bytes, canonical_json, content_hash  # noqa: E402

# مصدر النسخة الوحيد (AGR-04): ``main.VERSION`` يُشتقّ من هنا، و``ENGINE_VERSION`` كذلك. كانتا
# "10.0.0" في main و"agriai-engine/9.1.0" هنا، فتُعلن ``/healthz`` نسخةً وتُبصِم الردودُ بأخرى.
SERVICE_VERSION = "10.0.0"
# نسخة المحرّك تدخل في المحتوى المُبصَم: ترقية المنطق ⇒ بصمات مختلفة عمداً.
ENGINE_VERSION = f"agriai-engine/{SERVICE_VERSION}"


def compute_replay_hash(inputs: Any, *, engine_version: str = ENGINE_VERSION) -> str:
    """sha256 (hex) لـ canonical(inputs) مُلحَقاً بنسخة المحرّك.

    حتميّ ومستقلّ عن ترتيب المفاتيح (canonical يُرتّبها). خالٍ من الطوابع الحيّة.
    """
    hasher = hashlib.sha256()
    hasher.update(canonical_bytes(inputs))
    hasher.update(b"\x00")  # فاصل لا يظهر في JSON canonical
    hasher.update(str(engine_version).encode("utf-8"))
    return hasher.hexdigest()


def build_envelope(
    inputs: dict[str, Any],
    result: dict[str, Any],
    *,
    engine_version: str = ENGINE_VERSION,
    evidence_hash: str | None = None,
) -> dict[str, Any]:
    """يبني مظروف نتيجة حتميّاً حول (inputs, result).

    ``replay_hash`` يُشتقّ من inputs فقط + نسخة المحرّك — لا من result — كي تتمكّن
    ``verify_replay`` من التحقّق بإعادة الحساب من المدخلات وحدها.
    """
    envelope = {
        "engine_version": str(engine_version),
        "inputs": inputs,
        "result": result,
        "replay_hash": compute_replay_hash(inputs, engine_version=engine_version),
    }
    if evidence_hash is not None:
        envelope["evidence_hash"] = str(evidence_hash)
    return envelope


def verify_replay(inputs: Any, prior_hash: str, *, engine_version: str = ENGINE_VERSION) -> bool:
    """True فقط إذا طابقت إعادة حساب البصمة من ``inputs`` البصمةَ السابقة."""
    if not prior_hash:
        return False
    return compute_replay_hash(inputs, engine_version=engine_version) == str(prior_hash)


def compute_output_hash(result: dict[str, Any]) -> str:
    """sha256 قانونيّ لجسم ردٍّ بلا حقل ``output_hash`` نفسه (AGR-05).

    يُعيده المحرّك مع كلّ ردّ محاكاة/خطّة/توصية؛ لا يحفظه. فائدته للمُنادي الذي يحتفظ بالردّ:
    إعادة حسابه لاحقاً تكشف أيّ تعديلٍ في الردّ المحفوظ. ``ValueError`` على قيمٍ غير منتهية.
    """
    return content_hash({k: v for k, v in result.items() if k != "output_hash"})


def canonicalize(inputs: Any) -> str:
    """كشف مساعد: التمثيل القانونيّ للمدخلات (للتدقيق/التصحيح)."""
    return canonical_json(inputs)
