"""Conversion des devises vers l'euro au taux BCE du jour d'achat (api.frankfurter.app, gratuit, sans clé)."""
import json
import urllib.request
from datetime import date

from . import db

# Taux de secours si l'API ne répond pas (approximatifs, signalés comme tels)
FALLBACK = {"GBP": 1.17, "USD": 0.92, "CHF": 1.06, "CAD": 0.66, "AUD": 0.60}


def rate_to_eur(currency: str, day: str | None) -> tuple[float | None, bool]:
    """Renvoie (taux, exact). exact=False si on a dû utiliser le taux de secours."""
    currency = (currency or "EUR").upper()
    if currency == "EUR":
        return 1.0, True
    day = day or date.today().isoformat()
    key = f"fx:{currency}:{day}"
    cached = db.get_setting(key)
    if cached:
        return float(cached), True
    try:
        url = f"https://api.frankfurter.app/{day}?from={currency}&to=EUR"
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "compta-tickets"}), timeout=8) as r:
            rate = float(json.load(r)["rates"]["EUR"])
        db.set_setting(key, str(rate))
        return rate, True
    except Exception as e:
        print(f"[fx] {currency} {day} : {e}")
        return FALLBACK.get(currency), False


def to_eur(data: dict) -> dict:
    """Convertit les montants d'une extraction en euros et garde le montant d'origine."""
    cur = (data.get("currency") or "EUR").upper()
    data["currency"] = cur
    if cur == "EUR" or data.get("amount_ttc") is None:
        return data
    rate, exact = rate_to_eur(cur, data.get("date"))
    if rate is None:
        return data
    data["amount_orig"] = data["amount_ttc"]
    data["fx_rate"] = round(rate, 6) if exact else -round(rate, 6)  # négatif = taux approximatif
    for k in ("amount_ttc", "amount_ht"):
        if data.get(k) is not None:
            data[k] = round(data[k] * rate, 2)
    # TVA étrangère : non déductible en France
    data["vat"] = None
    data["vat_rate"] = None
    data["amount_ht"] = data["amount_ttc"]
    return data
