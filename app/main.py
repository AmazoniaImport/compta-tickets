import csv
import hashlib
import io
import json
import os
import secrets
import threading
import time
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from urllib.parse import quote, urlencode

import re
from html import escape as html_escape
from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from . import alerts, compta, seatiks, config, crypto, db, extract, imap_sync, sales, seats as seats_mod

BASE = Path(__file__).parent
PRESETS = {
    "gmail": ("Gmail", "imap.gmail.com", 993),
    "fastmail": ("Fastmail", "imap.fastmail.com", 993),
    "mailcow": ("mailcow", "", 993),
    "autre": ("Autre", "", 993),
}
STATUS_LABELS = {"a_valider": "À valider", "valide": "Validé"}


@asynccontextmanager
async def lifespan(app):
    startup()
    yield


app = FastAPI(title="Compta tickets", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(BASE / "static")), name="static")
templates = Jinja2Templates(directory=str(BASE / "templates"))


def fmt_eur(v, decimals=2):
    if v is None:
        return ""
    s = f"{abs(v):,.{decimals}f}".replace(",", " ").replace(".", ",")
    return ("−" if v < 0 else "") + s + " €"


def fmt_date(v):
    if not v:
        return ""
    try:
        d = date.fromisoformat(v[:10])
    except ValueError:
        return v
    mois = ["janv.", "févr.", "mars", "avr.", "mai", "juin", "juil.", "août", "sept.", "oct.", "nov.", "déc."]
    return f"{d.day} {mois[d.month - 1]} {d.year}"


templates.env.filters["eur"] = fmt_eur
templates.env.filters["eur0"] = lambda v: fmt_eur(v, 0)
templates.env.filters["fdate"] = fmt_date
templates.env.globals["STATUS_LABELS"] = STATUS_LABELS
def _orig(e):
    try:
        if not e["amount_orig"] or (e["currency"] or "EUR") == "EUR":
            return ""
    except (KeyError, IndexError):
        return ""
    sym = {"GBP": "£", "USD": "$", "CHF": "CHF"}.get(e["currency"], e["currency"])
    rate = abs(e["fx_rate"] or 0)
    txt = f"{e['amount_orig']:,.2f}".replace(",", " ").replace(".", ",") + f" {sym}"
    if rate:
        txt += f" · taux {rate:.4f}".replace(".", ",") + ("" if (e["fx_rate"] or 0) > 0 else " (approx.)")
    return txt


templates.env.filters["orig"] = _orig
templates.env.filters["event"] = extract.short_event


def _addr(v):
    from email.utils import getaddresses
    out = [a for _, a in getaddresses([v or ""]) if a]
    return ", ".join(out) if out else (v or "")


templates.env.filters["addr"] = _addr


def _master(account_id):
    """Boîte mail principale (IMAP) qui a reçu le billet."""
    if not account_id:
        return ""
    with db.get() as c:
        r = c.execute("SELECT username, label FROM accounts WHERE id=?", (account_id,)).fetchone()
    return (r["username"] or r["label"] or "") if r else ""


templates.env.globals["master"] = _master
templates.env.filters["seats"] = seats_mod.loads
templates.env.filters["seat_label"] = seats_mod.label

OPEN_PATHS = {"/login", "/health", "/manifest.webmanifest", "/sw.js", "/offline"}


@app.middleware("http")
async def auth(request: Request, call_next):
    p = request.url.path
    if p not in OPEN_PATHS and not p.startswith("/static/") and not request.session.get("ok"):
        return RedirectResponse("/login", status_code=303)
    return await call_next(request)


# Ajouté après le middleware d'authentification pour l'envelopper (la session doit être lue avant).
app.add_middleware(SessionMiddleware, secret_key=config.SECRET_KEY or secrets.token_hex(32),
                   https_only=os.environ.get("COOKIE_SECURE", "1") == "1",
                   max_age=60 * 60 * 24 * 30, same_site="lax")

_sync_lock = threading.Lock()


def _background(fn, *args):
    def run():
        with _sync_lock:
            try:
                fn(*args)
            except Exception as e:
                print(f"[sync] {e}")
            _alerts()
    threading.Thread(target=run, daemon=True).start()


def _alerts():
    try:
        seatiks.sync()
    except Exception as e:
        print(f"[seatiks] {e}")
    try:
        alerts.run()
    except Exception as e:
        print(f"[alertes] {e}")


def startup():
    db.init()
    if config.SYNC_INTERVAL_MIN > 0:
        def loop():
            while True:
                time.sleep(config.SYNC_INTERVAL_MIN * 60)
                with _sync_lock:
                    try:
                        imap_sync.sync_all()
                    except Exception as e:
                        print(f"[sync] {e}")
                    _alerts()
        threading.Thread(target=loop, daemon=True).start()


def render(request: Request, name: str, ctx: dict | None = None, status_code: int = 200):
    ctx = dict(ctx or {})
    ctx.setdefault("nav", name.split(".")[0])
    ctx.setdefault("use_claude", config.USE_CLAUDE)
    if request.session.get("ok"):
        with db.get() as c:
            ctx.setdefault("to_check_count", c.execute("SELECT COUNT(*) FROM expenses WHERE status='a_valider'").fetchone()[0])
    return templates.TemplateResponse(request, name, ctx, status_code=status_code)


# ---------- Authentification ----------

def _hash_pw(pw: str, salt: bytes | None = None) -> str:
    salt = salt or os.urandom(16)
    h = hashlib.scrypt(pw.encode(), salt=salt, n=2 ** 14, r=8, p=1)
    return salt.hex() + ":" + h.hex()


def _check_pw(pw: str) -> bool:
    stored = db.get_setting("password_hash")
    if stored:
        salt, h = stored.split(":")
        return secrets.compare_digest(_hash_pw(pw, bytes.fromhex(salt)).split(":")[1], h)
    return bool(config.APP_PASSWORD) and secrets.compare_digest(pw, config.APP_PASSWORD)


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/login", response_class=HTMLResponse)
def login_form(request: Request):
    return render(request, "login.html", {"error": None})


@app.post("/login")
def login(request: Request, password: str = Form(...)):
    if _check_pw(password):
        request.session["ok"] = True
        return RedirectResponse("/", status_code=303)
    time.sleep(1)
    return render(request, "login.html", {"error": "Mot de passe incorrect"}, status_code=401)


@app.get("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


# ---------- PWA ----------

@app.get("/manifest.webmanifest")
def manifest():
    data = {
        "name": "Compta tickets", "short_name": "Compta", "lang": "fr", "start_url": "/", "scope": "/",
        "display": "standalone", "background_color": "#0f1115", "theme_color": "#0f1115",
        "description": "Dépenses, billets et TVA importés automatiquement depuis tes e-mails",
        "icons": [
            {"src": "/static/icons/icon-192.png", "sizes": "192x192", "type": "image/png"},
            {"src": "/static/icons/icon-512.png", "sizes": "512x512", "type": "image/png"},
            {"src": "/static/icons/icon-maskable-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
        ],
        "shortcuts": [
            {"name": "Ajouter un ticket", "url": "/nouvelle"},
            {"name": "À valider", "url": "/depenses?status=a_valider"},
        ],
    }
    return Response(json.dumps(data), media_type="application/manifest+json")


@app.get("/sw.js")
def service_worker():
    return FileResponse(BASE / "static" / "sw.js", media_type="application/javascript",
                        headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"})


@app.get("/offline", response_class=HTMLResponse)
def offline(request: Request):
    return render(request, "offline.html", {"nav": ""})


# ---------- Tableau de bord ----------

@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request, periode: str = "12m"):
    if periode not in compta.PERIODS:
        periode = "12m"
    with db.get() as c:
        d = compta.dashboard(c, periode)
        accounts = c.execute("SELECT label, last_sync, last_error FROM accounts").fetchall()
    return render(request, "dashboard.html", dict(d=d, periode=periode, periods=compta.PERIODS,
                                                  chart_json=json.dumps(d["monthly"]), accounts=accounts))


# ---------- Dépenses ----------

def _filters(month, status, category, q, start=None, end=None):
    where, args = [], []
    if month:
        where.append("substr(date,1,7)=?"); args.append(month)
    if start:
        where.append("date>=?"); args.append(start)
    if end:
        where.append("date<=?"); args.append(end)
    if status:
        where.append("status=?"); args.append(status)
    if category:
        where.append("category=?"); args.append(category)
    if q:
        where.append("(vendor LIKE ? OR email_subject LIKE ? OR email_to LIKE ? OR invoice_number LIKE ? OR event_name LIKE ?)")
        args += [f"%{q}%"] * 5
    return (" WHERE " + " AND ".join(where)) if where else "", args


@app.get("/depenses", response_class=HTMLResponse)
def expenses(request: Request, month: str | None = None, status: str | None = None,
             category: str | None = None, q: str | None = None):
    w, a = _filters(month, status, category, q)
    with db.get() as c:
        rows = c.execute(f"SELECT * FROM expenses{w} ORDER BY date DESC, id DESC LIMIT 1000", a).fetchall()
        totals = c.execute(f"SELECT COUNT(*) n, SUM(amount_ttc) ttc, SUM(amount_ht) ht, SUM(vat) vat FROM expenses{w}"
                           + (" AND" if w else " WHERE") + " status!='ignore'", a).fetchone()
        months = [r[0] for r in c.execute("SELECT DISTINCT substr(date,1,7) FROM expenses WHERE date IS NOT NULL ORDER BY 1 DESC")]
    f = dict(month=month or "", status=status or "", category=category or "", q=q or "")
    return render(request, "expenses.html", dict(rows=rows, totals=totals, months=months, f=f,
                                                 qs=urlencode({k: v for k, v in f.items() if v}),
                                                 categories=config.CATEGORIES))


@app.get("/depense/{eid}", response_class=HTMLResponse)
def expense_form(request: Request, eid: int):
    with db.get() as c:
        e = c.execute("SELECT * FROM expenses WHERE id=?", (eid,)).fetchone()
    if not e:
        return RedirectResponse("/depenses", status_code=303)
    acc = compta.PCG.get(e["category"] or "Autre", compta.PCG["Autre"])
    return render(request, "expense.html", dict(e=e, categories=config.CATEGORIES, pcg=acc,
                                                marge=compta.margin(e), nav="expenses"))


def _num(v: str):
    v = (v or "").strip()
    return extract.parse_amount(v) if v else None


def _seats_from_form(form) -> str | None:
    cols = {k: form.getlist(f"seat_{k}") for k in seats_mod.FIELDS}
    n = max((len(v) for v in cols.values()), default=0)
    out = []
    for i in range(n):
        seat = {k: (cols[k][i].strip() if i < len(cols[k]) and cols[k][i].strip() else None) for k in seats_mod.FIELDS}
        if any(seat.values()):
            out.append(seat)
    return json.dumps(out, ensure_ascii=False) if out else None


@app.post("/depense/{eid}")
async def expense_save_route(request: Request, eid: int):
    form = await request.form()
    resp = expense_save(eid, **{k: form.get(k, "") for k in (
        "vendor", "amount_ttc", "amount_ht", "vat", "vat_rate", "invoice_number", "payment_method", "notes",
        "event_name", "event_date", "quantity", "resale_price", "resale_fees", "resale_platform", "sold_at", "next")},
        date_=form.get("date", ""), category=form.get("category", "Autre"), status=form.get("status", "valide"))
    if "seat_place" in form or "seat_categorie" in form:
        with db.get() as c:
            c.execute("UPDATE expenses SET seats=? WHERE id=?", (_seats_from_form(form), eid))
    return resp


def expense_save(eid: int, date_: str = "", vendor: str = "", amount_ttc: str = "",
                 amount_ht: str = "", vat: str = "", vat_rate: str = "", category: str = "Autre",
                 invoice_number: str = "", payment_method: str = "", notes: str = "",
                 event_name: str = "", event_date: str = "", quantity: str = "",
                 resale_price: str = "", resale_fees: str = "", resale_platform: str = "",
                 sold_at: str = "", status: str = "valide", next: str = ""):
    with db.get() as c:
        c.execute("""UPDATE expenses SET date=?, vendor=?, amount_ttc=?, amount_ht=?, vat=?, vat_rate=?, category=?,
                     invoice_number=?, payment_method=?, notes=?, event_name=?, event_date=?, quantity=?,
                     resale_price=?, resale_fees=?, resale_platform=?, sold_at=?, status=? WHERE id=?""",
                  (date_ or None, vendor, _num(amount_ttc), _num(amount_ht), _num(vat), _num(vat_rate), category,
                   invoice_number, payment_method, notes, event_name or None, event_date or None,
                   int(quantity) if quantity.strip().isdigit() else None,
                   _num(resale_price), _num(resale_fees), resale_platform or None,
                   sold_at or (date.today().isoformat() if _num(resale_price) is not None else None),
                   status, eid))
        nxt = c.execute("SELECT id FROM expenses WHERE status='a_valider' AND id!=? ORDER BY date DESC LIMIT 1", (eid,)).fetchone()
    if next == "suivante" and nxt:
        return RedirectResponse(f"/depense/{nxt[0]}", status_code=303)
    return RedirectResponse(next if next.startswith("/") else "/depenses", status_code=303)


@app.post("/depense/{eid}/relire")
def expense_reread(eid: int):
    imap_sync.reextract([eid])
    return RedirectResponse(f"/depense/{eid}", status_code=303)


@app.post("/billets/relire")
def tickets_reread(tous: str = Form("")):
    with db.get() as c:
        ids = [r[0] for r in c.execute(
            "SELECT id FROM expenses WHERE status!='ignore' AND category='Billetterie' AND account_id IS NOT NULL"
            + ("" if tous else " AND (seats IS NULL OR seats='[]')"))]
    if ids:
        db.set_setting("last_reextract", f"Relecture de {len(ids)} billet(s) en cours…")
        _background(imap_sync.reextract, ids)
    return RedirectResponse("/billets", status_code=303)


@app.post("/depense/{eid}/ignorer")
def expense_ignore(eid: int):
    db.delete_expenses([eid])
    return RedirectResponse("/depenses?status=a_valider", status_code=303)


MAIL_CSP = "default-src 'none'; img-src https: data: cid:; style-src 'unsafe-inline'; font-src https: data:"


@app.get("/depense/{eid}/mail", response_class=HTMLResponse)
def expense_mail(request: Request, eid: int):
    with db.get() as c:
        e = c.execute("SELECT * FROM expenses WHERE id=?", (eid,)).fetchone()
    if not e:
        return RedirectResponse("/depenses", status_code=303)
    raw, err = imap_sync.fetch_original(eid)
    view = imap_sync.message_view(raw) if raw else None
    srcdoc = None
    if view:
        body = view["html"] or ("<pre style='white-space:pre-wrap;font:14px system-ui'>" + html_escape(view["text"]) + "</pre>")
        srcdoc = f'<meta http-equiv="Content-Security-Policy" content="{MAIL_CSP}"><base target="_blank">' + body
    return render(request, "mail.html", {"nav": "tickets", "e": e, "view": view, "error": err, "srcdoc": srcdoc})


@app.get("/depense/{eid}/mail/piece/{idx}")
def expense_mail_attachment(eid: int, idx: int):
    raw, err = imap_sync.fetch_original(eid)
    att = imap_sync.attachment_by_index(raw, idx) if raw else None
    if not att:
        return Response("Pièce introuvable", status_code=404)
    name, ctype, data = att
    safe = re.sub(r'[^\w.\- ]', "_", name)
    return Response(data, media_type=ctype if ctype in ("application/pdf", "image/png", "image/jpeg", "image/gif") else "application/octet-stream",
                    headers={"Content-Disposition": f'inline; filename="{safe}"', "Content-Security-Policy": "sandbox"})


@app.post("/depenses/valider")
async def expenses_bulk(request: Request):
    form = await request.form()
    ids = [int(i) for i in form.getlist("ids") if str(i).isdigit()]
    action = form.get("action")
    if ids and action == "ignore":
        db.delete_expenses(ids)
    elif ids and action in ("valide", "a_valider"):
        with db.get() as c:
            c.executemany("UPDATE expenses SET status=? WHERE id=?", [(action, i) for i in ids])
    return RedirectResponse(form.get("back") or "/depenses", status_code=303)


@app.get("/nouvelle", response_class=HTMLResponse)
def new_expense(request: Request):
    return render(request, "upload.html", {"nav": "expenses"})


@app.post("/nouvelle")
async def new_expense_post(file: UploadFile | None = File(None), texte: str = Form("")):
    att, text, fdata, ftype = "", texte, None, None
    if file and file.filename:
        data = await file.read()
        att = imap_sync._save_attachment(0, {"name": file.filename, "data": data})
        if file.filename.lower().endswith(".pdf"):
            text += "\n" + imap_sync.pdf_to_text(data)
            fdata, ftype = data, "application/pdf"
        elif (file.content_type or "").startswith("image/"):
            fdata, ftype = data, file.content_type
    d = extract.extract(text, "", "", date.today().isoformat(), fdata, ftype)
    with db.get() as c:
        cur = c.execute("""INSERT INTO expenses (account_id, message_id, date, vendor, amount_ttc, amount_ht, vat, vat_rate,
                           category, invoice_number, payment_method, event_name, event_date, quantity, seats, attachment, extraction,
                           currency, amount_orig, fx_rate)
                           VALUES (NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (secrets.token_hex(8), d.get("date"), d.get("vendor") or "", d.get("amount_ttc"), d.get("amount_ht"),
                         d.get("vat"), d.get("vat_rate"), d.get("category"), d.get("invoice_number"),
                         d.get("payment_method"), d.get("event_name"), d.get("event_date"), d.get("quantity"),
                         json.dumps(d["seats"], ensure_ascii=False) if d.get("seats") else None, att, d.get("engine"),
                         d.get("currency") or "EUR", d.get("amount_orig"), d.get("fx_rate")))
        eid = cur.lastrowid
    return RedirectResponse(f"/depense/{eid}", status_code=303)


@app.get("/piece/{path:path}")
def attachment(path: str):
    p = (config.ATTACH_DIR / path).resolve()
    if not str(p).startswith(str(config.ATTACH_DIR)) or not p.is_file():
        return HTMLResponse("Introuvable", status_code=404)
    return FileResponse(p)


def _csv_response(header: list, rows: list, name: str):
    buf = io.StringIO()
    buf.write("﻿")
    wr = csv.writer(buf, delimiter=";")
    wr.writerow(header)
    wr.writerows(rows)
    return StreamingResponse(iter([buf.getvalue()]), media_type="text/csv",
                             headers={"Content-Disposition": f'attachment; filename="{name}"'})


def _fr(v):
    return "" if v is None else f"{v:.2f}".replace(".", ",")


@app.get("/export.csv")
def export_csv(month: str | None = None, status: str | None = None, category: str | None = None, q: str | None = None):
    w, a = _filters(month, status, category, q)
    with db.get() as c:
        rows = c.execute(f"SELECT * FROM expenses{w} ORDER BY date", a).fetchall()
    out = []
    for r in rows:
        if r["status"] == "ignore" and status != "ignore":
            continue
        out.append([r["date"], r["vendor"], r["category"], compta.PCG.get(r["category"] or "Autre", compta.PCG["Autre"])[0],
                    r["event_name"], r["event_date"], r["quantity"],
                    " / ".join(seats_mod.label(x) for x in seats_mod.loads(r["seats"])), r["invoice_number"], _fr(r["amount_ht"]), _fr(r["vat"]),
                    r["vat_rate"] or "", _fr(r["amount_ttc"]), _fr(r["resale_price"]), _fr(r["resale_fees"]),
                    _fr(compta.margin(r)), r["sold_at"], r["payment_method"], r["email_to"],
                    STATUS_LABELS.get(r["status"]), r["notes"], r["attachment"]])
    return _csv_response(["Date", "Fournisseur", "Catégorie", "Compte", "Événement", "Date événement", "Nb billets",
                          "Places", "N° pièce", "HT", "TVA", "Taux TVA", "TTC", "Prix revente", "Frais revente", "Marge",
                          "Vendu le", "Paiement", "Compte destinataire", "Statut", "Notes", "Pièce jointe"],
                         out, f"depenses_{month or 'toutes'}.csv")


# ---------- Scanner ----------

DEFAULT_SUBJECTS = ["Confirmation de commande", "Vos billets", "Votre commande", "Your tickets",
                    "Order confirmation", "E-ticket", "Billet", "ticket confirmation",
                    "You're in", "Booking confirmation", "Confirmation de réservation", "Your order"]


@app.get("/scanner", response_class=HTMLResponse)
def scanner(request: Request):
    with db.get() as c:
        accounts = c.execute("SELECT id, label, username FROM accounts WHERE active=1").fetchall()
    rules = imap_sync.subject_rules()
    return render(request, "scanner.html", dict(accounts=accounts, result=None, form={
        "account_id": accounts[0]["id"] if accounts else None, "subjects": "\n".join(rules or DEFAULT_SUBJECTS),
        "since": f"{date.today().year}-01-01", "before": "", "sender": "", "remember": bool(rules)},
        rules=rules, last_import=db.get_setting("last_import"), syncing=_sync_lock.locked(), nav="scanner"))


@app.post("/scanner", response_class=HTMLResponse)
def scanner_run(request: Request, account_id: int = Form(...), subjects: str = Form(""), since: str = Form(""),
                before: str = Form(""), sender: str = Form(""), remember: str = Form("")):
    terms = [t.strip() for t in subjects.replace(",", "\n").splitlines() if t.strip()]
    if remember:
        db.set_setting("subject_rules", "\n".join(terms))
    result = imap_sync.scan(account_id, terms, since or None, before or None, sender.strip()) if terms else \
        {"error": "Indique au moins un sujet à chercher.", "items": []}
    with db.get() as c:
        accounts = c.execute("SELECT id, label, username FROM accounts WHERE active=1").fetchall()
    return render(request, "scanner.html", dict(accounts=accounts, result=result, form=dict(
        account_id=account_id, subjects="\n".join(terms), since=since, before=before, sender=sender, remember=bool(remember)),
        rules=imap_sync.subject_rules(), last_import=db.get_setting("last_import"), syncing=_sync_lock.locked(), nav="scanner"))


@app.post("/scanner/importer")
async def scanner_import(request: Request):
    form = await request.form()
    account_id = int(form.get("account_id"))
    uids = [str(u) for u in form.getlist("uids") if re.match(r"^\d+(@.+)?$", str(u))]
    if uids:
        db.set_setting("last_import", f"Import de {len(uids)} e-mail(s) en cours…")
        _background(imap_sync.import_uids, account_id, uids, form.get("category") or "Billetterie")
    return RedirectResponse("/scanner?import=1", status_code=303)


@app.post("/scanner/regles")
def scanner_rules_clear():
    db.set_setting("subject_rules", "")
    return RedirectResponse("/scanner", status_code=303)


# ---------- Billets ----------

@app.get("/ventes", response_class=HTMLResponse)
def sales_page(request: Request):
    with db.get() as c:
        rows = c.execute("""SELECT s.*, e.event_name e_name, e.event_date e_date FROM sales s
                            LEFT JOIN expenses e ON e.id=s.expense_id ORDER BY s.expense_id IS NOT NULL, s.sold_at DESC""").fetchall()
        tickets = c.execute("""SELECT id, event_name, event_date, quantity, email_subject FROM expenses
                               WHERE category='Billetterie' AND status!='ignore' ORDER BY COALESCE(event_date,'9999')""").fetchall()
    return render(request, "sales.html", dict(rows=rows, tickets=tickets, nav="tickets"))


@app.post("/ventes/{sid}/lier")
def sale_link(sid: int, expense_id: str = Form("")):
    with db.get() as c:
        sales.link(c, sid, int(expense_id) if expense_id else None)
    return RedirectResponse("/ventes", status_code=303)


@app.post("/ventes/{sid}/supprimer")
def sale_delete(sid: int):
    with db.get() as c:
        sales.delete(c, sid)
    return RedirectResponse("/ventes", status_code=303)


@app.get("/billets", response_class=HTMLResponse)
def tickets(request: Request, vue: str = "a_venir"):
    today = date.today().isoformat()
    cond = {
        "a_venir": "(event_date IS NULL OR event_date >= ?)",
        "stock": compta.STOCK_WHERE.replace("category='Billetterie' AND ", ""),
        "invendus": "resale_price IS NULL AND (event_date IS NULL OR event_date >= ?)",
        "vendus": "resale_price IS NOT NULL AND ? IS NOT NULL",
        "passes": "event_date < ?",
    }.get(vue, "(event_date IS NULL OR event_date >= ?)")
    with db.get() as c:
        rows = c.execute(f"""SELECT * FROM expenses WHERE status!='ignore' AND category='Billetterie' AND {cond}
                             ORDER BY COALESCE(event_date, '9999'), date""", (today,)).fetchall()
        s = c.execute("""SELECT COUNT(*) n, COALESCE(SUM(quantity),0) billets, COALESCE(SUM(amount_ttc),0) cout,
                         COALESCE(SUM(resale_price),0) ventes,
                         COALESCE(SUM(CASE WHEN resale_price IS NOT NULL THEN resale_price-COALESCE(resale_fees,0)-amount_ttc END),0) marge,
                         SUM(CASE WHEN resale_price IS NOT NULL THEN 1 ELSE 0 END) vendus,
                         COALESCE(SUM(CASE WHEN resale_price IS NOT NULL THEN amount_ttc END),0) cout_vendus
                         FROM expenses WHERE status!='ignore' AND category='Billetterie'""").fetchone()
        stock = c.execute(f"SELECT COUNT(*) n, COALESCE(SUM(quantity),0) billets, COALESCE(SUM(amount_ttc),0) val FROM expenses WHERE {compta.STOCK_WHERE}",
                          (today,)).fetchone()
    roi = (s["marge"] / s["cout_vendus"] * 100) if s["cout_vendus"] else None
    return render(request, "tickets.html", dict(rows=rows, s=s, stock=stock, roi=roi, vue=vue, today=today, margin=compta.margin,
                                                last_reextract=db.get_setting("last_reextract"),
                                                syncing=_sync_lock.locked()))


# ---------- Compta ----------

@app.get("/compta", response_class=HTMLResponse)
def accounting(request: Request, annee: int | None = None, par: str = "trimestre"):
    with db.get() as c:
        years = [int(r[0]) for r in c.execute(
            "SELECT DISTINCT substr(date,1,4) FROM expenses WHERE date IS NOT NULL AND status!='ignore' ORDER BY 1 DESC")]
        annee = annee or (years[0] if years else date.today().year)
        report = compta.vat_report(c, annee, par)
        by_acc = [dict(r) for r in c.execute(
            """SELECT COALESCE(category,'Autre') category, SUM(COALESCE(amount_ht, amount_ttc-COALESCE(vat,0))) ht,
                      SUM(vat) vat, SUM(amount_ttc) ttc, COUNT(*) n
               FROM expenses WHERE status!='ignore' AND substr(date,1,4)=? GROUP BY category""", (str(annee),))]
        missing = c.execute("""SELECT COUNT(*) FROM expenses WHERE status!='ignore' AND substr(date,1,4)=?
                               AND (amount_ttc IS NULL OR (vat IS NULL AND amount_ht IS NULL))""", (str(annee),)).fetchone()[0]
        pending = c.execute("SELECT COUNT(*) FROM expenses WHERE status='a_valider' AND substr(date,1,4)=?", (str(annee),)).fetchone()[0]
    accounts: dict[str, dict] = {}
    for r in by_acc:
        num, lib = compta.PCG.get(r["category"], compta.PCG["Autre"])
        a = accounts.setdefault(num, {"compte": num, "libelle": lib, "ht": 0, "vat": 0, "ttc": 0, "n": 0, "cats": []})
        for k in ("ht", "vat", "ttc", "n"):
            a[k] += r[k] or 0
        a["cats"].append(r["category"])
    accounts_l = sorted(accounts.values(), key=lambda a: a["compte"])
    return render(request, "compta.html", dict(years=years or [annee], annee=annee, par=par, report=report,
                                               accounts=accounts_l, missing=missing, pending=pending,
                                               total_ht=sum(a["ht"] for a in accounts_l),
                                               total_vat=sum(a["vat"] for a in accounts_l),
                                               total_ttc=sum(a["ttc"] for a in accounts_l)))


@app.get("/compta/journal.csv")
def journal_csv(annee: int, valides: int = 0):
    with db.get() as c:
        rows = c.execute(f"""SELECT * FROM expenses WHERE status {"= 'valide'" if valides else "!= 'ignore'"}
                             AND substr(date,1,4)=? ORDER BY date, id""", (str(annee),)).fetchall()
    lines = compta.journal_lines(rows)
    out = [[ln["journal"], (ln["date"] or "").replace("-", ""), ln["piece"], ln["compte"], ln["compte_lib"],
            ln["libelle"], _fr(ln["debit"]), _fr(ln["credit"])] for ln in lines]
    return _csv_response(["Journal", "Date", "Pièce", "Compte", "Libellé compte", "Libellé écriture", "Débit", "Crédit"],
                         out, f"journal_achats_{annee}.csv")


@app.get("/compta/tva.csv")
def vat_csv(annee: int, par: str = "trimestre"):
    with db.get() as c:
        rep = compta.vat_report(c, annee, par)
    out = []
    for p in rep:
        for t in p["taux"]:
            out.append([annee, f"{'T' if par == 'trimestre' else 'M'}{p['periode']}",
                        "" if t["rate"] is None else str(t["rate"]).replace(".", ","), _fr(t["ht"]), _fr(t["vat"]),
                        _fr(t["ttc"]), t["n"]])
    return _csv_response(["Année", "Période", "Taux", "Base HT", "TVA déductible", "TTC", "Pièces"], out,
                         f"tva_deductible_{annee}.csv")


# ---------- Réglages ----------

@app.get("/reglages", response_class=HTMLResponse)
def settings(request: Request, error: str | None = None, msg: str | None = None, tab: str = "boites"):
    with db.get() as c:
        rows = c.execute("SELECT a.*, (SELECT COUNT(*) FROM expenses e WHERE e.account_id=a.id) n FROM accounts a").fetchall()
    return render(request, "settings.html", dict(rows=rows, presets=PRESETS, error=error, msg=msg, tab=tab,
                                                 claude_model=config.CLAUDE_MODEL, interval=config.SYNC_INTERVAL_MIN,
                                                 custom_pw=bool(db.get_setting("password_hash")),
                                                 webhook=bool(alerts.webhook()), alerts_error=db.get_setting("alerts_error"),
                                                 seatiks_key=bool(seatiks.key()), seatiks_status=db.get_setting("seatiks_status"),
                                                 seatiks_last=db.get_setting("seatiks_last")))


@app.post("/reglages/seatiks")
def seatiks_save(request: Request, cle: str = Form(""), action: str = Form("save")):
    if action == "remove":
        seatiks.set_key(None)
        return RedirectResponse("/reglages?tab=seatiks&msg=" + quote("Clé Seatiks supprimée."), status_code=303)
    k = cle.strip() or seatiks.key()
    if not k:
        return settings(request, error="Colle ta clé API Seatiks (stk_live_…).", tab="seatiks")
    if not k.startswith(("stk_live_", "stk_test_")):
        return settings(request, error="Une clé Seatiks commence par stk_live_ (ou stk_test_ pour le bac à sable).", tab="seatiks")
    try:
        info = seatiks.test(k)
    except Exception as e:
        return settings(request, error=f"Seatiks refuse la clé : {e}", tab="seatiks")
    if cle.strip():
        seatiks.set_key(k)
    _background(lambda: None)  # relève les ventes tout de suite, puis envoie les alertes
    return RedirectResponse("/reglages?tab=seatiks&msg=" + quote(f"Clé valide ({info}). Relève des ventes lancée."), status_code=303)


@app.post("/reglages/alertes")
def alerts_save(request: Request, webhook: str = Form(""), action: str = Form("save")):
    url = webhook.strip()
    if action == "remove":
        alerts.set_webhook(None)
        return RedirectResponse("/reglages?tab=alertes&msg=" + quote("Alertes Discord désactivées."), status_code=303)
    if url:
        if not alerts.WEBHOOK_RE.match(url):
            return settings(request, error="Ce n'est pas une adresse de webhook Discord (https://discord.com/api/webhooks/…).", tab="alertes")
        alerts.set_webhook(url)
    url = alerts.webhook()
    if not url:
        return settings(request, error="Collez l'adresse du webhook Discord.", tab="alertes")
    if action == "test" or webhook.strip():
        err = alerts.post(url, "✅ Les alertes de Compta tickets arrivent bien ici.")
        if err:
            return settings(request, error=f"Discord a refusé le message : {err}", tab="alertes")
    _background(lambda: None)  # envoie les alertes en attente
    return RedirectResponse("/reglages?tab=alertes&msg=" + quote("Webhook enregistré, message de test envoyé sur Discord."), status_code=303)


@app.post("/reglages/boites")
def account_add(request: Request, label: str = Form(...), provider: str = Form("autre"), host: str = Form(""),
                port: int = Form(993), username: str = Form(...), password: str = Form(...),
                folder: str = Form("INBOX"), since_date: str = Form("")):
    host = host.strip() or PRESETS.get(provider, ("", ""))[1]
    if not host:
        return settings(request, error="Indiquez le serveur IMAP.")
    if host in ("imap.gmail.com", "imap.fastmail.com"):
        password = password.replace(" ", "")  # les mots de passe d'application sont affichés avec des espaces
    err = imap_sync.test_connection(host, port, username.strip(), password, folder or "INBOX")
    if err and "AUTHENTICATIONFAILED" in err.upper() and "gmail" in host:
        err += (" — Gmail exige un mot de passe d'application de 16 lettres (myaccount.google.com/apppasswords, "
                "validation en 2 étapes obligatoire), pas le mot de passe habituel du compte.")
    if err:
        return settings(request, error=f"Connexion impossible : {err}")
    with db.get() as c:
        c.execute("INSERT INTO accounts (label, host, port, username, password_enc, folder, since_date) VALUES (?,?,?,?,?,?,?)",
                  (label, host, port, username.strip(), crypto.encrypt(password), folder or "INBOX", since_date or None))
        aid = c.execute("SELECT last_insert_rowid()").fetchone()[0]
    _background(imap_sync.sync_account, aid)
    return RedirectResponse("/reglages?msg=" + quote("Boîte ajoutée. Première relève en cours."), status_code=303)


@app.post("/reglages/boites/{aid}/modifier")
def account_edit(aid: int, label: str = Form(...), folder: str = Form("INBOX"), active: str = Form(""),
                 password: str = Form("")):
    with db.get() as c:
        c.execute("UPDATE accounts SET label=?, folder=?, active=? WHERE id=?", (label, folder or "INBOX", 1 if active else 0, aid))
        if password:
            c.execute("UPDATE accounts SET password_enc=? WHERE id=?", (crypto.encrypt(password), aid))
    return RedirectResponse("/reglages?msg=" + quote("Boîte mise à jour."), status_code=303)


@app.post("/reglages/boites/{aid}/supprimer")
def account_delete(aid: int):
    with db.get() as c:
        c.execute("DELETE FROM accounts WHERE id=?", (aid,))
    return RedirectResponse("/reglages?msg=" + quote("Boîte supprimée. Ses dépenses sont conservées."), status_code=303)


@app.post("/reglages/boites/{aid}/relever")
def account_sync(aid: int):
    _background(imap_sync.sync_account, aid)
    return RedirectResponse("/reglages?msg=" + quote("Relève lancée. Rechargez dans un moment."), status_code=303)


@app.post("/relever")
def sync_all(request: Request):
    _background(imap_sync.sync_all)
    return RedirectResponse(request.headers.get("referer") or "/", status_code=303)


@app.get("/api/statut")
def sync_status():
    with db.get() as c:
        acc = [dict(r) for r in c.execute("SELECT id, label, last_sync, last_error FROM accounts")]
        n = c.execute("SELECT COUNT(*) FROM expenses WHERE status='a_valider'").fetchone()[0]
    return JSONResponse({"syncing": _sync_lock.locked(), "accounts": acc, "a_valider": n})


@app.post("/reglages/mot-de-passe")
def change_password(request: Request, current: str = Form(...), new: str = Form(...), confirm: str = Form(...)):
    if not _check_pw(current):
        return settings(request, error="Mot de passe actuel incorrect.", tab="securite")
    if len(new) < 10 or new != confirm:
        return settings(request, error="Le nouveau mot de passe doit faire au moins 10 caractères et être confirmé.", tab="securite")
    db.set_setting("password_hash", _hash_pw(new))
    return RedirectResponse("/reglages?tab=securite&msg=" + quote("Mot de passe modifié."), status_code=303)


# ---------- Seatiks : annonces et livraison ----------

TRANSFER_METHODS = ["External Transfer", "Mobile Link/PKPASS", "E-ticket", "Mobile Screenshot", "Paper", "Local Delivery"]
SPLIT_TYPES = ["Any split", "None", "All together", "Avoid leaving one", "multiple of 2", "multiple of 3", "multiple of 4"]


def _flash(url: str, msg: str | None = None, error: str | None = None):
    q = {k: v for k, v in (("msg", msg), ("error", error)) if v}
    return RedirectResponse(url + ("&" if "?" in url else "?") + urlencode(q) if q else url, status_code=303)


@app.get("/billets/{eid}/vendre", response_class=HTMLResponse)
def seatiks_sell(request: Request, eid: int, q: str | None = None, event_id: str | None = None, error: str | None = None):
    with db.get() as c:
        e = c.execute("SELECT * FROM expenses WHERE id=?", (eid,)).fetchone()
    if not e:
        return RedirectResponse("/billets", status_code=303)
    ctx = dict(e=e, nav="tickets", error=error, events=[], ev=None, platforms=[], transfer_methods=TRANSFER_METHODS,
               split_types=SPLIT_TYPES, q=q if q is not None else (extract.short_event(e["event_name"]) or ""),
               seats=seats_mod.loads(e["seats"]), has_key=bool(seatiks.key()))
    if not ctx["has_key"]:
        return render(request, "seatiks_sell.html", ctx)
    try:
        if event_id:
            ctx["ev"] = seatiks.event(event_id)
            ctx["platforms"] = [p for p in seatiks.platforms() if p.get("available", True)]
        else:
            df = dt = None
            if e["event_date"] and not q:
                from datetime import timedelta
                d0 = date.fromisoformat(e["event_date"][:10])
                df, dt = (d0 - timedelta(days=1)).isoformat(), (d0 + timedelta(days=2)).isoformat()
            words = ctx["q"]
            ctx["events"] = seatiks.search_events(words, df, dt)
            if not ctx["events"] and df:  # nom écrit autrement chez Seatiks : on cherche par date seule
                ctx["events"] = seatiks.search_events("", df, dt)
    except Exception as ex:
        ctx["error"] = f"Seatiks : {ex}"
    return render(request, "seatiks_sell.html", ctx)


@app.post("/billets/{eid}/vendre")
async def seatiks_sell_post(request: Request, eid: int):
    f = await request.form()
    def num(v):
        try:
            return float(str(v).replace(",", ".")) if v not in (None, "") else None
        except ValueError:
            return None
    item = {"event_id": f.get("event_id"), "section": f.get("section"), "row": (f.get("row") or "").strip() or None,
            "first_seat": (f.get("first_seat") or "").strip() or None, "hide_seats": f.get("hide_seats") == "1",
            "quantity": int(f.get("quantity") or 1), "price": num(f.get("price")), "price_currency": f.get("currency") or "EUR",
            "face_value": num(f.get("face_value")), "split_type": f.get("split_type") or None,
            "transfer_method": f.get("transfer_method"), "platforms": f.getlist("platforms") or None}
    if item["face_value"]:
        item["face_value_currency"] = item["price_currency"]
    back = f"/billets/{eid}/vendre?event_id={quote(str(item['event_id'] or ''))}"
    if not item["price"] or not item["section"]:
        return _flash(back, error="Choisis une section et indique un prix par billet.")
    try:
        r = seatiks.create_listing(eid, item)
    except Exception as ex:
        return _flash(back, error=f"Seatiks a refusé l'annonce : {ex}")
    st = {"created": "Annonce créée et publiée", "duplicate": "Annonce déjà existante",
          "pending_approval": "Annonce envoyée, en attente de validation par Seatiks"}.get(r.get("status"), r.get("status"))
    return _flash("/annonces", msg=f"{st}.")


@app.get("/annonces", response_class=HTMLResponse)
def seatiks_listings(request: Request, msg: str | None = None, error: str | None = None):
    rows, has_key = [], bool(seatiks.key())
    if has_key:
        try:
            rows = seatiks.listings()
        except Exception as ex:
            error = f"Seatiks : {ex}"
    with db.get() as c:
        exp = {r["id"]: r for r in c.execute("SELECT id, event_name, email_subject, amount_ttc, quantity FROM expenses")}
    for r in rows:
        r["_expense"] = exp.get(seatiks.expense_of(r))
    return render(request, "seatiks_listings.html", dict(rows=rows, msg=msg, error=error, has_key=has_key, nav="tickets"))


@app.post("/annonces/{lid}/modifier")
def seatiks_listing_edit(lid: str, price: str = Form(""), quantity: str = Form("")):
    try:
        ch = {"price": float(price.replace(",", ".")) if price.strip() else None,
              "quantity": int(quantity) if quantity.strip() else None}
        seatiks.update_listing(lid, ch)
    except Exception as ex:
        return _flash("/annonces", error=f"Modification refusée : {ex}")
    return _flash("/annonces", msg="Annonce mise à jour.")


@app.post("/annonces/{lid}/publier")
def seatiks_listing_publish(lid: str, on: str = Form("1")):
    try:
        seatiks.publish(lid, on == "1")
    except Exception as ex:
        return _flash("/annonces", error=f"Seatiks : {ex}")
    return _flash("/annonces", msg="Annonce publiée." if on == "1" else "Annonce retirée de la vente.")


@app.post("/annonces/{lid}/supprimer")
def seatiks_listing_delete(lid: str):
    try:
        seatiks.delete_listing(lid)
    except Exception as ex:
        return _flash("/annonces", error=f"Suppression refusée : {ex}")
    return _flash("/annonces", msg="Annonce supprimée.")


def _seatiks_sale_id(sid: int) -> tuple:
    with db.get() as c:
        s = c.execute("SELECT * FROM sales WHERE id=?", (sid,)).fetchone()
    api_id = s["message_id"][len("seatiks:"):] if s and (s["message_id"] or "").startswith("seatiks:") else None
    return s, api_id


@app.get("/ventes/{sid}/livrer", response_class=HTMLResponse)
def seatiks_deliver(request: Request, sid: int, msg: str | None = None, error: str | None = None):
    s, api_id = _seatiks_sale_id(sid)
    if not s:
        return RedirectResponse("/ventes", status_code=303)
    api_sale = dlv = None
    if api_id:
        try:
            api_sale, dlv = seatiks.sale(api_id), seatiks.delivery(api_id)
        except Exception as ex:
            error = error or f"Seatiks : {ex}"
    return render(request, "seatiks_deliver.html", dict(s=s, api_id=api_id, sale=api_sale, dlv=dlv, msg=msg, error=error, nav="tickets"))


@app.post("/ventes/{sid}/livrer/fichiers")
async def seatiks_deliver_files(sid: int, files: list[UploadFile] = File(...)):
    s, api_id = _seatiks_sale_id(sid)
    back = f"/ventes/{sid}/livrer"
    payload = [(f.filename or "billet.pdf", await f.read(), f.content_type or "application/pdf") for f in files if f.filename]
    if not api_id or not payload:
        return _flash(back, error="Choisis au moins un fichier.")
    try:
        seatiks.deliver_files(api_id, payload)
    except Exception as ex:
        return _flash(back, error=f"Livraison refusée : {ex}")
    return _flash(back, msg=f"{len(payload)} fichier(s) envoyé(s) à Seatiks.")


@app.post("/ventes/{sid}/livrer/liens")
def seatiks_deliver_links(sid: int, links: str = Form(""), android: str = Form("")):
    s, api_id = _seatiks_sale_id(sid)
    back = f"/ventes/{sid}/livrer"
    ios = [l.strip() for l in links.splitlines() if l.strip()]
    andr = [l.strip() for l in android.splitlines() if l.strip()]
    if not api_id or not ios:
        return _flash(back, error="Colle au moins un lien (un par ligne).")
    payload = [{"ios": a, "android": b} for a, b in zip(ios, andr)] if andr and len(andr) == len(ios) else ios
    try:
        seatiks.deliver_links(api_id, payload)
    except Exception as ex:
        return _flash(back, error=f"Livraison refusée : {ex}")
    return _flash(back, msg="Liens envoyés : la vente est livrée.")


@app.post("/ventes/{sid}/livrer/transfert")
async def seatiks_deliver_transfer(sid: int, proof: UploadFile = File(...), source: str = Form("Ticketmaster")):
    s, api_id = _seatiks_sale_id(sid)
    back = f"/ventes/{sid}/livrer"
    data = await proof.read()
    if not api_id or not data:
        return _flash(back, error="Ajoute la capture du transfert.")
    if len(data) > 700_000:
        return _flash(back, error="Capture trop lourde (700 Ko max chez Seatiks) : envoie un JPEG plus petit.")
    try:
        seatiks.deliver_transfer(api_id, (proof.filename or "preuve.jpg", data, proof.content_type or "image/jpeg"), source or None)
    except Exception as ex:
        return _flash(back, error=f"Livraison refusée : {ex}")
    return _flash(back, msg="Preuve de transfert envoyée.")
