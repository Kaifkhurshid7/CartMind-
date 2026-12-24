"""Deterministic suitability scoring plus a Gemini-written comparison summary."""

import json
import math
import re

from app.llm import prompts
from app.llm.gemini import get_llm
from app.utils.helpers import format_inr
from app.utils.logging import get_logger

log = get_logger("comparison")

PRIORITY_TO_CRITERION = {
    "battery": "battery",
    "performance": "performance",
    "speed": "performance",
    "display": "display",
    "screen": "display",
    "price": "value",
    "budget": "value",
    "cheap": "value",
    "camera": "camera",
    "sound": "rating",
    "quality": "rating",
    "reviews": "rating",
    "rating": "rating",
}

BASE_WEIGHTS = {
    "laptop": {"performance": 0.25, "battery": 0.2, "display": 0.1, "rating": 0.25, "value": 0.2, "confidence": 0.1},
    "headphones": {"battery": 0.25, "rating": 0.35, "value": 0.25, "features": 0.15, "confidence": 0.1},
    "phone": {
        "performance": 0.2,
        "battery": 0.2,
        "camera": 0.15,
        "display": 0.1,
        "rating": 0.2,
        "value": 0.15,
        "confidence": 0.1,
    },
}
BASE_WEIGHTS.update(
    {
        "tablet": {
            "performance": 0.25,
            "battery": 0.2,
            "display": 0.15,
            "rating": 0.2,
            "value": 0.15,
            "confidence": 0.05,
        },
        "watch": {
            "battery": 0.25,
            "display": 0.15,
            "features": 0.15,
            "rating": 0.25,
            "value": 0.15,
            "confidence": 0.05,
        },
        "tv": {"display": 0.35, "features": 0.1, "rating": 0.25, "value": 0.2, "confidence": 0.1},
        "camera": {"camera": 0.3, "features": 0.1, "rating": 0.3, "value": 0.2, "confidence": 0.1},
        "appliance": {"features": 0.1, "rating": 0.4, "value": 0.25, "confidence": 0.25},
        "book": {"rating": 0.5, "value": 0.2, "confidence": 0.3},
    }
)
DEFAULT_WEIGHTS = {"rating": 0.4, "value": 0.4, "confidence": 0.2}
# Score for a criterion a listing says nothing about (same as an unrated product): not knowing is not a strength.
UNKNOWN_SCORE = 0.4

# Free-text categories (anything outside laptop/phone/headphones) are mapped to a scoring family by keyword.
FAMILY_WORDS = {
    "tablet": ("tablet", "ipad", "tab"),
    "watch": ("smartwatch", "smart watch", "watch", "fitness band", "smart band"),
    "tv": ("tv", "television"),
    "camera": ("camera", "dslr", "mirrorless", "gopro", "webcam"),
    "book": ("book", "paperback", "hardcover", "novel", "textbook"),
    "appliance": (
        "kettle",
        "mixer",
        "grinder",
        "toaster",
        "iron",
        "fan",
        "cooler",
        "heater",
        "geyser",
        "cooker",
        "fryer",
        "vacuum",
        "purifier",
        "blender",
        "juicer",
        "oven",
        "microwave",
        "refrigerator",
        "washing machine",
        "air conditioner",
        "trimmer",
        "shaver",
        "induction",
    ),
}


def family(category: str | None) -> str:
    """Scoring family for a category string: a known key, a keyword match, or '' for the generic fallback."""
    cat = (category or "").strip().lower()
    if cat in BASE_WEIGHTS:
        return cat
    for fam, words in FAMILY_WORDS.items():
        if any(re.search(r"\b" + re.escape(w) + r"s?\b", cat) for w in words):
            return fam
    return ""


CPU_TIERS = (
    ("ryzen 9", 1.0),
    ("ryzen 7", 0.95),
    ("core i7", 0.95),
    ("m2", 0.95),
    ("m3", 1.0),
    ("ryzen 5", 0.75),
    ("core i5", 0.75),
    ("ryzen 3", 0.5),
    ("core i3", 0.5),
)


def _cpu_score(processor: str) -> float:
    """Rough processor tier from 0 to 1; unknown processors count as average."""
    low = processor.lower()
    return next((s for key, s in CPU_TIERS if key in low), 0.5)


def _display_score(display: str) -> float:
    """Display quality from 0 to 1, judged from panel keywords."""
    low = display.lower()
    if "oled" in low or "retina" in low:
        return 1.0
    if "qled" in low or "mini led" in low:
        return 0.95
    if "144hz" in low or "120hz" in low or "4k" in low or "uhd" in low:
        return 0.9
    if "ips" in low:
        return 0.8
    return 0.7 if "full hd" in low or "fhd" in low else 0.6


def _rating_score(p: dict) -> float:
    # Bayesian average so 4.7★ from 12 reviews doesn't beat 4.4★ from 8,000.
    """Star rating adjusted for the number of reviews, from 0 to 1."""
    n = p.get("review_count", 0)
    if n == 0:
        return 0.4  # unrated: below a typical rated product
    return ((p["rating"] * n + 4.0 * 100) / (n + 100)) / 5.0


def _confidence_score(p: dict) -> float:
    """How much review evidence backs the rating: ~10 reviews ≈ 0.25, 1,000 ≈ 0.75, 10,000+ = 1.0."""
    return min(1.0, math.log10(int(p.get("review_count", 0) or 0) + 1) / 4)


def criteria_scores(p: dict, peers: list[dict], budget: float | None, default_category: str = "") -> dict[str, float]:
    """Score one product from 0 to 1 on every criterion its family and specs support."""
    s = p["specs"]
    top_battery = max((x["specs"].get("battery_hours", 0) for x in peers), default=0) or 1
    out: dict[str, float] = {"rating": _rating_score(p), "confidence": _confidence_score(p)}
    ceiling = budget or max(x["price"] for x in peers)
    out["value"] = max(0.0, min(1.0, 1 - 0.6 * (p["price"] / ceiling))) if ceiling else 0.5

    if "battery_hours" in s:
        out["battery"] = min(1.0, s["battery_hours"] / top_battery)
    elif "battery_mah" in s:
        out["battery"] = min(1.0, s["battery_mah"] / 6000)
    category = family(p.get("category") or default_category)
    title_and_display = f"{p.get('name', '')} {s.get('display', '')}"
    if category == "laptop":
        gpu_bonus = 0.1 if "nvidia" in str(s.get("gpu", "")).lower() else 0.0
        out["performance"] = min(
            1.0,
            0.45 * _cpu_score(s.get("processor", ""))
            + 0.3 * min(s.get("ram_gb", 8) / 16, 1.0)
            + 0.15 * min(s.get("storage_gb", 256) / 512, 1.0)
            + gpu_bonus,
        )
        out["display"] = _display_score(s.get("display", ""))
    elif category == "phone":
        out["performance"] = min(
            1.0, 0.6 * min(s.get("ram_gb", 4) / 8, 1.0) + 0.4 * min(s.get("storage_gb", 64) / 256, 1.0)
        )
        out["camera"] = min(1.0, s.get("camera_mp", 12) / 108) * 0.5 + 0.5 * out["rating"]
        out["display"] = _display_score(s.get("display", ""))
    elif category == "headphones":
        out["features"] = min(1.0, len(p.get("features", [])) / 4) * 0.6 + (0.4 if s.get("anc") else 0.0)
    elif category == "tablet":
        out["performance"] = min(
            1.0, 0.6 * min(s.get("ram_gb", 4) / 8, 1.0) + 0.4 * min(s.get("storage_gb", 64) / 256, 1.0)
        )
        out["display"] = _display_score(title_and_display)
    elif category == "watch":
        out["display"] = _display_score(title_and_display)
        out["features"] = min(1.0, len(p.get("features", [])) / 4)
    elif category == "tv":
        out["display"] = _display_score(title_and_display)
        out["features"] = min(1.0, len(p.get("features", [])) / 4)
    elif category == "camera":
        out["camera"] = min(1.0, s.get("camera_mp", 12) / 48)
        out["features"] = min(1.0, len(p.get("features", [])) / 4)
    elif category == "appliance":
        out["features"] = min(1.0, len(p.get("features", [])) / 4)
    return out


def weights_for(requirements: dict, available: set[str]) -> dict[str, float]:
    """Family weights, boosted for the user's priorities and normalised over `available` criteria."""
    weights = dict(BASE_WEIGHTS.get(family(requirements.get("category")), DEFAULT_WEIGHTS))
    for pr in requirements.get("priorities", []):
        crit = PRIORITY_TO_CRITERION.get(pr.lower())
        if crit in weights:
            weights[crit] *= 2.5
    weights = {k: v for k, v in weights.items() if k in available}
    total = sum(weights.values()) or 1
    return {k: v / total for k, v in weights.items()}


def comparable_criteria(scores: list[dict[str, float]], requirements: dict) -> set[str]:
    """Criteria worth comparing: known for at least half the products, or for any product if the user prioritised it."""
    prioritised = {PRIORITY_TO_CRITERION.get(p.lower()) for p in requirements.get("priorities", [])}
    known = {c: sum(c in s for s in scores) for c in set().union(*scores)}
    return {c for c, n in known.items() if c in prioritised or 2 * n >= len(scores)}


def score_products(products: list[dict], requirements: dict) -> list[dict]:
    """Add `suitability` (0-100) and `score_breakdown` to each product, best first."""
    budget = (requirements.get("budget") or {}).get("maximum")
    scored = []
    for p in products:
        crit = criteria_scores(p, products, budget, (requirements.get("category") or ""))
        scored.append((p, crit))
    weights = weights_for(requirements, comparable_criteria([c for _, c in scored], requirements))
    out = []
    for p, crit in scored:
        total = sum(weights[k] * crit.get(k, UNKNOWN_SCORE) for k in weights)
        penalty = min(30, 8 * len(p.get("warnings", [])))
        out.append(
            {
                **p,
                "suitability": round(max(0.0, total * 100 - penalty), 1),
                "score_breakdown": {k: round(crit[k] * 100) for k in weights if k in crit},
                "unstated": [k for k in weights if k not in crit],
            }
        )
    # Ties go to the better-evidenced product, then the cheaper one.
    out.sort(key=lambda x: (-x["suitability"], -int(x.get("review_count", 0) or 0), x["price"]))
    return out


def _key_specs(p: dict) -> dict:
    """The specs worth showing in a comparison."""
    keep = ("ram_gb", "storage_gb", "battery_hours", "battery_mah", "processor", "display", "anc", "camera_mp", "type")
    return {k: v for k, v in p["specs"].items() if k in keep}


def build_comparison(scored: list[dict], requirements: dict) -> dict:
    """Table rows plus a short written summary."""
    rows = [
        {
            "id": p["id"],
            "name": p["name"],
            "price": p["price"],
            "specs": _key_specs(p),
            "rating": p["rating"],
            "review_count": p["review_count"],
            "suitability": p["suitability"],
        }
        for p in scored
    ]
    return {"table": rows, "summary": _summary(scored, requirements)}


def _summary(scored: list[dict], requirements: dict) -> str:
    """Comparison text from the model, or a template when no model is available."""
    compact = [
        {
            "name": p["name"],
            "price": p["price"],
            "specs": _key_specs(p),
            "rating": p["rating"],
            "reviews": p["review_count"],
            "suitability": p["suitability"],
        }
        for p in scored[:5]
    ]
    try:
        return (
            get_llm()
            .invoke(
                prompts.COMPARE.format(
                    requirements=json.dumps(requirements, ensure_ascii=False),
                    products=json.dumps(compact, ensure_ascii=False),
                ),
                system=prompts.SYSTEM,
            )
            .strip()
        )
    except Exception as exc:  # noqa: BLE001
        log.info("LLM comparison unavailable (%s); using templated summary", exc)
    top = scored[0]
    cheapest = min(scored, key=lambda p: p["price"])
    parts = [f"{top['name']} scores highest ({top['suitability']:.0f}%) at {format_inr(top['price'])}."]
    if cheapest["id"] != top["id"]:
        parts.append(f"{cheapest['name']} is the cheapest at {format_inr(cheapest['price'])}.")
    best_rated = max(scored, key=lambda p: p["rating"])
    if best_rated["id"] != top["id"]:
        parts.append(f"{best_rated['name']} has the best rating ({best_rated['rating']}★).")
    return " ".join(parts)


def analyze_reviews(products: list[dict], reviews: dict[str, dict]) -> dict[str, str]:
    """One-sentence review summary per product id."""
    payload = {
        p["id"]: {"name": p["name"], "rating": p["rating"], "snippets": reviews.get(p["id"], {}).get("reviews", [])}
        for p in products
    }
    if not any(v["snippets"] for v in payload.values()):  # nothing to summarise: save the model call
        return {
            pid: f"Rated {v['rating']} stars on the listing (no review text available)." for pid, v in payload.items()
        }
    try:
        data = get_llm().invoke_json(
            prompts.REVIEW_SUMMARY.format(reviews=json.dumps(payload, ensure_ascii=False)), system=prompts.SYSTEM
        )
        if isinstance(data, dict) and data:
            return {k: str(v) for k, v in data.items() if k in payload}
    except Exception as exc:  # noqa: BLE001
        log.info("LLM review summary unavailable (%s); using snippets", exc)
    return {
        pid: " ".join(v["snippets"][:2]) or f"Rated {v['rating']}★ on the listing (no review text available)."
        for pid, v in payload.items()
    }
