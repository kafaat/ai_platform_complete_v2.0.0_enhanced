"""core/engines/candidate_generator.py — توليد بدائل زراعيّة موزونة حسب الهدف.

الفكرة (الاستخلاص الصادق الوحيد من مقترح v9→v19): المنصّة توصي **بخيار مفرد**؛
هذا المكوّن يولّد **٢–٣ بدائل مُقيَّمة حسب هدف المزارع** (ربح/أمن غذائي/ترشيد ماء/
صمود جفاف) ثمّ يرتّبها — مع إبقاء **كلّ الخيارات مرئيّة** (استقلاليّة المزارع).

⚠ المبدأ (اتّساقاً مع economic_adaptation + farmer_agency + صدق المصدر):
  • حتميّ بالكامل: أوزان صريحة موثّقة على صفات مُعطاة — لا نموذج، لا تعلّم
  • **لا فبركة**: يأخذ صفات موثّقة كمُدخلات (ملاءمة/تحمّل جفاف/حاجة ماء/كلفة)؛
    الصفة المجهولة تُسهم محايدةً وتُعلَن — لا اختراع رقم
  • **لا حذف**: الخيار غير المناسب يُرتَّب أدنى لكن **يبقى معروضاً** (الوكالة)
  • شفّاف: يُظهر تفكيك الدرجة (كلّ مكوّن + وزنه + إسهامه) ومصدر كلّ صفة
  • **اقتراح لا فرض**: الترتيب توجيه؛ القرار للمزارع

⚠ ليس Candidate Generator بـML من المقترح — مُرتّب حتميّ شفّاف يركّب محرّكات
سهول القائمة (الملاءمة الإقليميّة + تحمّل الجفاف + حسّاسيّة الماء + تكييف القدرة).
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class FarmerGoal(str, Enum):
    """هدف المزارع — يحوكم أوزان التقييم (لا يحذف خياراً)."""

    MAX_PROFIT = "max_profit"  # تعظيم الربح
    FOOD_SECURITY = "food_security"  # الأمن الغذائي (محاصيل أساسيّة موثوقة)
    MIN_WATER = "min_water"  # ترشيد الماء
    DROUGHT_RESILIENCE = "drought_resilience"  # الصمود للجفاف

    @property
    def label_ar(self) -> str:
        return {
            "max_profit": "تعظيم الربح",
            "food_security": "الأمن الغذائي",
            "min_water": "ترشيد الماء",
            "drought_resilience": "الصمود للجفاف",
        }[self.value]


_LEVEL = {"low": 0.0, "mid": 0.5, "high": 1.0}


@dataclass
class CropCandidate:
    """خيار محصول بصفاته الموثّقة (تُملأ من محرّكات سهول القائمة)."""

    crop_id: str
    name_ar: str
    is_suited: bool | None = None  # None means no regional assessment
    water_need_level: str = "unknown"  # low/mid/high (crop_water_sensitivity)
    upfront_cost_level: str = "unknown"  # low/mid/high (economic_adaptation)
    profit_potential_level: str = "unknown"  # low/mid/high/unknown
    is_staple: bool | None = None  # محصول أساسي (للأمن الغذائي)
    drought_score: float | None = None  # من drought_resilience [0,1] أو None


# أوزان كلّ هدف (شفّافة، تُجمَع إلى 1.0). الملاءمة حاضرة في كلّ هدف كي يبقى
# غير المناسب أدنى دون حذف.
_GOAL_WEIGHTS: dict[FarmerGoal, dict[str, float]] = {
    FarmerGoal.MAX_PROFIT: {
        "profit": 0.55,  # الربح يقود الهدف؛ التكلفة تُسهم باعتدال (لا تطغى)
        "suitability": 0.20,
        "affordability": 0.15,
        "drought": 0.10,
    },
    FarmerGoal.FOOD_SECURITY: {"staple": 0.35, "suitability": 0.30, "drought": 0.25, "water": 0.10},
    FarmerGoal.MIN_WATER: {
        "water": 0.50,
        "suitability": 0.25,
        "drought": 0.15,
        "affordability": 0.10,
    },
    FarmerGoal.DROUGHT_RESILIENCE: {
        "drought": 0.45,
        "water": 0.25,
        "suitability": 0.20,
        "affordability": 0.10,
    },
}


# تسمية المكوّنات (لإعلان المجهول في flags_ar بوضوح)
_COMP_LABEL_AR = {
    "suitability": "تقييم الملاءمة الإقليميّة",
    "staple": "تصنيف المحصول الأساسي",
    "drought": "تحمّل الجفاف",
    "water": "حاجة الماء",
    "affordability": "التكلفة المسبقة",
    "profit": "إمكان الربح",
}


def _components(c: CropCandidate) -> dict[str, tuple[float, str, bool]]:
    """قيم المكوّنات [0,1] + مصدر + هل القيمة معروفة (للشفافيّة والإعلان).

    الثالث (known=False) ⇒ قيمة مجهولة عُومِلت محايدةً (0.5) وتُعلَن صراحةً —
    يشمل أيّ مستوى خارج {low,mid,high} (وprofit خارجها أو 'unknown').
    """
    water_known = c.water_need_level in _LEVEL
    cost_known = c.upfront_cost_level in _LEVEL
    profit_known = c.profit_potential_level in _LEVEL  # 'unknown'/قيمة غريبة → مجهول
    drought_known = c.drought_score is not None

    def _ann(base: str, known: bool) -> str:
        return base if known else base + " — مجهول، محايد"

    return {
        "suitability": (
            0.5 if c.is_suited is None else 1.0 if c.is_suited else 0.2,
            _ann("ملاءمة إقليميّة", c.is_suited is not None),
            c.is_suited is not None,
        ),
        "drought": (
            c.drought_score if drought_known else 0.5,
            _ann("تحمّل الجفاف (drought_resilience)", drought_known),
            drought_known,
        ),
        "water": (
            1.0 - _LEVEL.get(c.water_need_level, 0.5),  # حاجة أقلّ = أكفأ
            _ann("كفاءة الماء (حاجة أقلّ أفضل)", water_known),
            water_known,
        ),
        "affordability": (
            1.0 - _LEVEL.get(c.upfront_cost_level, 0.5),
            _ann("يُسر التكلفة المسبقة", cost_known),
            cost_known,
        ),
        "profit": (
            _LEVEL.get(c.profit_potential_level, 0.5),
            _ann("إمكان الربح", profit_known),
            profit_known,
        ),
        "staple": (
            0.5 if c.is_staple is None else 1.0 if c.is_staple else 0.4,
            _ann("محصول أساسي (أمن غذائي)", c.is_staple is not None),
            c.is_staple is not None,
        ),
    }


def _request_bool(c: dict, key: str) -> bool | None:
    # JSON يجب أن يكون true/false صريحاً (لا "false" نصّاً تصبح True بصمت)
    v = c.get(key)
    if v is not None and not isinstance(v, bool):
        raise ValueError(f"{key} يجب أن يكون true/false")
    return v


def _request_score(c: dict) -> float | None:
    v = c.get("drought_score")
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ValueError("drought_score يجب أن يكون رقماً [0,1]")
    if not 0.0 <= v <= 1.0:
        raise ValueError("drought_score خارج المدى [0,1]")
    return v


def candidates_from_request(raw: list[dict]) -> list[CropCandidate]:
    """خيارات المستخدم كما أرسلها؛ `ValueError` برسالة عربيّة عند مدخل غير صالح."""
    objs: list[CropCandidate] = []
    for c in raw:
        if (
            not isinstance(c, dict)
            or not isinstance(c.get("crop_id"), str)
            or not c["crop_id"].strip()
        ):
            raise ValueError("كلّ خيار يجب أن يكون كائناً فيه crop_id")
        objs.append(
            CropCandidate(
                crop_id=c["crop_id"].strip(),
                name_ar=str(c.get("name_ar", c["crop_id"])),
                is_suited=_request_bool(c, "is_suited"),
                water_need_level=str(c.get("water_need_level", "unknown")),
                upfront_cost_level=str(c.get("upfront_cost_level", "unknown")),
                profit_potential_level=str(c.get("profit_potential_level", "unknown")),
                is_staple=_request_bool(c, "is_staple"),
                drought_score=_request_score(c),
            )
        )
    return objs


def score_candidate(c: CropCandidate, goal: FarmerGoal, *, client_supplied: bool = False) -> dict:
    """يقيّم خياراً حسب الهدف (حتميّ، شفّاف) — يُظهر تفكيك الدرجة ومصادرها."""
    comps = _components(c)
    weights = _GOAL_WEIGHTS[goal]
    breakdown = {}
    total = 0.0
    flags = []
    if c.is_suited is False:
        flags.append("غير مناسب إقليميّاً (معروض للوكالة، مُرتَّب أدنى)")
    for key, w in weights.items():
        val, src, known = comps[key]
        contribution = round(val * w, 4)
        total += contribution
        breakdown[key] = {
            "value": round(val, 3),
            "weight": w,
            "contribution": contribution,
            "source": "client_unverified" if client_supplied else "internal",
            "source_ar": ("إدخال المستخدم غير المتحقّق منه" if known else "مجهول، محايد")
            if client_supplied
            else src,
            "known": known,
        }
        if not known:  # أعلِن كلّ صفة مجهولة مؤثّرة في هذا الهدف (محايدة)
            flags.append(f"{_COMP_LABEL_AR.get(key, key)} مجهول (محايد)")
    return {
        "crop_id": c.crop_id,
        "name_ar": c.name_ar,
        "score": round(total, 4),
        "is_suited": c.is_suited,
        "breakdown": breakdown,
        "flags_ar": flags,
    }


def generate_candidates(
    candidates: list[CropCandidate],
    goal: FarmerGoal,
    top_n: int = 3,
    *,
    client_supplied: bool = False,
) -> dict:
    """يولّد بدائل مُقيَّمة مرتّبة حسب الهدف — كلّها مرئيّة، الأعلى مُبرَزة.

    لا حذف: الخيار غير المناسب يُرتَّب أدنى لكن يبقى معروضاً (استقلاليّة المزارع).
    """
    if isinstance(top_n, bool) or not isinstance(top_n, int) or top_n <= 0:
        raise ValueError("top_n must be a positive integer")
    scored = [score_candidate(c, goal, client_supplied=client_supplied) for c in candidates]
    # المناسب إقليميّاً أوّلاً ثمّ الأعلى درجةً: لا يتقدّم غير المناسب على مناسب
    # موجود (تجسيد «غير المناسب أدنى دون حذف»). الكلّ يبقى معروضاً.
    order = {True: 0, None: 1, False: 2}
    scored.sort(key=lambda s: (order[s["is_suited"]], -s["score"]))
    for i, s in enumerate(scored):
        s["rank"] = i + 1
        s["highlighted"] = not client_supplied and s["is_suited"] is True and i < top_n
    recommended = next((s for s in scored if s["highlighted"]), None)
    return {
        "goal": goal.value,
        "goal_ar": goal.label_ar,
        "display_only": True,  # طبقة استرشاد — لا تفرض قراراً
        "total_candidates": len(scored),
        "recommended": recommended,
        "decision": "PROVISIONAL" if recommended else "HOLD",
        "source": "client_unverified" if client_supplied else "internal",
        "candidates": scored,  # كلّها (مرتّبة) — لا حذف
        "all_options_visible": True,
        "weights_used": _GOAL_WEIGHTS[goal],
        "agency_note_ar": "مقارنة حسب الهدف. كل الخيارات معروضة، بما فيها المجهولة وغير المناسبة.",
        "honesty_note_ar": (
            "الصفات من إدخالك ولم تتحقّق منها المنصّة. هذه مقارنة افتراضيّة ولا تصدر عنها توصية زراعة."
            if client_supplied
            else "التقييم بأوزان صريحة. تُعرض الصفات المجهولة بقيمة محايدة للمقارنة."
        ),
    }
