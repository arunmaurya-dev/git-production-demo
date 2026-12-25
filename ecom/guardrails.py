"""Checks the LLM cannot skip. Each returns a list of problems; an empty list means pass.

Phrase matching catches known false claims only. A person still reads everything.
"""
import re
import unicodedata

# Never allowed: nothing in brand.json can make these true.
BANNED = {
    "false scarcity or urgency": r"\bonly \d+ (?:\w+ )?left\b|\blast (?:few|\d+) (?:pairs?|pieces?|items?)\b|"
        r"\bselling out\b|\balmost gone\b|\bhurry\b|\b(?:offer|sale) ends\b|\blimited (?:time|stock)\b|"
        r"\bsirf \d+ (?:\w+ )?(?:bache|bachi|left)\b|\bjaldi kar(?:o|ein|en)\b|सिर्फ \d+|जल्दी कर",
    "unprovable superlative": r"\b(?:india'?s|world'?s) (?:no\.? ?1|best|favou?rite|most)\b|(?:\bno\.? ?|#)1\b|\bnumber (?:1|one)\b|"
        r"\bbest (?:in|quality|price|shoes?|chappals?)\b|\bsabse (?:accha|acha|sasta)\b|\blowest price\b",
    "health claim": r"\b(?:cures?|heals?|relieves?|treats|orthop(?:a)?edic|doctor[- ]recommended|pain[- ]?(?:free|relief))\b",
    "guarantee": r"\b(?:100 ?%|fully)? ?guaranteed?\b|\brisk[- ]free\b",
}

# Allowed only when a fact in brand.json says the same thing.
NEEDS_FACT = {
    "waterproof": r"\bwater[- ]?(?:proof|resistant)\b",
    "leather": r"\bleather\b",
    "handmade": r"\bhand[- ]?(?:made|crafted|stitched)\b",
    "vegan / eco": r"\b(?:vegan|eco[- ]?friendly|sustainable|organic)\b",
    "free shipping": r"\bfree (?:shipping|delivery)\b",
    "returns or exchange": r"\b(?:returns?|refunds?|exchanges?|replacements?)\b",
    "cash on delivery": r"\b(?:cod|cash on delivery)\b",
    "warranty": r"\bwarranty\b",
    "discount": r"\b(?:discount|sale|(?<!we )offer|flat \d+|bogo|cashback)\b|\d+ ?% ?(?:off|discount|chhoot)|\bfree gift\b",
    "social proof": r"\b\d[\d,.]*\s?(?:k|lakh|crore)?\+? ?(?:\w+ )?(?:customers?|reviews?|buyers?|orders?|pairs sold)\b|"
        r"\b\d(?:\.\d)? ?(?:/ ?5|stars?|★)|\b(?:best[- ]?sell(?:er|ing)|award[- ]winning|customers? (?:love|say))\b",
}

MONEY = re.compile(
    r"(?:₹|\brs\.?|\binr)\s*(\d[\d,]*(?:\.\d+)?)|\b(\d[\d,]*(?:\.\d+)?)\s*(?:/-|\brupees?\b|\brs\b|\binr\b|\bonly\b)", re.I)


def normalise(text):
    """Undo look-alike tricks: full-width letters, zero-width characters, curly quotes, odd spacing."""
    text = unicodedata.normalize("NFKC", text)
    text = "".join(c for c in text if unicodedata.category(c) != "Cf").replace("’", "'")
    return re.sub(r"\s+", " ", text).lower()


def find_product(brand, sku):
    return next((p for p in brand["products"] if p["sku"] == sku), None)


def check_copy(text, brand, sku=None):
    clean, problems = normalise(text), []
    if not clean.strip():
        return ["The text is empty."]
    product = find_product(brand, sku) if sku else None
    if sku and not product:
        return [f"Unknown product {sku}."]

    for label, pattern in BANNED.items():
        if m := re.search(pattern, clean):
            problems.append(f'Blocked, {label}: "{m.group(0).strip()}".')

    # Without a SKU only shop-wide facts count: one product's fact is not true of the others.
    facts = [normalise(f) for f in brand["shop"]["facts"] + (product["facts"] if product else [])]
    facts = [f for f in facts if not re.search(r"\b(?:not|no|non)\b", f)]
    for label, pattern in NEEDS_FACT.items():
        for m in re.finditer(pattern, clean):
            found = m.group(0).strip()
            # Claims with a number (20% off, 500 customers) must match a fact exactly.
            ok = any(found in f if re.search(r"\d", found) else re.search(pattern, f) for f in facts)
            if not ok:
                problems.append(f'No fact in brand.json supports {label}: "{found}".')
                break

    allowed = {float(p["price"]) for p in ([product] if product else brand["products"])}
    for m in MONEY.finditer(clean):
        amount = float((m.group(1) or m.group(2)).replace(",", ""))
        if amount not in allowed:
            problems.append(f"₹{amount:g} is not the price of {sku or 'any product'}.")
    return problems


def check_budget(committed, change, cap):
    """committed: daily budgets already promised. change: what this action adds."""
    if change > 0 and committed + change > cap:
        return [f"Daily cap: ₹{committed:g} already committed + ₹{change:g} is over ₹{cap:g}."]
    return []
