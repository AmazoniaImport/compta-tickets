"""Détection des e-mails d'achat et extraction des données comptables.

Deux moteurs :
- par règles (toujours disponible, gratuit) ;
- Claude (si ANTHROPIC_API_KEY est définie), plus fiable sur les tickets difficiles.
"""
import json
import re
import unicodedata
from datetime import date, datetime
from typing import Optional

from . import config, fx, seats as seats_mod

PURCHASE_KEYWORDS = [
    "facture", "invoice", "reçu", "recu", "receipt", "ticket", "votre commande",
    "confirmation de commande", "order confirmation", "votre achat", "paiement",
    "payment", "avoir", "note de frais", "bon de commande", "votre abonnement",
    "your order", "purchase", "vos billets", "your tickets", "e-ticket", "billet", "achat", "montant ttc", "total ttc",
]
NEGATIVE_KEYWORDS = ["newsletter", "désabonner de la newsletter", "webinar", "promo exclusive"]

MONTHS_FR = {
    "janvier": 1, "février": 2, "fevrier": 2, "mars": 3, "avril": 4, "mai": 5, "juin": 6,
    "juillet": 7, "août": 8, "aout": 8, "septembre": 9, "octobre": 10, "novembre": 11,
    "décembre": 12, "decembre": 12,
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6, "jul": 7, "aug": 8,
    "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}

CATEGORY_RULES = [
    ("Billetterie", ["ticketmaster", "see tickets", "seetickets", "fnac spectacles", "francebillet", "digitick", "dice.fm", "weezevent", "eventbrite", "shotgun", "billetterie", "billet", "e-ticket", "stubhub", "viagogo", "axs.com", "livenation", "live nation", "stade de france", "accor arena", "paris saint-germain", "psg"]),
    ("Carburant", ["total energies", "totalenergies", "esso", "shell", "bp ", "carburant", "gazole", "sp95", "sp98", "station"]),
    ("Transport", ["sncf", "uber", "bolt", "blablacar", "air france", "easyjet", "ryanair", "péage", "peage", "parking", "taxi", "ratp", "train"]),
    ("Restauration", ["restaurant", "deliveroo", "uber eats", "just eat", "mcdonald", "brasserie", "boulangerie", "café", "repas"]),
    ("Hébergement", ["hotel", "hôtel", "booking.com", "airbnb", "ibis", "nuitée"]),
    ("Logiciels & abonnements", ["abonnement", "subscription", "google workspace", "microsoft 365", "adobe", "notion", "canva", "openai", "anthropic", "github", "shopify", "saas", "licence"]),
    ("Télécom & internet", ["orange", "sfr", "bouygues", "free mobile", "freebox", "ovh", "o2switch", "hostinger", "ionos", "forfait", "box internet"]),
    ("Matériel informatique", ["apple", "ldlc", "materiel.net", "boulanger", "darty", "fnac", "ordinateur", "écran", "clavier", "souris"]),
    ("Énergie", ["edf", "engie", "électricité", "electricite", "gaz", "eau"]),
    ("Assurance", ["assurance", "axa", "maif", "macif", "allianz", "hiscox"]),
    ("Banque & frais", ["frais bancaires", "commission", "stripe fee", "paypal fee", "qonto", "shine"]),
    ("Publicité", ["facebook ads", "meta ads", "google ads", "publicité", "advertising"]),
    ("Fournitures", ["bureau vallée", "office depot", "fournitures", "papeterie", "amazon", "cdiscount", "leroy merlin", "castorama", "ikea"]),
]

AMOUNT = r"(-?\d{1,3}(?:[ .  ]\d{3})*(?:[.,]\d{2})|-?\d+(?:[.,]\d{2}))"
CURRENCY = r"\s*(?:€|£|\$|eur|euros?|gbp|usd|chf)?"

CUR_SYMBOLS = {"EUR": r"€|\beur\b|\beuros?\b", "GBP": r"£|\bgbp\b", "USD": r"\$|\busd\b", "CHF": r"\bchf\b"}


def detect_currency(text: str) -> str:
    counts = {c: len(re.findall(p, text or "", re.I)) for c, p in CUR_SYMBOLS.items()}
    best = max(counts, key=counts.get)
    return best if counts[best] else "EUR"


def _norm(s: str) -> str:
    return unicodedata.normalize("NFC", s or "").lower()


def parse_amount(s: str) -> Optional[float]:
    s = s.strip().replace(" ", " ").replace(" ", " ")
    s = re.sub(r"[€a-zA-Z\s]", "", s) if not re.search(r"\d \d{3}", s) else s.replace(" ", "")
    s = s.replace(" ", "")
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s:
        s = s.replace(",", ".")
    elif s.count(".") > 1:
        head, _, tail = s.rpartition(".")
        s = head.replace(".", "") + "." + tail
    try:
        return round(float(s), 2)
    except ValueError:
        return None


def is_purchase_email(subject: str, body: str, attachment_names: list[str]) -> bool:
    text = _norm(f"{subject}\n{body[:4000]}")
    names = _norm(" ".join(attachment_names))
    if any(k in text for k in NEGATIVE_KEYWORDS) and not attachment_names:
        return False
    hits = sum(1 for k in PURCHASE_KEYWORDS if k in text)
    has_money = bool(re.search(AMOUNT + r"\s*(€|eur)", text)) or "€" in text or "£" in text
    pdf_like = any(k in names for k in ["facture", "invoice", "receipt", "recu", "reçu", "ticket", "order"])
    return pdf_like or (hits >= 1 and has_money) or hits >= 3


def _find_labeled_amount(text: str, labels: list[str]) -> Optional[float]:
    for label in labels:
        for m in re.finditer(label + r"[^\d\n-]{0,40}(?:\n[ \t]*[£$€]?[ \t]*)?" + AMOUNT + CURRENCY, text, re.IGNORECASE):
            v = parse_amount(m.group(1))
            if v is not None:
                return v
    return None


def find_date(text: str) -> Optional[str]:
    patterns = [
        (r"\b(\d{1,2})[/.-](\d{1,2})[/.-](20\d{2})\b", "dmy"),
        (r"\b(20\d{2})-(\d{2})-(\d{2})\b", "ymd"),
        (r"\b(\d{1,2})[/.-](\d{1,2})[/.-](\d{2})\b", "dmy2"),
        (r"\b(\d{1,2})(?:er)?\s+([a-zéûè]+)\.?\s+(20\d{2})\b", "dMy"),
        (r"\b([a-z]+)\.?\s+(\d{1,2}),?\s+(20\d{2})\b", "Mdy"),
    ]
    low = _norm(text)
    for pat, kind in patterns:
        for m in re.finditer(pat, low):
            try:
                a, b, c = m.groups()
                if kind == "dmy":
                    d = date(int(c), int(b), int(a))
                elif kind == "ymd":
                    d = date(int(a), int(b), int(c))
                elif kind == "dmy2":
                    d = date(2000 + int(c), int(b), int(a))
                elif kind == "dMy":
                    if b not in MONTHS_FR:
                        continue
                    d = date(int(c), MONTHS_FR[b], int(a))
                else:
                    if a[:3] not in MONTHS_FR and a not in MONTHS_FR:
                        continue
                    d = date(int(c), MONTHS_FR.get(a, MONTHS_FR.get(a[:3])), int(b))
                if 2000 <= d.year <= datetime.now().year + 1:
                    return d.isoformat()
            except (ValueError, TypeError):
                continue
    return None


def guess_category(text: str) -> str:
    low = _norm(text)
    for cat, kws in CATEGORY_RULES:
        if any(k in low for k in kws):
            return cat
    return "Autre"


def vendor_from_sender(sender: str) -> str:
    m = re.match(r'\s*"?([^"<]+?)"?\s*<([^>]+)>', sender or "")
    if m and m.group(1).strip():
        name = m.group(1).strip()
    else:
        addr = (sender or "").strip("<> ")
        domain = addr.split("@")[-1] if "@" in addr else addr
        parts = domain.split(".")
        name = parts[-2] if len(parts) >= 2 else domain
    name = re.sub(r"\b(no-?reply|noreply|ne pas répondre|notifications?|factur\w*|billing)\b", "", name, flags=re.I)
    return name.strip(" -|·") or sender



def _order_from_subject(subject):
    """« Order Confirmation 451899977 », « Confirmation de votre commande 459878875 »."""
    m = re.search(r"(?:commande|order|booking|r[ée]servation)\D{0,25}?(\d[\d/-]{5,14}\w*)", subject or "", re.I)
    return m.group(1) if m else None


SALE_RE = re.compile(r"(?:vos|tes|your)\s+(?:billets?|places?|tickets?)\s+(?:ont|a|have|has)\s+(?:[ée]t[ée]\s+)?(?:been\s+)?(?:vendu|sold)|"
                     r"billets?\s+vendus?|tickets?\s+sold|vente\s+(?:confirm[ée]e|r[ée]alis[ée]e)|you(?:'ve| have)\s+sold|"
                     r"f[ée]licitations.{0,40}vendu|confirm[ée]\s+(?:votre|ta)\s+vente|vente\s+de\s+(?:vos\s+)?billets?\s+confirm|"
                     r"(?:sale|order)\s+confirmed.{0,40}sold|you\s+sold", re.I)
READY_RE = re.compile(r"billets?\s+(?:d[ée]finitifs?\s+)?(?:sont\s+|est\s+)?disponibles?|billets?\b[^.\n|]{0,60}\b(?:est|sont)\s+disponibles?|vos\s+e-?billets\s+sont\s+pr[êe]ts|"
                      r"(?:your\s+)?(?:e-?|mobile\s+)?tickets?\s+(?:are|is)\s+(?:now\s+)?(?:ready|available)|"
                      r"t[ée]l[ée]charge[rz]?\s+(?:vos|tes)\s+billets|m-?tickets?\s+(?:sont\s+)?disponibles?", re.I)
LISTING_RE = re.compile(r"mis(?:es)?\s+en\s+vente|(?:listing|annonce)\s+(?:is\s+)?(?:live|en\s+ligne|publi[ée]e)|"
                        r"your\s+tickets?\s+(?:are|is)\s+(?:now\s+)?listed|livr[ée]s?\s+pour\s+la\s+commande|tickets?\s+delivered", re.I)


def mail_kind(subject: str, body: str = "") -> Optional[str]:
    """« sale » (billets vendus), « ready » (billets à télécharger), « listing » (mise en vente / livraison
    à l'acheteur) ou None (achat ou autre). Basé sur le sujet d'abord, puis le début du texte."""
    for txt in (subject or "", (body or "")[:600]):
        if SALE_RE.search(txt):
            return "sale"
        if LISTING_RE.search(txt):
            return "listing"
        if READY_RE.search(txt):
            return "ready"
    return None


SALE_PLATFORMS = [("viagogo", "viagogo"), ("stubhub", "StubHub"), ("seatiks", "Seatiks"), ("ticketswap", "TicketSwap"),
                  ("fanpass", "Fanpass"), ("ticombo", "Ticombo"), ("tixstock", "Tixstock"), ("lysted", "Lysted"),
                  ("xs2event", "XS2Event"), ("gigsberg", "Gigsberg")]


def _labeled(text, labels, pat=r"([^\n|]+)"):
    for lab in labels:
        m = re.search(r"(?im)^\s*" + lab + r"\s*[:：]\s*" + pat, text)
        if m:
            return m.group(1).strip()
    return None


def parse_long_date(s: str) -> Optional[str]:
    """« vendredi, décembre 11, 2026 », « 11 décembre 2026 », « Friday, December 11, 2026 », « 11/12/2026 »."""
    if not s:
        return None
    t = _norm(s)
    months = dict(MONTHS_FR, **{"january": 1, "february": 2, "march": 3, "april": 4, "june": 6, "july": 7,
                                "august": 8, "september": 9, "october": 10, "november": 11, "december": 12,
                                "janv": 1, "févr": 2, "fevr": 2, "avr": 4, "juil": 7, "sept": 9, "déc": 12})
    mn = r"(" + "|".join(sorted(map(re.escape, months), key=len, reverse=True)) + r")\.?"
    for pat, order in ((mn + r"\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})", "mdy"), (r"(\d{1,2})(?:er)?\s+" + mn + r",?\s+(\d{4})", "dmy")):
        m = re.search(pat, t)
        if m:
            a, b, y = m.groups()
            mo, d = (months[a], int(b)) if order == "mdy" else (months[b], int(a))
            try:
                return date(int(y), mo, d).isoformat()
            except ValueError:
                return None
    return find_date(s)


def extract_sale(text: str, subject: str = "", sender: str = "", email_date: Optional[str] = None) -> dict:
    """Lit un e-mail de vente (viagogo, StubHub, Seatiks…) : plateforme, n° de commande, événement, date,
    places vendues, quantité, prix par billet et montant total (ce que Math touche)."""
    t = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    low = _norm(sender + " " + subject + " " + t[:3000])
    platform = next((label for k, label in SALE_PLATFORMS if k in low), None) or vendor_from_sender(sender)
    order = _labeled(t, [r"num[ée]ro\s+de\s+(?:commande|vente)", r"n°\s*(?:de\s+)?(?:commande|vente)", r"order\s+(?:number|id|no\.?)",
                         r"sale\s+(?:number|id)", r"r[ée]f[ée]rence(?:\s+de\s+(?:la\s+)?commande)?"], r"#?\s*([A-Z0-9-]{4,})")
    event = _labeled(t, [r"[ée]v[ée]nement", r"event", r"match", r"spectacle"])
    if not event:
        m = re.search(r"(?:vente de billets pour|billets? pour|tickets? for)\s+(.+?)(?:\s+(?:a|ont|has|have)\s+|[.!\n]|$)", t, re.I)
        event = m.group(1).strip() if m else None
    venue = _labeled(t, [r"lieu", r"venue", r"salle", r"stade"])
    date_s = _labeled(t, [r"date(?:\s+de\s+l'[ée]v[ée]nement)?", r"event\s+date"])
    event_date = parse_long_date(date_s) if date_s else None
    qty = _labeled(t, [r"nombre\s+de\s+billets", r"quantit[ée]", r"(?:number\s+of\s+)?tickets?", r"qty"], r"(\d{1,3})")
    each = _labeled(t, [r"prix\s+(?:par|du|unitaire\s+du)\s+billet", r"price\s+per\s+ticket", r"prix\s+unitaire"], AMOUNT)
    total = _labeled(t, [r"montant\s+total", r"total\s+(?:de\s+la\s+vente|[àa]\s+recevoir|payout)", r"(?:you\s+will\s+receive|vous\s+recevrez)",
                         r"total(?:\s+amount)?", r"montant(?:\s+net)?"], AMOUNT)
    seats_line = _labeled(t, [r"billets", r"tickets", r"places", r"si[èe]ges?", r"seats?"])
    seats = []
    if seats_line:
        m = re.search(r"(?:bloc|block|section|sect\.?|tribune)\s*([\w-]+)", seats_line, re.I)
        r = re.search(r"(?:rang|row)\s*([\w-]+)", seats_line, re.I)
        sts = re.search(r"(?:si[èe]ges?|seats?|places?)\s*([\d, -]+\d)", seats_line, re.I)
        if m or r:
            seats = [{k: v for k, v in (("bloc", m.group(1) if m else None), ("rang", r.group(1) if r else None),
                                        ("place", sts.group(1).strip() if sts else None)) if v}]
        if not qty:
            mq = re.search(r"\((\d{1,3})\s*(?:billets?|tickets?)\)", seats_line, re.I)
            qty = mq.group(1) if mq else None
    qty = int(qty) if qty else None
    each_v = parse_amount(each) if each else None
    total_v = parse_amount(total) if total else None
    if total_v is None and each_v is not None and qty:
        total_v = round(each_v * qty, 2)
    cur = detect_currency(t)
    res = {"platform": platform, "order": order, "event_name": short_event(event) if event else None, "venue": venue,
           "event_date": event_date, "quantity": qty, "seats": seats, "price_each": each_v, "total": total_v,
           "currency": cur, "sold_at": (email_date or "")[:10] or None}
    if cur != "EUR" and total_v is not None:
        rate, _exact = fx.rate_to_eur(cur, res["sold_at"])
        if rate:
            res["total_orig"], res["total"] = total_v, round(total_v * rate, 2)
    return res


def short_event(name):
    """« AMERICAN EXPRESS PRESENTS BST HYDE PARK - CELINE DION » -> « Celine Dion BST Hyde Park »."""
    if not name:
        return name
    n = re.sub(r"\s+", " ", name).strip()
    n = re.sub(r"^.{0,60}?\b(?:presents?|pr[ée]sente(?:nt)?)\s*:?\s+", "", n, flags=re.I)
    stripped = n != re.sub(r"\s+", " ", name).strip()
    parts = [x.strip() for x in re.split(r"\s+[-–—]\s+", n) if x.strip()]
    # Format Ticketmaster UK « SPONSOR PRESENTS LIEU - ARTISTE » : l'artiste d'abord
    if len(parts) == 2 and (stripped or n.isupper()):
        n = f"{parts[1]} {parts[0]}"
    if n.isupper() or n.islower():
        n = " ".join(w if (w.isupper() and not re.search(r"[AEIOUY]", w)) or re.match(r"^\d", w)
                     else w.capitalize() for w in n.split(" "))
    return n


def extract_rules(text: str, subject: str = "", sender: str = "", email_date: Optional[str] = None) -> dict:
    full = f"{subject}\n{text}"
    currency = detect_currency(full)
    ttc = _find_labeled_amount(full, [
        r"total\s*\(incl[^)\n]*\)", r"total\s*incl", r"total\s*ttc", r"montant\s*ttc", r"net\s*[àa]\s*payer", r"total\s*[àa]\s*payer",
        r"montant\s*total", r"total\s*pay[ée]", r"montant\s*pay[ée]", r"amount\s*paid",
        r"total\s*\(ttc\)", r"grand\s*total", r"order\s*total", r"\btotal\b", r"\bmontant\b",
    ])
    ht = _find_labeled_amount(full, [r"total\s*ht", r"montant\s*ht", r"sous-?total", r"subtotal"])
    vat = _find_labeled_amount(full, [r"total\s*tva", r"montant\s*tva", r"\btva\b(?:\s*\d{1,2}(?:[.,]\d+)?\s*%)?", r"\bvat\b(?:\s*\d{1,2}(?:[.,]\d+)?\s*%)?", r"\btax\b"])
    rate = None
    m = re.search(r"(?:tva|vat)[^\d\n]{0,15}(20|10|5[.,]5|2[.,]1)\s*%", full, re.I) or \
        re.search(r"(20|10|5[.,]5|2[.,]1)\s*%\s*(?:tva|vat)", full, re.I)
    if m:
        rate = float(m.group(1).replace(",", "."))
    # Cohérence : compléter ce qui manque
    if ttc is not None and vat is not None and ht is None:
        ht = round(ttc - vat, 2)
    if ttc is not None and ht is not None and vat is None and ttc >= ht:
        vat = round(ttc - ht, 2)
    if ttc is None and ht is not None and vat is not None:
        ttc = round(ht + vat, 2)
    if ttc is None:
        euros = [parse_amount(x) for x in re.findall(AMOUNT + r"\s*(?:€|eur)", full, re.I)]
        euros += [parse_amount(x) for x in re.findall(r"(?:£|\$|€)\s?" + AMOUNT, full)]
        euros = [e for e in euros if e is not None]
        if euros:
            ttc = max(euros)
    if vat is None and ttc is not None and rate:
        vat = round(ttc - ttc / (1 + rate / 100), 2)
        ht = round(ttc - vat, 2)
    if rate is None and ht and vat:
        r = round(vat / ht * 100, 1)
        rate = min([20.0, 10.0, 5.5, 2.1], key=lambda x: abs(x - r)) if abs(min([20, 10, 5.5, 2.1], key=lambda x: abs(x - r)) - r) < 0.6 else r

    inv = re.search(r"(?:facture|invoice|commande|order|reçu|receipt)\s*(?:n[°o]\.?|#|num[ée]ro)\s*[:\s]*([A-Z0-9][A-Z0-9\-_/]{2,})", full, re.I)
    pay = None
    lowfull = _norm(full)
    for k, v in [("carte", "Carte bancaire"), ("cb ", "Carte bancaire"), ("visa", "Carte bancaire"), ("mastercard", "Carte bancaire"),
                 ("paypal", "PayPal"), ("virement", "Virement"), ("prélèvement", "Prélèvement"), ("espèces", "Espèces")]:
        if k in lowfull:
            pay = v
            break
    vendor = vendor_from_sender(sender)
    qty = None
    mq = re.search(r"\b(\d{1,2})[ \t]*(?:x[ \t]*)?(?:billets?|places?|e-?tickets?|tickets?)\b", full, re.I) or \
        re.search(r"(?:quantit[ée]|qt[ée]|quantity|nombre de billets)\s*:?\s*(\d{1,2})\b", full, re.I) or \
        re.search(r"(?m)^\s*(\d{1,2})[ \t]?x[ \t]+[A-Za-z]", full)
    if mq:
        qty = int(mq.group(1))
    event = None
    me = re.search(r"(?:[ée]v[ée]nement|spectacle|concert|event|artiste)\s*:\s*([^\n]{3,80})", full, re.I)
    if me:
        event = me.group(1).strip()
    if not event:
        for pat in [r"your (.+?) ticket confirmation", r"your tickets? for (.+)", r"vos billets pour (.+)",
                    r"order confirmation\s*:\s*(.+)", r"^(.+?)\s*:\s*confirmation de (?:commande|r[ée]servation)",
                    r"^(?:fwd?:\s*)?(.+?)\s+-\s+(?:booking|order) confirmation", r"confirmation de commande\s*[:-]\s*(.+)",
                    r"billets? (?:pour|de) (.+?)(?: - confirmation|$)", r"(?:tickets?|billets?) confirmation[ :-]+(.+)"]:
            ms = re.search(pat, subject or "", re.I)
            if ms and 3 <= len(ms.group(1).strip()) <= 120:
                event = ms.group(1).strip(" !.-")
                break
    if not event:
        mo = re.search(r"(?im)^.*(?:order|commande)\s*(?:#|n[°o])[^\n]*\n\s*([^\n]{3,120})", text or "")
        if mo and not re.match(r"^[\d£$€]", mo.group(1).strip()):
            event = mo.group(1).strip()
    event_date = None
    md = re.search(r"(?:date\s*(?:de\s*l'|du\s*)?(?:[ée]v[ée]nement|concert|spectacle|repr[ée]sentation)|event\s*date)\s*:?\s*([^\n]{4,60})", full, re.I)
    if md:
        event_date = find_date(md.group(1))
    if not event_date:
        # « Fri 09 Jul 2027 - 2:00 pm », « samedi 14 mars 2027 à 20h00 » : date suivie d'une heure = date du concert
        mt = re.search(r"(\b\d{1,2}(?:er)?[ /.-](?:\d{1,2}|[a-zéûè]{3,9}\.?)[ /.-]\d{4})[^\n\d]{0,8}\d{1,2}(?::\d{2}|h\d{0,2})\s*(?:am|pm)?",
                       full, re.I)
        if mt:
            event_date = find_date(mt.group(1))
            md = mt
    # Date d'achat : on exclut la date de l'événement, et une date postérieure à la réception de l'e-mail
    purchase_date = find_date(full.replace(md.group(0), " ") if md else full)
    if not purchase_date or (email_date and purchase_date > email_date):
        purchase_date = email_date or purchase_date
    if event and (len(re.findall(r"[A-Za-zÀ-ÿ]", event)) < 3 or re.search(r"\b(refund|rembours|conditions|terms)\b", event, re.I)):
        event = None  # bout de texte sans nom d'événement (« ** , - », phrase des CGV…)
    seat_list = seats_mod.extract_seats(full)
    # Ticketmaster.fr (PDF « Billet n°1, n°2… ») : « ARTISTE - SALLE - VILLE », puis la date, puis la catégorie
    n_billets = len(set(re.findall(r"(?im)^\s*billet\s*n[°o]\s*(\d{1,3})\b", full)))
    mtm = re.search(r"(?im)^[ \t]*([^\n]{4,150}?\s-\s[^\n]{2,120})\n\s*((?:lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche)"
                    r"\s+\d{1,2}(?:er)?\s+[a-zéèûô]+\s+\d{4})[^\n]*\n\s*([^\n]{2,60})", full)
    if mtm:
        parts = [x.strip() for x in mtm.group(1).split(" - ")]
        event = re.sub(r"\s*:\s*", " : ", " - ".join(parts[:2]))
        if event.isupper():
            event = " ".join(w if len(w) <= 3 and w.isalnum() and any(ch.isdigit() for ch in w) else w.capitalize()
                             for w in event.split(" "))
        event_date = find_date(mtm.group(2)) or event_date
        cat_tm = mtm.group(3).strip()
        if not seat_list and n_billets and not re.match(r"^\d", cat_tm):
            seat_list = [{"categorie": cat_tm, "bloc": None, "rang": None, "place": None, "porte": None}
                         for _ in range(min(n_billets, 40))]
    if n_billets:
        qty = n_billets
    if not seat_list:
        # Ticketmaster UK : « 2 x Primary Entry + Premium Bundle - 3rd Release   £343.90 » sans bloc ni siège
        mc = re.search(r"(?im)^\s*(\d{1,2})\s*x\s+([^\n£$€]{4,80}?)\s*[£$€]\s?\d", full)
        if mc and not re.search(r"fee|frais|charge", mc.group(2), re.I):
            n = int(mc.group(1))
            seat_list = [{"categorie": mc.group(2).strip(), "bloc": None, "rang": None,
                          "place": "Placement libre", "porte": None} for _ in range(min(n, 40))]
            qty = qty or n
    if seat_list and all(x.get("place") and x["place"][0].isdigit() for x in seat_list):
        qty = len(seat_list)
    elif qty and qty > 1 and len(seat_list) == 1 and seat_list[0].get("place") == "Placement libre":
        seat_list = [dict(seat_list[0]) for _ in range(min(qty, 40))]
    return {
        "seats": seat_list,
        "event_name": short_event(event),
        "event_date": event_date,
        "quantity": qty,
        "date": purchase_date,
        "vendor": vendor,
        "amount_ttc": ttc,
        "amount_ht": ht,
        "vat": vat,
        "vat_rate": rate,
        "currency": currency,
        "category": guess_category(f"{vendor} {full}"),
        "invoice_number": inv.group(1) if inv else _order_from_subject(subject),
        "payment_method": pay,
        "engine": "regles",
    }


CLAUDE_SCHEMA = {
    "type": "object",
    "properties": {
        "is_purchase": {"type": "boolean", "description": "true si c'est une preuve d'achat (facture, ticket, reçu, confirmation de paiement)"},
        "date": {"type": ["string", "null"], "description": "Date d'achat au format AAAA-MM-JJ"},
        "vendor": {"type": ["string", "null"]},
        "amount_ttc": {"type": ["number", "null"]},
        "amount_ht": {"type": ["number", "null"]},
        "vat": {"type": ["number", "null"]},
        "vat_rate": {"type": ["number", "null"]},
        "currency": {"type": "string", "description": "Code ISO de la devise des montants (EUR, GBP, USD…)"},
        "category": {"type": "string", "enum": config.CATEGORIES},
        "invoice_number": {"type": ["string", "null"], "description": "N° de facture ou de commande"},
        "payment_method": {"type": ["string", "null"]},
        "event_name": {"type": ["string", "null"], "description": "Pour des billets : artiste / nom du concert ou spectacle, et lieu"},
        "event_date": {"type": ["string", "null"], "description": "Pour des billets : date de l'événement AAAA-MM-JJ (différente de la date d'achat)"},
        "quantity": {"type": ["integer", "null"], "description": "Nombre de billets ou d'articles"},
        "seats": {
            "type": "array",
            "description": "Une entrée par billet/place. Vide si ce n'est pas de la billetterie. Pour une fosse ou un placement libre, place = 'Placement libre'.",
            "items": {
                "type": "object",
                "properties": {
                    "categorie": {"type": ["string", "null"], "description": "Catégorie / zone tarifaire (ex. Catégorie 1, Carré Or, Fosse)"},
                    "bloc": {"type": ["string", "null"], "description": "Bloc, section ou tribune"},
                    "rang": {"type": ["string", "null"]},
                    "place": {"type": ["string", "null"], "description": "Numéro de siège"},
                    "porte": {"type": ["string", "null"], "description": "Porte, entrée ou accès"},
                },
                "required": ["categorie", "bloc", "rang", "place", "porte"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["is_purchase", "date", "vendor", "amount_ttc", "amount_ht", "vat", "vat_rate",
                 "currency", "category", "invoice_number", "payment_method", "event_name", "event_date", "quantity", "seats"],
    "additionalProperties": False,
}


def extract_claude(text: str, subject: str, sender: str, email_date: Optional[str],
                   file_data: Optional[bytes] = None, file_type: Optional[str] = None) -> Optional[dict]:
    """Extraction par Claude. Renvoie None en cas d'échec (on garde alors le résultat des règles)."""
    import anthropic

    client = anthropic.Anthropic()
    prompt = (
        "Voici un e-mail reçu par un professionnel français qui achète notamment des billets de concert. "
        "Extrais les données comptables de l'achat et, s'il s'agit de billets, l'événement, sa date, le nombre de billets "
        "et le détail de chaque place (catégorie, bloc/section, rang, siège, porte). "
        "Montants en nombre décimal (point), sans symbole. Si une donnée est absente, mets null. "
        f"Date de réception de l'e-mail : {email_date or 'inconnue'}.\n\n"
        f"Expéditeur : {sender}\nObjet : {subject}\n\n---\n{text[:30000]}"
    )
    try:
        response = client.beta.messages.create(
            model=config.CLAUDE_MODEL,
            max_tokens=2000,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": CLAUDE_SCHEMA}},
            messages=[{"role": "user", "content": _content(prompt, file_data, file_type)}],
        )
    except anthropic.APIError as e:  # réseau, quota, clé invalide…
        print(f"[claude] erreur API : {e}")
        return None
    if response.stop_reason == "refusal":
        return None
    txt = next((b.text for b in response.content if b.type == "text"), None)
    if not txt:
        return None
    data = json.loads(txt)
    data["engine"] = "claude"
    return data


def _content(prompt: str, file_data: Optional[bytes], file_type: Optional[str]):
    """Joint le PDF ou la photo du ticket pour que Claude le lise directement (utile pour les scans)."""
    import base64
    if not file_data or len(file_data) > 20_000_000:
        return prompt
    b64 = base64.standard_b64encode(file_data).decode()
    if file_type == "application/pdf":
        block = {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": b64}}
    elif file_type in ("image/jpeg", "image/png", "image/gif", "image/webp"):
        block = {"type": "image", "source": {"type": "base64", "media_type": file_type, "data": b64}}
    else:
        return prompt
    return [block, {"type": "text", "text": prompt}]


def extract(text: str, subject: str = "", sender: str = "", email_date: Optional[str] = None,
            file_data: Optional[bytes] = None, file_type: Optional[str] = None) -> dict:
    result = extract_rules(text, subject, sender, email_date)
    if config.USE_CLAUDE:
        ai = extract_claude(text, subject, sender, email_date, file_data, file_type)
        if ai:
            for k, v in ai.items():
                if v not in (None, "", []):
                    result[k] = v
    result["event_name"] = short_event(result.get("event_name"))
    return fx.to_eur(result)
