import csv
import os
from contextlib import asynccontextmanager
import io
import secrets
import threading
import time
from urllib.parse import quote
from datetime import date
from pathlib import Path

from fastapi import FastAPI, Form, Request, UploadFile, File
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, StreamingResponse
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from . import config, crypto, db, extract, imap_sync

PRESETS = {
    "gmail": ("imap.gmail.com", 993, "INBOX"),
    "fastmail": ("imap.fastmail.com", 993, "INBOX"),
    "mailcow": ("", 993, "INBOX"),
    "autre": ("", 993, "INBOX"),
}

@asynccontextmanager
async def lifespan(app):
    startup()
    yield


app = FastAPI(title="Compta tickets", lifespan=lifespan)
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
templates.env.filters["eur"] = lambda v: "" if v is None else f"{v:,.2f} €".replace(",", " ").replace(".", ",")

OPEN_PATHS = {"/login", "/health"}


@app.middleware("http")
async def auth(request: Request, call_next):
    if request.url.path not in OPEN_PATHS and not request.session.get("ok"):
        return RedirectResponse("/login", status_code=303)
    return await call_next(request)


# Ajouté après le middleware d'authentification pour l'envelopper (la session doit être lue avant).
app.add_middleware(SessionMiddleware, secret_key=config.SECRET_KEY or secrets.token_hex(32),
                   https_only=os.environ.get("COOKIE_SECURE", "1") == "1",
                   max_age=60 * 60 * 24 * 14, same_site="lax")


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
        threading.Thread(target=loop, daemon=True).start()


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/login", response_class=HTMLResponse)
def login_form(request: Request):
    return templates.TemplateResponse(request, "login.html", {"error": None})


@app.post("/login")
def login(request: Request, password: str = Form(...)):
    if config.APP_PASSWORD and secrets.compare_digest(password, config.APP_PASSWORD):
        request.session["ok"] = True
        return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse(request, "login.html", {"error": "Mot de passe incorrect"}, status_code=401)


@app.get("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


def _filters(month: str | None, status: str | None, category: str | None, q: str | None):
    where, args = [], []
    if month:
        where.append("substr(date,1,7)=?"); args.append(month)
    if status:
        where.append("status=?"); args.append(status)
    if category:
        where.append("category=?"); args.append(category)
    if q:
        where.append("(vendor LIKE ? OR email_subject LIKE ? OR email_to LIKE ? OR invoice_number LIKE ? OR event_name LIKE ?)")
        args += [f"%{q}%"] * 5
    return (" WHERE " + " AND ".join(where)) if where else "", args


@app.get("/", response_class=HTMLResponse)
def index(request: Request, month: str | None = None, status: str | None = None,
          category: str | None = None, q: str | None = None):
    w, a = _filters(month, status, category, q)
    with db.get() as c:
        rows = c.execute(f"SELECT * FROM expenses{w} ORDER BY date DESC, id DESC LIMIT 1000", a).fetchall()
        totals = c.execute(f"SELECT COUNT(*) n, SUM(amount_ttc) ttc, SUM(amount_ht) ht, SUM(vat) vat FROM expenses{w}", a).fetchone()
        by_cat = c.execute(f"SELECT category, SUM(amount_ttc) ttc, COUNT(*) n FROM expenses{w} GROUP BY category ORDER BY ttc DESC", a).fetchall()
        months = [r[0] for r in c.execute("SELECT DISTINCT substr(date,1,7) FROM expenses WHERE date IS NOT NULL ORDER BY 1 DESC")]
        to_check = c.execute("SELECT COUNT(*) FROM expenses WHERE status='a_valider'").fetchone()[0]
        accounts = c.execute("SELECT id,label,last_sync,last_error FROM accounts").fetchall()
    return templates.TemplateResponse(request, "index.html", dict(
        rows=rows, totals=totals, by_cat=by_cat, months=months, to_check=to_check, accounts=accounts,
        f=dict(month=month or "", status=status or "", category=category or "", q=q or ""),
        categories=config.CATEGORIES, use_claude=config.USE_CLAUDE))


@app.get("/depense/{eid}", response_class=HTMLResponse)
def expense_form(request: Request, eid: int):
    with db.get() as c:
        e = c.execute("SELECT * FROM expenses WHERE id=?", (eid,)).fetchone()
    if not e:
        return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse(request, "expense.html", dict(e=e, categories=config.CATEGORIES))


def _num(v: str):
    v = (v or "").strip()
    return extract.parse_amount(v) if v else None


@app.post("/depense/{eid}")
def expense_save(eid: int, date_: str = Form("", alias="date"), vendor: str = Form(""), amount_ttc: str = Form(""),
                 amount_ht: str = Form(""), vat: str = Form(""), vat_rate: str = Form(""), category: str = Form("Autre"),
                 invoice_number: str = Form(""), payment_method: str = Form(""), notes: str = Form(""),
                 event_name: str = Form(""), event_date: str = Form(""), quantity: str = Form(""),
                 status: str = Form("valide")):
    with db.get() as c:
        c.execute("""UPDATE expenses SET date=?, vendor=?, amount_ttc=?, amount_ht=?, vat=?, vat_rate=?, category=?,
                     invoice_number=?, payment_method=?, notes=?, event_name=?, event_date=?, quantity=?,
                     status=? WHERE id=?""",
                  (date_ or None, vendor, _num(amount_ttc), _num(amount_ht), _num(vat), _num(vat_rate), category,
                   invoice_number, payment_method, notes, event_name or None, event_date or None,
                   int(quantity) if quantity.strip().isdigit() else None, status, eid))
    return RedirectResponse("/?status=a_valider" if status == "valide" else "/", status_code=303)


@app.post("/depense/{eid}/supprimer")
def expense_delete(eid: int):
    with db.get() as c:
        c.execute("UPDATE expenses SET status='ignore' WHERE id=?", (eid,))
    return RedirectResponse("/", status_code=303)


@app.get("/nouvelle", response_class=HTMLResponse)
def new_expense(request: Request):
    return templates.TemplateResponse(request, "upload.html", {})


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
                           category, invoice_number, payment_method, event_name, event_date, quantity, attachment, extraction)
                           VALUES (NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (secrets.token_hex(8), d.get("date"), d.get("vendor") or "", d.get("amount_ttc"), d.get("amount_ht"),
                         d.get("vat"), d.get("vat_rate"), d.get("category"), d.get("invoice_number"),
                         d.get("payment_method"), d.get("event_name"), d.get("event_date"), d.get("quantity"),
                         att, d.get("engine")))
        eid = cur.lastrowid
    return RedirectResponse(f"/depense/{eid}", status_code=303)


@app.get("/piece/{path:path}")
def attachment(path: str):
    p = (config.ATTACH_DIR / path).resolve()
    if not str(p).startswith(str(config.ATTACH_DIR)) or not p.is_file():
        return HTMLResponse("Introuvable", status_code=404)
    return FileResponse(p)


@app.get("/export.csv")
def export_csv(month: str | None = None, status: str | None = None, category: str | None = None, q: str | None = None):
    w, a = _filters(month, status, category, q)
    with db.get() as c:
        rows = c.execute(f"SELECT * FROM expenses{w} ORDER BY date", a).fetchall()
    buf = io.StringIO()
    buf.write("﻿")
    wr = csv.writer(buf, delimiter=";")
    wr.writerow(["Date", "Fournisseur", "Catégorie", "Événement", "Date événement", "Nb billets", "N° pièce", "HT", "TVA", "Taux TVA", "TTC", "Devise",
                 "Paiement", "Compte destinataire", "Statut", "Notes", "Pièce jointe"])
    fr = lambda v: "" if v is None else f"{v:.2f}".replace(".", ",")
    for r in rows:
        if r["status"] == "ignore" and status != "ignore":
            continue
        wr.writerow([r["date"], r["vendor"], r["category"], r["event_name"], r["event_date"], r["quantity"], r["invoice_number"], fr(r["amount_ht"]), fr(r["vat"]),
                     r["vat_rate"] or "", fr(r["amount_ttc"]), r["currency"], r["payment_method"], r["email_to"],
                     r["status"], r["notes"], r["attachment"]])
    name = f"depenses_{month or 'toutes'}.csv"
    return StreamingResponse(iter([buf.getvalue()]), media_type="text/csv",
                             headers={"Content-Disposition": f'attachment; filename="{name}"'})


# ---------- Boîtes mail ----------

@app.get("/comptes", response_class=HTMLResponse)
def accounts(request: Request, error: str | None = None, msg: str | None = None):
    with db.get() as c:
        rows = c.execute("SELECT a.*, (SELECT COUNT(*) FROM expenses e WHERE e.account_id=a.id) n FROM accounts a").fetchall()
    return templates.TemplateResponse(request, "accounts.html", dict(rows=rows, presets=PRESETS, error=error, msg=msg))


@app.post("/comptes")
def account_add(request: Request, label: str = Form(...), provider: str = Form("autre"), host: str = Form(""),
                port: int = Form(993), username: str = Form(...), password: str = Form(...),
                folder: str = Form("INBOX"), since_date: str = Form("")):
    host = host.strip() or PRESETS.get(provider, ("",))[0]
    if not host:
        return RedirectResponse("/comptes?error=" + quote("Indiquez le serveur IMAP"), status_code=303)
    err = imap_sync.test_connection(host, port, username, password, folder or "INBOX")
    if err:
        return accounts(request, error=f"Connexion impossible : {err}")
    with db.get() as c:
        c.execute("INSERT INTO accounts (label, host, port, username, password_enc, folder, since_date) VALUES (?,?,?,?,?,?,?)",
                  (label, host, port, username, crypto.encrypt(password), folder or "INBOX", since_date or None))
        aid = c.execute("SELECT last_insert_rowid()").fetchone()[0]
    _background(imap_sync.sync_account, aid)
    return RedirectResponse("/comptes?msg=" + quote("Boîte ajoutée, première relève lancée"), status_code=303)


@app.post("/comptes/{aid}/supprimer")
def account_delete(aid: int):
    with db.get() as c:
        c.execute("DELETE FROM accounts WHERE id=?", (aid,))
    return RedirectResponse("/comptes", status_code=303)


@app.post("/comptes/{aid}/relever")
def account_sync(aid: int):
    _background(imap_sync.sync_account, aid)
    return RedirectResponse("/comptes?msg=" + quote("Relève lancée, rechargez la page dans un moment"), status_code=303)


@app.post("/relever")
def sync_all():
    _background(imap_sync.sync_all)
    return RedirectResponse("/", status_code=303)


_sync_lock = threading.Lock()


def _background(fn, *args):
    def run():
        with _sync_lock:
            try:
                fn(*args)
            except Exception as e:
                print(f"[sync] {e}")
    threading.Thread(target=run, daemon=True).start()
