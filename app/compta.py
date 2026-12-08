"""Logique comptable : plan comptable, périodes, statistiques, journal."""
from datetime import date, timedelta

# Compte de charge (Plan comptable général) par catégorie
PCG = {
    "Billetterie": ("607", "Achats de marchandises (billets)"),
    "Marchandises": ("607", "Achats de marchandises"),
    "Carburant": ("6061", "Fournitures non stockables (carburant)"),
    "Énergie": ("6061", "Fournitures non stockables (énergie)"),
    "Fournitures": ("6064", "Fournitures administratives"),
    "Matériel informatique": ("6063", "Petit équipement"),
    "Assurance": ("616", "Primes d'assurance"),
    "Honoraires": ("622", "Honoraires"),
    "Publicité": ("623", "Publicité"),
    "Transport": ("6251", "Voyages et déplacements"),
    "Hébergement": ("6256", "Missions (hébergement)"),
    "Restauration": ("6257", "Réceptions (repas)"),
    "Télécom & internet": ("626", "Frais postaux et télécommunications"),
    "Banque & frais": ("627", "Services bancaires"),
    "Logiciels & abonnements": ("651", "Redevances logiciels et abonnements"),
    "Autre": ("628", "Charges externes diverses"),
}
TVA_DEDUCTIBLE = ("44566", "TVA déductible sur autres biens et services")
FOURNISSEURS = ("401", "Fournisseurs")

PERIODS = {
    "mois": "Ce mois",
    "trimestre": "Ce trimestre",
    "annee": "Cette année",
    "12m": "12 derniers mois",
    "tout": "Tout",
}


# Stock = billets validés, pas encore revendus, dont le concert n'est pas passé
STOCK_WHERE = """status='valide' AND category='Billetterie' AND resale_price IS NULL AND sold_at IS NULL
                 AND (event_date IS NULL OR event_date >= ?)"""


def period_bounds(period: str, today: date | None = None) -> tuple[str | None, str | None]:
    t = today or date.today()
    if period == "mois":
        start = t.replace(day=1)
    elif period == "trimestre":
        start = date(t.year, 3 * ((t.month - 1) // 3) + 1, 1)
    elif period == "annee":
        start = date(t.year, 1, 1)
    elif period == "12m":
        y, m = (t.year - 1, t.month + 1) if t.month < 12 else (t.year, 1)
        start = date(y, m, 1)
    else:
        return None, None
    return start.isoformat(), t.isoformat()


def previous_bounds(period: str, today: date | None = None) -> tuple[str | None, str | None]:
    """Période précédente de même durée, pour la comparaison des KPI."""
    s, e = period_bounds(period, today)
    if not s:
        return None, None
    ds, de = date.fromisoformat(s), date.fromisoformat(e)
    if period == "mois":
        ps = (ds - timedelta(days=1)).replace(day=1)
        return ps.isoformat(), (ps + (de - ds)).isoformat()
    if period == "trimestre":
        pm = ds.month - 3
        ps = date(ds.year - (pm <= 0), pm + 12 if pm <= 0 else pm, 1)
        return ps.isoformat(), (ps + (de - ds)).isoformat()
    ps = ds.replace(year=ds.year - 1)
    return ps.isoformat(), de.replace(year=de.year - 1).isoformat()


def margin(row) -> float | None:
    if row["resale_price"] is None or row["amount_ttc"] is None:
        return None
    return round(row["resale_price"] - (row["resale_fees"] or 0) - row["amount_ttc"], 2)


def month_range(start: str, end: str) -> list[str]:
    s, e = date.fromisoformat(start), date.fromisoformat(end)
    out, y, m = [], s.year, s.month
    while (y, m) <= (e.year, e.month):
        out.append(f"{y:04d}-{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def dashboard(conn, period: str) -> dict:
    start, end = period_bounds(period)
    if not start:
        r = conn.execute("SELECT MIN(date), MAX(date) FROM expenses WHERE status!='ignore' AND date IS NOT NULL").fetchone()
        start, end = (r[0] or date.today().isoformat()), (r[1] or date.today().isoformat())
        start = start[:8] + "01"
    where = "status!='ignore' AND date BETWEEN ? AND ?"

    def kpis(s, e):
        k = conn.execute(f"""SELECT COUNT(*) n, COALESCE(SUM(amount_ttc),0) ttc, COALESCE(SUM(amount_ht),0) ht,
                    COALESCE(SUM(vat),0) vat FROM expenses WHERE {where}""", (s, e)).fetchone()
        sold = conn.execute("""SELECT COALESCE(SUM(resale_price),0) ca, COALESCE(SUM(resale_price - COALESCE(resale_fees,0) - amount_ttc),0) marge,
                    COUNT(*) n FROM expenses WHERE status!='ignore' AND resale_price IS NOT NULL AND sold_at BETWEEN ? AND ?""", (s, e)).fetchone()
        return dict(n=k["n"], ttc=k["ttc"], ht=k["ht"], vat=k["vat"], ca=sold["ca"], marge=sold["marge"], vendus=sold["n"])

    cur = kpis(start, end)
    ps, pe = previous_bounds(period)
    prev = kpis(ps, pe) if ps else None

    months = month_range(start, end)
    spend = {r[0]: r[1] for r in conn.execute(
        f"SELECT substr(date,1,7) m, SUM(amount_ttc) FROM expenses WHERE {where} GROUP BY m", (start, end))}
    sales = {r[0]: (r[1], r[2]) for r in conn.execute(
        """SELECT substr(sold_at,1,7) m, SUM(resale_price), SUM(resale_price - COALESCE(resale_fees,0) - amount_ttc)
           FROM expenses WHERE status!='ignore' AND resale_price IS NOT NULL AND sold_at BETWEEN ? AND ? GROUP BY m""", (start, end))}
    vat = {r[0]: r[1] for r in conn.execute(
        f"SELECT substr(date,1,7) m, SUM(vat) FROM expenses WHERE {where} GROUP BY m", (start, end))}
    cum, cum_series = 0.0, []
    for m in months:
        cum += (sales.get(m, (0, 0))[1] or 0)
        cum_series.append(round(cum, 2))
    monthly = {
        "labels": months,
        "achats": [round(spend.get(m) or 0, 2) for m in months],
        "ventes": [round((sales.get(m) or (0, 0))[0] or 0, 2) for m in months],
        "tva": [round(vat.get(m) or 0, 2) for m in months],
        "marge_cumulee": cum_series,
    }
    cats = [dict(r) for r in conn.execute(
        f"""SELECT COALESCE(category,'Autre') category, SUM(amount_ttc) ttc, COUNT(*) n FROM expenses
            WHERE {where} GROUP BY category ORDER BY ttc DESC""", (start, end))]
    vendors = [dict(r) for r in conn.execute(
        f"""SELECT vendor, SUM(amount_ttc) ttc, COUNT(*) n FROM expenses WHERE {where}
            GROUP BY vendor ORDER BY ttc DESC LIMIT 6""", (start, end))]
    upcoming = [dict(r) for r in conn.execute(
        """SELECT id, event_name, event_date, quantity, amount_ttc, resale_price, sold_at, vendor FROM expenses
           WHERE status!='ignore' AND event_date >= ? ORDER BY event_date LIMIT 8""", (date.today().isoformat(),))]
    to_check = conn.execute("SELECT COUNT(*) FROM expenses WHERE status='a_valider'").fetchone()[0]
    stock = conn.execute(f"""SELECT COUNT(*), COALESCE(SUM(amount_ttc),0), COALESCE(SUM(quantity),0) FROM expenses WHERE {STOCK_WHERE}""",
                         (date.today().isoformat(),)).fetchone()
    return dict(start=start, end=end, kpi=cur, prev=prev, monthly=monthly, cats=cats, vendors=vendors,
                upcoming=upcoming, to_check=to_check, stock_n=stock[0], stock_val=stock[1], stock_billets=stock[2])


def vat_report(conn, year: int, by: str = "trimestre") -> list[dict]:
    """TVA déductible par période et par taux (aide à la déclaration CA3)."""
    key = "((CAST(substr(date,6,2) AS INTEGER)-1)/3)+1" if by == "trimestre" else "CAST(substr(date,6,2) AS INTEGER)"
    rows = conn.execute(f"""SELECT {key} p, COALESCE(vat_rate, -1) rate, SUM(amount_ht) ht, SUM(vat) vat, SUM(amount_ttc) ttc, COUNT(*) n
                            FROM expenses WHERE status!='ignore' AND substr(date,1,4)=? GROUP BY p, rate ORDER BY p, rate DESC""",
                        (str(year),)).fetchall()
    out: dict[int, dict] = {}
    for r in rows:
        d = out.setdefault(r["p"], {"periode": r["p"], "taux": [], "ht": 0, "vat": 0, "ttc": 0, "n": 0})
        d["taux"].append({"rate": None if r["rate"] == -1 else r["rate"], "ht": r["ht"] or 0, "vat": r["vat"] or 0,
                          "ttc": r["ttc"] or 0, "n": r["n"]})
        for k in ("ht", "vat", "ttc", "n"):
            d[k] += r[k] or 0
    return [out[k] for k in sorted(out)]


def journal_lines(rows) -> list[dict]:
    """Écritures du journal des achats (HA) : charge HT + TVA au débit, fournisseur TTC au crédit."""
    lines = []
    for r in rows:
        if r["amount_ttc"] is None:
            continue
        ttc = r["amount_ttc"]
        vat = r["vat"] or 0
        ht = r["amount_ht"] if r["amount_ht"] is not None else round(ttc - vat, 2)
        acc, lib = PCG.get(r["category"] or "Autre", PCG["Autre"])
        piece = r["invoice_number"] or f"D{r['id']}"
        label = f"{r['vendor'] or 'Fournisseur'}" + (f" - {r['event_name']}" if r["event_name"] else "")
        base = dict(id=r["id"], date=r["date"], journal="HA", piece=piece, libelle=label[:80])
        lines.append({**base, "compte": acc, "compte_lib": lib, "debit": round(ht, 2), "credit": 0.0})
        if vat:
            lines.append({**base, "compte": TVA_DEDUCTIBLE[0], "compte_lib": TVA_DEDUCTIBLE[1], "debit": round(vat, 2), "credit": 0.0})
        lines.append({**base, "compte": FOURNISSEURS[0], "compte_lib": FOURNISSEURS[1], "debit": 0.0, "credit": round(ttc, 2)})
    return lines
