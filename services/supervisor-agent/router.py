#!/usr/bin/env python3
"""
Hierarchical Intent Router for SAHOOL Supervisor Agent
Classifies queries into domains and sub-intents for skill routing.
"""

import functools
import re
import unicodedata

# S15: the intent needs the first words, not 160 KB. Matching is linear anyway (below); the
# bound also caps NFKC and the per-pattern scans. حدٌّ للمدخل قبل أيّ مطابقة.
MAX_ROUTED_QUERY_CHARS = 4096

# «كيف حال حقلي» and nothing else but courtesy or «today». Any other word may be a second
# question that this router doesn't know, and the field report would leave it unanswered.
# A crop may name the field («حقل القمح»); the report says that the crop was not checked.
_FIELD_CROPS = (
    "قمح شعير ذرة دخن سمسم قطن طماطم بطاطس بصل ثوم فول فاصوليا فاصولياء لوبيا عدس حلبة"
    " بازلاء برسيم بطيخ شمام خيار فلفل باذنجان بامية بن قات عنب كوسة بطاطا"
).split()
_FIELDS = ["حقل", "حقلي", "حقلنا", "الحقل"]
_FIELDS += [f"حقل {article}{crop}" for article in ("", "ال") for crop in _FIELD_CROPS]
_FIELDS += ["حقل ذرة رفيعة", "حقل الذرة الرفيعة"]
_FIELD_OVERVIEW = {
    f"كيف {verb}حال {field}".replace("ة", "ه") for verb in ("", "هو ") for field in _FIELDS
}
_COURTESY = frozenset(
    "السلام عليكم ورحمة الله وبركاته مرحبا اهلا صباح مساء الخير يا من فضلك لو سمحت"
    " اليوم الان حاليا".split()
)


def _asks_only_after_the_field(query: str) -> bool:
    words = [w for w in re.findall(r"\w+", query) if w not in _COURTESY]
    return " ".join(words).replace("ة", "ه") in _FIELD_OVERVIEW


def _normalize(query: str) -> str:
    """Normalize Arabic orthography without matching inside unrelated words."""
    query = unicodedata.normalize("NFKC", query).lower()
    query = re.sub(r"[\u0640\u064b-\u065f\u0670]", "", query)
    return query.translate(str.maketrans("أإآٱى", "ااااي"))


def _top_level_terms(pattern: str) -> list[str]:
    """Split on ``|`` outside groups: ``(?:صحة|حالة).*حقل`` is one term, not two."""
    terms, depth, start = [], 0, 0
    for i, ch in enumerate(pattern):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "|" and depth == 0:
            terms.append(pattern[start:i])
            start = i + 1
    terms.append(pattern[start:])
    return terms


@functools.lru_cache(maxsize=256)
def _compile(pattern: str) -> tuple[re.Pattern | None, tuple[tuple[re.Pattern, re.Pattern], ...]]:
    r"""``(?<!\w)(?:a|b|head.*tail)(?!\w)`` split into one plain regex and (head, tail) pairs.

    S15: ``re.search`` retried ``head.*tail`` from every ``head`` and ran each ``.*`` to the end
    of the line — quadratic (160 KB of «صحة » = 17 s). Same language, linear: the leftmost
    ``head`` (fixed-length literals, so it also ends first), then one search for ``tail`` after it,
    on the same line (``.`` never crossed a newline). كان التراجع تربيعيّاً؛ صار مسحاً واحداً.
    """
    plain, spans = [], []
    for term in _top_level_terms(pattern):
        if re.fullmatch(r"[\u0621-\u064a]+", term):
            term = "(?:ال)?" + term
        if ".*" in term:
            head, _, tail = term.partition(".*")
            if any(c in head + tail for c in ".*+{"):
                raise ValueError(f"routing term must be head.*tail of literals: {term!r}")
            spans.append(
                (re.compile(r"(?<!\w)(?:" + head + ")"), re.compile("(?:" + tail + r")(?!\w)"))
            )
        else:
            if any(c in term for c in "*+{"):
                raise ValueError(f"routing term must not repeat: {term!r}")
            plain.append(term)
    regex = re.compile(r"(?<!\w)(?:" + "|".join(plain) + r")(?!\w)") if plain else None
    return regex, tuple(spans)


def _matches(pattern: str, query: str) -> bool:
    regex, spans = _compile(pattern)
    if regex is not None and regex.search(query):
        return True
    lines = query.split("\n") if spans else []
    for head, tail in spans:
        for line in lines:
            first = head.search(line)
            if first is not None and tail.search(line, first.end()):
                return True
    return False


class HierarchicalRouter:
    """
    Two-level routing:
    Level 1: Domain (remote_sensing, crop_model, market, advisory)
    Level 2: Sub-intent (ndvi, irrigation, pest, price, etc.)
    """

    def __init__(self, skill_libraries: dict):
        self.skill_libraries = skill_libraries

        # Domain keywords (Arabic + English)
        self.domain_patterns = {
            "remote_sensing": [
                r"ndvi|ندفي|(?:صحة|حالة).*حقل(?:ي)?|صورة.*فضائية|satellite|sentinel|أقمار|خرائط",
                r"لون|green|red|nir|swir|radar|رادار|sar",
            ],
            "crop_model": [
                r"wofost|محاكاة|نموذج|yield|إنتاج|محصول|توقع|تنبؤ|biomass|كتلة.*حيوية|gdd|phenology",
                r"irrigation|irrigate|(?:ال)?ري|اروي|أسقي|اسقي|سقي|مياه|احتياج.*مائي|احتياجات.*مائية|احتياج.*ري|حاجة.*مياه|et0|evapotranspiration|تبخير|fertilizer|تسميد|npk",
            ],
            "market": [
                r"price|سعر|market|سوق|buy|buyer|buyers|buying|sell|seller|selling|بيع|شراء|contract|عقد",
                r"carbon|كربون|credit|ائتمان|subsidy|إعانة|loan|قرض",
            ],
            "advisory": [
                r"pest|آفة|insect|insects|حشرة|حشرات|disease|مرض|بقع(?:ة)?|weed|أعشاب|advice|نصيحة|recommend|توصية|what.*do|ماذا.*أفعل",
                r"help|مساعدة|problem|مشكلة|symptom|عرض|damage|ضرر|treatment|علاج",
            ],
        }

        self.sub_intent_patterns = {
            "remote_sensing": {
                "ndvi": r"ndvi|ندفي|vegetation_index|مؤشر.*نبات",
                "full_analysis": r"full.*analysis|تحليل.*شامل|complete.*report|تقرير.*كامل",
                "change_detection": r"change|تغير|difference|فرق|compare|مقارنة|before.*after|قبل.*بعد",
            },
            "crop_model": {
                "simulate_current": r"simulate|محاكاة|model|نموذج|predict|تنبؤ|forecast|توقع",
                "irrigation_advice": r"irrigation|irrigate|(?:ال)?ري|اروي|أسقي|اسقي|سقي|مياه|water.*need|حاجة.*مياه|احتياج.*مائي|احتياجات.*مائية|احتياج.*ري|when.*water|متى.*أسقي|schedule|جدول",
                "fertilizer_advice": r"fertilizer|تسميد|npk|nutrient|غذائ|feed|أطعم|when.*fertilize|متى.*أسمد",
            },
            "market": {
                "price_current": r"price|سعر|cost|تكلفة|how.*much|كم.*سعر",
                "price_forecast": r"forecast|توقع|future|مستقبل|trend|اتجاه|will.*price|هل.*يرتفع|next.*month|الشهر.*القادم(?:ة)?",
                "create_contract": r"contract|عقد|sell.*before|بيع.*قبل|forward|آجل|pre.*harvest|قبل.*الحصاد|buyer|مشتري",
            },
            "advisory": {
                "pest_id": r"pest|آفة|insect|insects|حشرة|حشرات|bug|بق|worm|دودة|identify|تشخيص|what.*this|ما.*هذا|photo.*pest|صورة.*آفة",
                "disease_id": r"disease|مرض|fungus|فطر|virus|فيروس|bacteria|بكتيريا|spot|بقع(?:ة)?|rot|تعفن|wilt|ذبول",
                "general_advice": r"advice|نصيحة|recommend|توصية|suggest|أقترح|what.*do|ماذا.*أفعل|how.*improve|كيف.*أحسن|best.*practice|أفضل.*ممارسة",
            },
        }

    async def classify_intent(self, query: str) -> tuple[str, str, float]:
        """
        Returns: (domain, sub_intent, confidence)
        """
        query_lower = _normalize(query[:MAX_ROUTED_QUERY_CHARS])

        # Level 1: Domain classification
        domain_scores = {}
        for domain, patterns in self.domain_patterns.items():
            score = sum(1 for p in patterns if _matches(_normalize(p), query_lower))
            domain_scores[domain] = score

        if not any(domain_scores.values()) and _asks_only_after_the_field(query_lower):
            domain_scores["remote_sensing"] = 1

        # Default to advisory if no match
        if max(domain_scores.values(), default=0) == 0:
            return "advisory", "general_advice", 0.5

        # A specific market intent wins over generic "forecast/crop" language.
        # Disease symptoms win over a generic field-health inquiry.
        if domain_scores["market"]:
            best_domain = "market"
        elif _matches(_normalize(self.sub_intent_patterns["advisory"]["disease_id"]), query_lower):
            best_domain = "advisory"
        else:
            best_domain = max(domain_scores, key=domain_scores.get)
        domain_confidence = min(0.95, 0.5 + domain_scores[best_domain] * 0.15)

        # Level 2: Sub-intent classification
        sub_scores = {}
        if best_domain in self.sub_intent_patterns:
            for sub_intent, pattern in self.sub_intent_patterns[best_domain].items():
                if _matches(_normalize(pattern), query_lower):
                    sub_scores[sub_intent] = 1.0

        if sub_scores:
            priority = {
                "market": ("create_contract", "price_forecast", "price_current"),
                "advisory": ("disease_id", "pest_id", "general_advice"),
                "crop_model": ("irrigation_advice", "fertilizer_advice", "simulate_current"),
            }.get(best_domain, tuple(sub_scores))
            best_sub = next(key for key in priority if key in sub_scores)
            sub_confidence = 0.9
        else:
            # Default sub-intent for domain
            defaults = {
                "remote_sensing": "full_analysis",
                "crop_model": "simulate_current",
                "market": "price_current",
                "advisory": "general_advice",
            }
            best_sub = defaults.get(best_domain, "general_advice")
            sub_confidence = 0.6

        overall_confidence = (domain_confidence + sub_confidence) / 2

        return best_domain, best_sub, round(overall_confidence, 2)
