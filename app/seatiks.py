"""Ventes Seatiks lues par l'API vendeur (https://api.seatiks.com, clé « Settings → Developers », portée sales:read).
Chaque vente est enregistrée dans la table sales et rattachée au billet acheté, comme une vente lue dans un e-mail."""
import json
import urllib.error
import urllib.parse
import urllib.request
import uuid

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


class SeatiksError(RuntimeError):
    pass


def _multipart(files: list[tuple[str, bytes, str]]) -> tuple[bytes, str]:
    boundary = "----compta" + uuid.uuid4().hex
    out = b""
    for name, data, ctype in files:
        safe = name.replace('"', "_")
        out += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"files\"; filename=\"{safe}\"\r\n"
                f"Content-Type: {ctype}\r\n\r\n").encode() + data + b"\r\n"
    out += f"--{boundary}--\r\n".encode()
    return out, f"multipart/form-data; boundary={boundary}"


def _req(method: str, path: str, k: str | None = None, params: dict | None = None, body: dict | None = None,
         files: list | None = None) -> dict:
    k = k or key()
    if not k:
        raise SeatiksError("aucune clé Seatiks enregistrée (Réglages › Seatiks)")
    url = API + path + ("?" + urllib.parse.urlencode({a: b for a, b in params.items() if b not in (None, "")}) if params else "")
    headers = {"Authorization": f"Bearer {k}", "Accept": "application/json", "User-Agent": "compta-tickets/1.0"}
    data = None
    if files:
        data, headers["Content-Type"] = _multipart(files)
    elif body is not None:
        data, headers["Content-Type"] = json.dumps(body).encode(), "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            raw = r.read().decode()
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as e:
        try:
            err = json.loads(e.read().decode()).get("error") or {}
            msg = f"{e.code} {err.get('code', '')} {err.get('message', '')}".strip()
        except Exception:
            msg = f"HTTP {e.code}"
        raise SeatiksError(msg) from None


def _get(path: str, k: str | None = None, params: dict | None = None) -> dict:
    return _req("GET", path, k, params)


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


# ---------- Événements, annonces, livraison ----------

def search_events(q: str, date_from: str | None = None, date_to: str | None = None) -> list[dict]:
    return _get("/v1/events", params={"q": q[:100], "date_from": date_from, "date_to": date_to, "limit": 50}).get("data") or []


def event(event_id: str) -> dict:
    return _get(f"/v1/events/{urllib.parse.quote(event_id)}")


_platforms_cache: dict = {}


def platforms() -> list[dict]:
    if not _platforms_cache.get("data"):
        _platforms_cache["data"] = _get("/v1/platforms").get("data") or []
    return _platforms_cache["data"]


def listings() -> list[dict]:
    out, cursor = [], None
    for _ in range(5):
        page = _get("/v1/listings", params={"limit": 200, "cursor": cursor})
        out += page.get("data") or []
        cursor = page.get("next_cursor")
        if not page.get("has_more") or not cursor:
            break
    return out


def listing(lid: str) -> dict:
    return _get(f"/v1/listings/{urllib.parse.quote(lid)}")


NOTE_PREFIX = "compta#"


def expense_of(lst: dict) -> int | None:
    """Billet de la compta lié à une annonce (noté dans la note interne de l'annonce, invisible des acheteurs)."""
    note = lst.get("internal_note") or ""
    if note.startswith(NOTE_PREFIX):
        try:
            return int(note[len(NOTE_PREFIX):].split()[0])
        except ValueError:
            return None
    return None


def create_listing(expense_id: int, item: dict) -> dict:
    """Crée une annonce. item : champs de ListingCreate. Renvoie le résultat Seatiks pour cette annonce."""
    item = {a: b for a, b in item.items() if b not in (None, "", [])}
    item["internal_note"] = f"{NOTE_PREFIX}{expense_id}"
    item.setdefault("idempotency_key", f"compta-{expense_id}-{uuid.uuid4().hex[:10]}")
    res = _req("POST", "/v1/listings", body={"listings": [item]})
    r = (res.get("data") or [{}])[0]
    if r.get("status") == "error":
        err = r.get("error") or {}
        hint = ""
        if err.get("code") == "rejected":
            hint = " (tant que ton compte a moins de 5 ventes, Seatiks exige une preuve d'achat : crée cette annonce depuis le site Seatiks)"
        raise SeatiksError(f"{err.get('code', '')} {err.get('message', '')}{hint}".strip())
    return r


def update_listing(lid: str, changes: dict) -> dict:
    changes = {a: b for a, b in changes.items() if b is not None}
    if {"quantity", "first_seat", "section", "row"} & set(changes):
        changes["expected_inventory_version"] = listing(lid).get("inventory_version")
    return _req("PATCH", f"/v1/listings/{urllib.parse.quote(lid)}", body=changes)


def publish(lid: str, on: bool) -> dict:
    return _req("POST", f"/v1/listings/{urllib.parse.quote(lid)}/{'publish' if on else 'unpublish'}")


def delete_listing(lid: str) -> dict:
    return _req("DELETE", f"/v1/listings/{urllib.parse.quote(lid)}")


def sale(sid: str) -> dict:
    return _get(f"/v1/sales/{urllib.parse.quote(sid)}")


def delivery(sid: str) -> dict:
    return _get(f"/v1/sales/{urllib.parse.quote(sid)}/delivery")


def deliver_files(sid: str, files: list[tuple[str, bytes, str]]) -> dict:
    return _req("POST", f"/v1/sales/{urllib.parse.quote(sid)}/delivery/files", files=files)


def deliver_links(sid: str, links: list) -> dict:
    return _req("POST", f"/v1/sales/{urllib.parse.quote(sid)}/delivery/links", body={"links": links})


def deliver_transfer(sid: str, proof: tuple[str, bytes, str], source: str | None) -> dict:
    return _req("POST", f"/v1/sales/{urllib.parse.quote(sid)}/delivery/transfer", params={"transfer_source": source}, files=[proof])
