"""Ventes Seatiks lues par l'API vendeur (https://api.seatiks.com, clé « Settings → Developers », portée sales:read).
Chaque vente est enregistrée dans la table sales et rattachée au billet acheté, comme une vente lue dans un e-mail."""
import json
import urllib.error
import urllib.parse
import urllib.request

from . import crypto, db, fx, sales

API = "https://api.seatiks.com"
PLATFORM = "Seatiks"
MAX_PAGES = 3  # 600 ventes les plus récentes à chaque relève


def key() -> str | None:
    v = db.get_setting("seatiks_key")
    if not v:
        return None
    try:
        return crypto.decrypt(v)
    except Exception:
        return None


def set_key(k: str | None):
    db.set_setting("seatiks_key", crypto.encrypt(k) if k else "")


def _get(path: str, k: str, params: dict | None = None) -> dict:
    url = API + path + ("?" + urllib.parse.urlencode(params) if params else "")
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {k}", "Accept": "application/json",
                                               "User-Agent": "compta-tickets/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try:
            err = json.loads(e.read().decode()).get("error") or {}
            msg = f"{e.code} {err.get('code', '')} {err.get('message', '')}".strip()
        except Exception:
            msg = f"HTTP {e.code}"
        raise RuntimeError(msg) from None


def test(k: str) -> str:
    """Vérifie la clé. Renvoie une description (mode, droits) ou lève une erreur."""
    me = _get("/v1/me", k)
    scopes = me.get("scopes") or []
    if "sales:read" not in scopes:
        raise RuntimeError("la clé n'a pas le droit sales:read (lecture des ventes)")
    return f"clé {me.get('mode', '?')}, droits : {', '.join(scopes)}"


def to_record(s: dict) -> dict:
    ev = s.get("event") or {}
    pay = s.get("payout") or {}
    cur = (pay.get("currency") or ev.get("currency") or "EUR").upper()
    total, each = pay.get("total_amount"), pay.get("unit_amount")
    sold_at = (s.get("created_at") or "")[:10] or None
    rec = {"platform": PLATFORM, "order": s.get("short_id") or s.get("id"), "event_name": ev.get("name"),
           "event_date": (ev.get("start_date") or "")[:10] or None,
           "venue": ", ".join(x for x in (ev.get("venue"), ev.get("city")) if x) or None,
           "quantity": s.get("quantity"), "price_each": each, "total": total, "currency": cur, "sold_at": sold_at,
           "seats": [{k: v for k, v in (("bloc", s.get("section")), ("rang", s.get("row")),
                                        ("place", s.get("first_seat"))) if v}] if (s.get("section") or s.get("row")) else [],
           "marketplace": s.get("marketplace"), "status": s.get("status"),
           "cancelled": bool(s.get("cancelled_at")) or (s.get("status") or "").lower().startswith("cancel")}
    if cur != "EUR" and total is not None:
        rate, _exact = fx.rate_to_eur(cur, sold_at)
        if rate:
            rec["total_orig"], rec["total"] = total, round(total * rate, 2)
            rec["price_each"] = round(each * rate, 2) if each is not None else None
    return rec


def store(conn, s: dict) -> str:
    """Enregistre ou met à jour une vente de l'API. Renvoie « new », « updated », « cancelled » ou « same »."""
    rec = to_record(s)
    mid = f"seatiks:{s['id']}"
    row = conn.execute("SELECT * FROM sales WHERE message_id=?", (mid,)).fetchone()
    if row is None and rec["order"]:  # déjà lue dans un e-mail Seatiks
        row = conn.execute("SELECT * FROM sales WHERE order_no=? AND platform=?", (rec["order"], PLATFORM)).fetchone()
    if rec["cancelled"]:
        if row:
            sales.delete(conn, row["id"])
            return "cancelled"
        return "same"
    subject = f"Vente {rec['marketplace'] or 'Seatiks'} n° {rec['order']}"
    vals = (PLATFORM, rec["order"], rec["event_name"], rec["event_date"], rec["venue"], rec["quantity"],
            json.dumps(rec["seats"], ensure_ascii=False) if rec["seats"] else None, rec["price_each"], rec["total"],
            rec["currency"], rec.get("total_orig"), rec["sold_at"], subject)
    if row:
        if (row["total"], row["quantity"]) == (rec["total"], rec["quantity"]):
            return "same"
        conn.execute("""UPDATE sales SET platform=?, order_no=?, event_name=?, event_date=?, venue=?, quantity=?, seats=?,
                        price_each=?, total=?, currency=?, total_orig=?, sold_at=?, email_subject=? WHERE id=?""", vals + (row["id"],))
        if row["expense_id"]:
            sales.refresh_expense(conn, row["expense_id"])
        return "updated"
    exp = sales.find_expense(conn, rec)
    conn.execute("""INSERT INTO sales (account_id, message_id, platform, order_no, event_name, event_date, venue, quantity, seats,
                    price_each, total, currency, total_orig, sold_at, email_subject, expense_id)
                    VALUES (0,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (mid,) + vals + (exp["id"] if exp else None,))
    if exp:
        sales.refresh_expense(conn, exp["id"])
    return "new"


def sync() -> dict:
    """Relève les ventes Seatiks récentes. Sans clé, ne fait rien."""
    k = key()
    if not k:
        return {}
    stats = {"new": 0, "updated": 0, "cancelled": 0, "same": 0}
    try:
        cursor = None
        with db.get() as conn:
            for _ in range(MAX_PAGES):
                params = {"limit": 200}
                if cursor:
                    params["cursor"] = cursor
                page = _get("/v1/sales", k, params)
                for s in page.get("data") or []:
                    if s.get("mode") == "test":
                        stats["test"] = stats.get("test", 0) + 1  # vente fictive du bac à sable : jamais en compta
                        continue
                    stats[store(conn, s)] += 1
                conn.commit()
                cursor = page.get("next_cursor")
                if not page.get("has_more") or not cursor:
                    break
        msg = f"OK : {stats['new']} nouvelle(s), {stats['updated']} mise(s) à jour, {stats['cancelled']} annulée(s)"
        if stats.get("test"):
            msg += f" ; {stats['test']} vente(s) de test ignorée(s) (clé stk_test_)"
        db.set_setting("seatiks_status", msg)
    except Exception as e:
        db.set_setting("seatiks_status", f"erreur : {str(e)[:200]}")
        stats["error"] = str(e)
    db.set_setting("seatiks_last", __import__("datetime").datetime.now().strftime("%Y-%m-%d %H:%M"))
    return stats
