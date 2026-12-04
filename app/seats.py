"""Extraction des places (catégorie, bloc, rang, siège, porte) dans les e-mails de billetterie."""
import json
import re

FIELDS = ["categorie", "bloc", "rang", "place", "porte"]
LABELS = {
    "categorie": r"cat[ée]gorie|category|\bcat\b\.?|\bzone\b",
    "bloc": r"\bbloc\b|\bblock\b|\bsection\b|\bsec\.|\btribune\b|\bstand\b|\bbalcon\b|\bloge\b",
    "rang": r"\brang[ée]?e?\b|\brow\b|\brg\.",
    "place": r"\bsi[èe]ges?\b|\bplaces?\b|\bseats?\b|\bfauteuils?\b|\bn[°o]\s*de\s*place\b",
    "porte": r"\bportes?\b|\bentr[ée]e\b|\bgate\b|\bacc[èe]s\b|\bdoor\b|\bvomitoire\b",
}
STANDING = re.compile(r"\bfosse\b|\bpelouse\b|placement libre|\bdebout\b|\bstanding\b|general admission|\bfloor\b|\bparterre\b", re.I)
LABEL_RE = re.compile("|".join(f"(?P<{k}>{v})" for k, v in LABELS.items()), re.I)
SHORT = re.compile(r"^[A-Z0-9][A-Z0-9\-/]{0,9}$", re.I)
STOP = {"de", "du", "des", "la", "le", "les", "et", "à", "au", "pour", "par", "en", "sur", "libre", "assise", "assis",
        "numérotée", "numérotées", "numerotee", "disponible", "disponibles", "the", "and", "for", "of", "to"}


def _clean(v: str) -> str:
    v = re.sub(r"^[\s:#\-–=]+", "", v)
    v = re.sub(r"^(?:n[°o]\.?\s*(?=\d)|num[ée]ro\s+|number\s+|no\.\s*)", "", v, flags=re.I)
    return v.strip(" \t:-–,;.|")


def _valid(field: str, v: str) -> bool:
    if not v or v.lower() in STOP:
        return False
    if field == "categorie":
        return 1 <= len(v) <= 30 and not v.lower().startswith(("€", "prix"))
    first = v.split()[0]
    return bool(SHORT.match(first)) and first.lower() not in STOP and (field != "place" or any(c.isdigit() for c in first))


def _expand_places(v: str) -> list[str]:
    """« 5 à 8 », « 5-8 », « 5, 6 et 7 » → ['5','6','7','8']"""
    m = re.match(r"^([A-Z]?)(\d+)\s*(?:à|a|-|–|to|au)\s*\1?(\d+)$", v.strip(), re.I)
    if m and 0 <= int(m.group(3)) - int(m.group(2)) <= 20:
        return [f"{m.group(1)}{i}" for i in range(int(m.group(2)), int(m.group(3)) + 1)]
    parts = [p for p in re.split(r"\s*(?:,|/|\bet\b|\band\b|&)\s*", v) if p]
    if len(parts) > 1 and all(SHORT.match(p) and any(c.isdigit() for c in p) for p in parts):
        return parts
    return [v.split()[0]]


def extract_seats(text: str) -> list[dict]:
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    matches = list(LABEL_RE.finditer(text))
    found = []  # (pos, field, value)
    for i, m in enumerate(matches):
        field = m.lastgroup
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        raw = text[m.end():min(end, m.end() + 40)]
        raw = re.split(r"[\n\r|;]|\s{3,}|,(?!\s*\d)", raw)[0]
        v = _clean(raw)
        if field == "categorie" and re.match(r"^[0-9A-Z]{1,2}$", v):
            v = f"Catégorie {v}"
        elif field == "categorie":
            v = re.sub(r"^(cat[ée]gorie|category)\s*", "Catégorie ", v, flags=re.I).strip()
            v = re.split(r"\s+(?:-|–)\s+|\s{2,}|\s+\d+[.,]\d{2}\s*€", v)[0].strip()
        if field != "categorie" and field != "place":
            v = v.split()[0] if v else v
        if _valid(field, v):
            found.append((m.start(), field, v))
    # Regroupe en billets : un nouveau billet commence quand un champ déjà vu réapparaît
    groups, cur = [], {}
    for _, field, v in found:
        if field in cur and cur[field] != v:
            groups.append(cur)
            cur = {}
        cur[field] = v
    if cur:
        groups.append(cur)
    seats, ctx = [], {}
    for g in groups:
        # Les infos communes (catégorie, bloc, rang, porte) se reportent sur les billets suivants
        if "bloc" in g and g.get("bloc") != ctx.get("bloc"):
            ctx.pop("rang", None)
        ctx.update({k: v for k, v in g.items() if k != "place"})
        if "place" in g:
            for p in _expand_places(g["place"]):
                seats.append({**{k: ctx.get(k) for k in FIELDS if k != "place"}, "place": p})
    if not seats and (ctx.get("bloc") or ctx.get("rang")):
        seats.append({**{k: ctx.get(k) for k in FIELDS}})
    if not seats:
        if STANDING.search(text):
            sm = STANDING.search(text)
            end = text.find("\n", sm.end())
            line = text[sm.start():end if end != -1 else len(text)]
            line = re.split(r"\.\s|[·|,;]", line)[0].strip(" \t-:*")
            if re.search(r"placement libre", line, re.I) and not re.match(r"placement libre", line, re.I):
                line = re.split(r"\s*-\s*placement libre", line, flags=re.I)[0]
            cat = line if 0 < len(line) <= 60 else sm.group(0).capitalize()
            seats.append({"categorie": ctx.get("categorie") or cat, "bloc": None, "rang": None,
                          "place": "Placement libre", "porte": ctx.get("porte")})
        elif ctx.get("categorie"):
            seats.append({"categorie": ctx.get("categorie"), "bloc": None, "rang": None, "place": None, "porte": ctx.get("porte")})
    out, seen = [], set()
    for s in seats:
        key = tuple(s.get(k) for k in FIELDS)
        if key not in seen:
            seen.add(key)
            out.append({k: s.get(k) for k in FIELDS})
    return out[:40]


def label(seat: dict) -> str:
    parts = []
    names = {"categorie": "", "bloc": "Bloc", "rang": "Rang", "place": "Place", "porte": "Porte"}
    for k in FIELDS:
        v = seat.get(k)
        if v:
            parts.append(v if k == "categorie" or (k == "place" and not v[0].isdigit()) else f"{names[k]} {v}")
    return " · ".join(parts)


def loads(v) -> list[dict]:
    try:
        return json.loads(v) if v else []
    except (ValueError, TypeError):
        return []
