"""Alertes Discord (webhook) : ventes, billets disponibles, billets invendus à J-30 / J-7, concert passé invendu.
Chaque alerte n'est envoyée qu'une fois (table alerts_sent). Les alertes d'un passage sont regroupées en un message."""
import json
import re
import urllib.request
from datetime import date

from . import crypto, db, extract

WEBHOOK_RE = re.compile(r"^https://(?:ptb\.|canary\.)?discord(?:app)?\.com/api/webhooks/\d+/[\w-]+$")


def webhook() -> str | None:
    v = db.get_setting("discord_webhook")
    if not v:
        return None
    try:
        return crypto.decrypt(v)
    except Exception:
        return None


def set_webhook(url: str | None):
    db.set_setting("discord_webhook", crypto.encrypt(url) if url else "")


def post(url: str, content: str) -> str | None:
    """Envoie un message. Renvoie None si OK, sinon l'erreur."""
    req = urllib.request.Request(url, data=json.dumps({"content": content, "allowed_mentions": {"parse": []}}).encode(),
                                 headers={"Content-Type": "application/json", "User-Agent": "compta-tickets (alertes, 1.0)"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return None if r.status in (200, 204) else f"HTTP {r.status}"
    except Exception as e:
        return str(e)[:200]


def _eur(v):
    return "?" if v is None else f"{v:,.2f}".replace(",", " ").replace(".", ",") + " €"


def _name(e):
    return extract.short_event(e["event_name"]) or e["email_subject"] or f"billet n°{e['id']}"


def pending(conn, today: str | None = None) -> list[tuple[str, str]]:
    """Liste (clé, ligne) des alertes pas encore envoyées."""
    today = today or date.today().isoformat()
    sent = {r[0] for r in conn.execute("SELECT key FROM alerts_sent")}
    out = []
    for s in conn.execute("SELECT s.*, e.event_name e_name FROM sales s LEFT JOIN expenses e ON e.id=s.expense_id ORDER BY s.id"):
        k = f"sale:{s['id']}"
        if k in sent:
            continue
        what = f"💰 **Vendu** : {s['event_name'] or s['e_name'] or '?'}, {s['quantity'] or '?'} billet(s), {_eur(s['total'])}"
        what += f" sur {s['platform']}" if s["platform"] else ""
        if not s["expense_id"]:
            what += " ⚠️ pas rattaché à un billet, à lier dans Billets > Ventes"
        out.append((k, what))
    tickets = conn.execute("""SELECT * FROM expenses WHERE category='Billetterie' AND status!='ignore'
                              ORDER BY COALESCE(event_date,'9999')""").fetchall()
    for e in tickets:
        if e["tickets_ready"] and f"ready:{e['id']}" not in sent:
            out.append((f"ready:{e['id']}", f"🎟️ **Billets disponibles** : {_name(e)} ({e['quantity'] or '?'} billet(s))"))
        if e["resale_price"] is not None or not e["event_date"]:
            continue
        try:
            days = (date.fromisoformat(e["event_date"][:10]) - date.fromisoformat(today)).days
        except ValueError:
            continue
        label = f"{_name(e)} le {e['event_date'][8:10]}/{e['event_date'][5:7]}"
        if days < 0:
            k, txt = f"past:{e['id']}", f"❌ **Passé et invendu** : {label}, coût {_eur(e['amount_ttc'])}"
        elif days <= 7:
            k, txt = f"j7:{e['id']}", f"🔴 **J-{days} invendu** : {label}, {e['quantity'] or '?'} billet(s)"
        elif days <= 30:
            k, txt = f"j30:{e['id']}", f"🟠 **J-{days} invendu** : {label}, {e['quantity'] or '?'} billet(s)"
        else:
            continue
        if k not in sent:
            out.append((k, txt))
    return out


def _chunks(lines, limit=1900):
    cur = ""
    for ln in lines:
        if cur and len(cur) + len(ln) + 1 > limit:
            yield cur
            cur = ""
        cur += ("\n" if cur else "") + ln
    if cur:
        yield cur


def run(today: str | None = None) -> dict:
    """Envoie les alertes en attente. Sans webhook, ne fait rien."""
    url = webhook()
    if not url:
        return {"sent": 0}
    with db.get() as conn:
        items = pending(conn, today)
        if not items:
            return {"sent": 0}
        done = []
        for chunk in _chunks([t for _, t in items]):
            err = post(url, chunk)
            if err:
                db.set_setting("alerts_error", err)
                break
            done += [k for k, t in items if t in chunk.split("\n")]
        else:
            db.set_setting("alerts_error", "")
        conn.executemany("INSERT OR IGNORE INTO alerts_sent(key) VALUES (?)", [(k,) for k in done])
    return {"sent": len(done)}
