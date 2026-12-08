"""Ventes de billets lues dans les e-mails des plateformes (viagogo, StubHub, Seatiks…) et rattachées
au billet acheté correspondant."""
import json
import re
import unicodedata
from datetime import date

from . import extract, seats as seats_mod

STOP = {"the", "and", "les", "des", "une", "vs", "contre", "tour", "live", "concert", "presents", "stadium", "stade",
        "park", "arena", "paris", "london", "londres", "world", "tournee", "with", "avec", "pour"}


def _tokens(s: str) -> set[str]:
    s = unicodedata.normalize("NFKD", (s or "").lower())
    s = "".join(c for c in s if not unicodedata.combining(c))
    return {w for w in re.findall(r"[a-z0-9]{3,}", s) if w not in STOP}


def _days(a, b):
    try:
        return abs((date.fromisoformat(a[:10]) - date.fromisoformat(b[:10])).days)
    except (TypeError, ValueError):
        return None


def _blocs(seats) -> set[str]:
    return {str(s.get("bloc")).upper() for s in (seats or []) if s.get("bloc")}


def score(sale: dict, exp) -> int:
    """Plus c'est haut, plus la vente correspond au billet. 0 = aucun lien plausible."""
    sc = 0
    d = _days(sale.get("event_date"), exp["event_date"])
    if d == 0:
        sc += 4
    elif d == 1:
        sc += 2
    elif d is not None and d > 1:
        return 0  # date d'événement différente : pas le même billet
    common = _tokens(sale.get("event_name") or "") & _tokens((exp["event_name"] or "") + " " + (exp["email_subject"] or ""))
    sc += 2 * min(len(common), 3)
    b = _blocs(sale.get("seats")) & _blocs(seats_mod.loads(exp["seats"]))
    if b:
        sc += 3
    if not common and d is None:
        return 0
    return sc if sc >= 4 else 0


def sold_qty(conn, expense_id: int) -> int:
    return conn.execute("SELECT COALESCE(SUM(quantity),0) FROM sales WHERE expense_id=?", (expense_id,)).fetchone()[0]


def find_expense(conn, sale: dict):
    rows = conn.execute("SELECT * FROM expenses WHERE category='Billetterie' AND status!='ignore'").fetchall()
    best, best_sc = None, 0
    for e in rows:
        sc = score(sale, e)
        if not sc:
            continue
        if e["quantity"] and sold_qty(conn, e["id"]) >= e["quantity"]:
            sc -= 3  # déjà tout vendu : on préfère un autre billet du même événement
        if sc > best_sc:
            best, best_sc = e, sc
    return best if best_sc >= 4 else None


def refresh_expense(conn, expense_id: int):
    """Recalcule la revente d'un billet à partir des ventes qui lui sont rattachées."""
    rows = conn.execute("SELECT * FROM sales WHERE expense_id=? ORDER BY sold_at", (expense_id,)).fetchall()
    if not rows:
        conn.execute("UPDATE expenses SET resale_price=NULL, resale_platform=NULL, sold_at=NULL WHERE id=?", (expense_id,))
        return
    total = round(sum(r["total"] or 0 for r in rows), 2)
    platforms = ", ".join(dict.fromkeys(r["platform"] for r in rows if r["platform"]))
    conn.execute("UPDATE expenses SET resale_price=?, resale_platform=?, sold_at=? WHERE id=?",
                 (total, platforms or None, rows[-1]["sold_at"], expense_id))


def record(conn, account_id: int, m: dict) -> int | None:
    """Enregistre la vente décrite par un e-mail et la rattache au billet. Renvoie l'id de la vente."""
    s = extract.extract_sale(m["body"], m["subject"], m["from"], m["date"])
    if s["total"] is None and not s["event_name"]:
        return None
    if s["order"]:
        dup = conn.execute("SELECT id FROM sales WHERE order_no=? AND platform IS ? AND message_id!=?",
                           (s["order"], s["platform"], m["message_id"])).fetchone()
        if dup:
            return dup["id"]  # même vente (e-mail transféré, rappel…)
    exp = find_expense(conn, s)
    conn.execute(
        """INSERT OR IGNORE INTO sales (account_id, message_id, platform, order_no, event_name, event_date, venue, quantity,
           seats, price_each, total, currency, total_orig, sold_at, email_subject, expense_id)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (account_id, m["message_id"], s["platform"], s["order"], s["event_name"], s["event_date"], s["venue"], s["quantity"],
         json.dumps(s["seats"], ensure_ascii=False) if s["seats"] else None, s["price_each"], s["total"], s["currency"],
         s.get("total_orig"), s["sold_at"], m["subject"], exp["id"] if exp else None))
    sid = conn.execute("SELECT id FROM sales WHERE account_id=? AND message_id=?", (account_id, m["message_id"])).fetchone()["id"]
    if exp:
        refresh_expense(conn, exp["id"])
    return sid


def link(conn, sale_id: int, expense_id: int | None):
    old = conn.execute("SELECT expense_id FROM sales WHERE id=?", (sale_id,)).fetchone()
    conn.execute("UPDATE sales SET expense_id=? WHERE id=?", (expense_id, sale_id))
    for eid in {old["expense_id"] if old else None, expense_id} - {None}:
        refresh_expense(conn, eid)


def delete(conn, sale_id: int):
    link(conn, sale_id, None)
    conn.execute("DELETE FROM sales WHERE id=?", (sale_id,))


def mark_ready(conn, m: dict) -> int | None:
    """« Vos billets sont disponibles » : marque le billet correspondant. Renvoie son id, ou None si aucun."""
    text = (m["subject"] or "") + "\n" + (m["body"] or "")
    rows = conn.execute("SELECT * FROM expenses WHERE category='Billetterie' AND status!='ignore'").fetchall()
    for e in rows:  # n° de commande cité dans l'e-mail : lien sûr
        if e["invoice_number"] and len(e["invoice_number"]) >= 5 and e["invoice_number"] in text:
            conn.execute("UPDATE expenses SET tickets_ready=COALESCE(tickets_ready, ?) WHERE id=?", ((m["date"] or "")[:10], e["id"]))
            return e["id"]
    ev = extract.extract(m["body"], m["subject"], m["from"], m["date"]) if m["body"] else {}
    probe = {"event_name": ev.get("event_name") or m["subject"], "event_date": ev.get("event_date"), "seats": ev.get("seats")}
    best, best_sc = None, 0
    for e in rows:
        sc = score(probe, e)
        if sc > best_sc:
            best, best_sc = e, sc
    if best and best_sc >= 6:
        conn.execute("UPDATE expenses SET tickets_ready=COALESCE(tickets_ready, ?) WHERE id=?", ((m["date"] or "")[:10], best["id"]))
        return best["id"]
    return None
