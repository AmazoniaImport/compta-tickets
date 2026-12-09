"""Relève IMAP : lit les nouveaux e-mails, détecte les achats, enregistre les dépenses."""
import email
import hashlib
import imaplib
import io
import json
import re
from datetime import datetime, timedelta
from email.header import decode_header, make_header
from email.utils import parsedate_to_datetime
from html import unescape

from . import config, crypto, db, extract, sales

MAX_PER_SYNC = 300


def _dh(value) -> str:
    try:
        out = str(make_header(decode_header(value or "")))
    except Exception:
        out = value or ""
    return re.sub(r"\s+", " ", out).strip()


def html_to_text(html: str) -> str:
    html = re.sub(r"(?is)<(script|style).*?</\1>", " ", html)
    html = re.sub(r"(?i)<br\s*/?>|</(p|div|tr|li|h\d)>", "\n", html)
    html = re.sub(r"(?i)</t[dh]>", " ", html)
    text = unescape(re.sub(r"<[^>]+>", " ", html))
    return re.sub(r"[ \t ]+", " ", re.sub(r"\n\s*\n+", "\n", text)).strip()


def pdf_to_text(data: bytes) -> str:
    try:
        import pdfplumber
        with pdfplumber.open(io.BytesIO(data)) as pdf:
            return "\n".join((p.extract_text() or "") for p in pdf.pages[:10])
    except Exception as e:
        print(f"[pdf] lecture impossible : {e}")
        return ""


def _addr_only(v):
    from email.utils import getaddresses
    out = [a for _, a in getaddresses([v or ""]) if a]
    return ", ".join(out) if out else (v or "")


def parse_message(raw: bytes) -> dict:
    msg = email.message_from_bytes(raw)
    body_plain, body_html, attachments = [], [], []
    for part in msg.walk():
        if part.is_multipart():
            continue
        ctype = part.get_content_type()
        fname = part.get_filename()
        payload = part.get_payload(decode=True) or b""
        if fname or part.get("Content-Disposition", "").lower().startswith("attachment"):
            fname = _dh(fname) or "piece"
            if ctype == "application/pdf" or fname.lower().endswith(".pdf") or ctype.startswith("image/"):
                attachments.append({"name": fname, "type": ctype, "data": payload})
            continue
        charset = part.get_content_charset() or "utf-8"
        try:
            txt = payload.decode(charset, errors="replace")
        except LookupError:
            txt = payload.decode("utf-8", errors="replace")
        if ctype == "text/plain":
            body_plain.append(txt)
        elif ctype == "text/html":
            body_html.append(txt)
    plain = "\n".join(body_plain).strip()
    html_txt = html_to_text("\n".join(body_html)) if body_html else ""
    # Beaucoup d'e-mails de commande ont une version texte vide ou tronquée : on garde la plus complète.
    body = plain if len(plain) >= 0.5 * len(html_txt) else html_txt
    try:
        d = parsedate_to_datetime(msg.get("Date")).date().isoformat()
    except Exception:
        d = None
    return {
        "message_id": msg.get("Message-ID") or hashlib.sha1(raw[:2000]).hexdigest(),
        "subject": _dh(msg.get("Subject")),
        "from": _dh(msg.get("From")),
        "to": _addr_only(_dh(msg.get("To") or msg.get("X-Original-To") or msg.get("Delivered-To"))),
        "date": d,
        "body": body,
        "attachments": attachments,
    }


def _save_attachment(account_id: int, att: dict) -> str:
    h = hashlib.sha256(att["data"]).hexdigest()[:16]
    safe = re.sub(r"[^\w.\-]", "_", att["name"])[-80:]
    rel = f"{account_id}/{h}_{safe}"
    path = config.ATTACH_DIR / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_bytes(att["data"])
    return rel


def subject_rules() -> list[str]:
    """Sujets mémorisés : tout e-mail dont le sujet en contient un est importé comme billet."""
    raw = db.get_setting("subject_rules", "") or ""
    return [r.strip() for r in raw.splitlines() if r.strip()]


def matches_rules(subject: str, rules: list[str]) -> bool:
    low = (subject or "").lower()
    return any(r.lower() in low for r in rules)


ANNEX = re.compile(r"conditions? g[ée]n[ée]rales|(?<![a-z])cgv(?![a-z])|terms (and|&) conditions|general terms|politique de confidentialit|privacy policy|r[eè]glement int[ée]rieur", re.I)


def is_annex_pdf(name: str, text: str) -> bool:
    """CGV, conditions générales, règlement… : PDF joint qui n'est ni un billet ni une facture."""
    if ANNEX.search(name or ""):
        return True
    head = (text or "")[:1500]
    return bool(ANNEX.search(head)) and not re.search(r"\b(billet|e-?ticket|ticket|facture|invoice|re[çc]u|receipt)\b", (name or ""), re.I)


def process_message(conn, account_id: int, m: dict, force_category: str | None = None, explicit: bool = False) -> int:
    """Crée les dépenses pour un e-mail. Renvoie le nombre de dépenses créées.

    force_category : import demandé explicitement (scanner ou sujet mémorisé) ; on saute la détection
    automatique et on range la dépense dans cette catégorie."""
    if db.is_deleted(conn, account_id, m["message_id"]):
        if not explicit:
            return 0  # effacé par Math : la relève automatique ne le réimporte pas
        conn.execute("DELETE FROM deleted_messages WHERE account_id=? AND message_id=?", (account_id, m["message_id"]))
    if not explicit and is_bank(m["from"], m["subject"]):
        return 0  # banque : jamais une dépense de billetterie
    # E-mails de revente : jamais une dépense d'achat
    kind = extract.mail_kind(m["subject"], m["body"])
    if kind == "sale":
        sales.record(conn, account_id, m)
        return 0
    if kind == "listing":
        return 0
    if kind == "ready" and sales.mark_ready(conn, m):
        return 0  # billets disponibles pour une commande déjà enregistrée
    names = [a["name"] for a in m["attachments"]]
    if force_category is None and matches_rules(m["subject"], subject_rules()):
        force_category = "Billetterie"
    if force_category is None and not extract.is_purchase_email(m["subject"], m["body"], names):
        return 0
    pdfs = [a for a in m["attachments"] if a["type"] == "application/pdf" or a["name"].lower().endswith(".pdf")]
    sources = []
    if pdfs:
        # Une seule dépense par e-mail : le texte de tous les PDF utiles (billet, facture) est lu ensemble.
        # Les conditions générales de vente et autres annexes sont écartées.
        useful = []
        for a in pdfs:
            pdf_text = pdf_to_text(a["data"])
            if is_annex_pdf(a["name"], pdf_text):
                continue
            useful.append((a, pdf_text))
        if not useful:
            useful = [(pdfs[0], "")]
        main_pdf, main_text = useful[0]
        all_text = "\n\n".join(t for _, t in useful)
        sources.append((m["body"] + "\n\n" + all_text, _save_attachment(account_id, main_pdf),
                        None if all_text.strip() else main_pdf["data"], "application/pdf"))
    else:
        img = next((a for a in m["attachments"] if a["type"].startswith("image/") and len(a["data"]) > 20_000), None)
        sources.append((m["body"], _save_attachment(account_id, img) if img else None,
                        img["data"] if img else None, img["type"] if img else None))
    created = 0
    for text, att, fdata, ftype in sources:
        data = extract.extract(text, m["subject"], m["from"], m["date"], fdata, ftype)
        if data.get("amount_ttc") is not None and abs(data["amount_ttc"]) > 50_000:
            data["amount_ttc"] = data["amount_ht"] = data["vat"] = None  # montant absurde (n° de téléphone, référence…)
        if force_category:
            data["category"] = force_category
        else:
            if data.get("is_purchase") is False:
                continue
            if data.get("amount_ttc") is None and not att:
                continue  # pas de montant ni de pièce : on ignore
        if data.get("invoice_number") and conn.execute(
                "SELECT 1 FROM expenses WHERE invoice_number=? AND status!='ignore' AND message_id!=?",
                (data["invoice_number"], m["message_id"])).fetchone():
            continue  # même commande déjà importée (ex. e-mail d'origine + transfert « Fwd: »)
        cur = conn.execute(
            """INSERT OR IGNORE INTO expenses
               (account_id, message_id, email_subject, email_from, email_to, date, vendor, amount_ttc, amount_ht,
                vat, vat_rate, currency, category, invoice_number, payment_method, event_name, event_date, quantity, seats, attachment, extraction,
                amount_orig, fx_rate)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (account_id, m["message_id"], m["subject"], m["from"], m["to"][:200], data.get("date"), data.get("vendor"),
             data.get("amount_ttc"), data.get("amount_ht"), data.get("vat"), data.get("vat_rate"),
             data.get("currency") or "EUR", data.get("category"), data.get("invoice_number"),
             data.get("payment_method"), data.get("event_name"), data.get("event_date"), data.get("quantity"),
             json.dumps(data.get("seats") or [], ensure_ascii=False) if data.get("seats") else None,
             att or "", data.get("engine"), data.get("amount_orig"), data.get("fx_rate")),
        )
        created += cur.rowcount
    return created


def sync_account(account_id: int) -> dict:
    with db.get() as conn:
        acc = conn.execute("SELECT * FROM accounts WHERE id=?", (account_id,)).fetchone()
        if not acc:
            return {"error": "compte introuvable"}
        stats = {"lus": 0, "depenses": 0}
        try:
            imap = imaplib.IMAP4_SSL(acc["host"], acc["port"], timeout=60)
            imap.login(acc["username"], crypto.decrypt(acc["password_enc"]))
            typ, data = imap.select(f'"{acc["folder"]}"', readonly=True)
            if typ != "OK":
                raise RuntimeError(f"Dossier introuvable : {acc['folder']}")
            uv = imap.response("UIDVALIDITY")[1]
            m = re.search(rb"(\d+)", uv[0]) if uv and uv[0] else None
            uidvalidity = int(m.group(1)) if m else None
            last_uid = acc["last_uid"] if acc["uidvalidity"] in (None, uidvalidity) else 0
            if last_uid:
                typ, data = imap.uid("SEARCH", None, f"UID {last_uid + 1}:*")
            else:
                since = acc["since_date"] or (datetime.now() - timedelta(days=90)).date().isoformat()
                # marge d'un jour : le serveur est en UTC, Math est en Australie (UTC+10)
                since_imap = (datetime.fromisoformat(since) - timedelta(days=1)).strftime("%d-%b-%Y")
                typ, data = imap.uid("SEARCH", None, "SINCE", since_imap)
            uids = [int(u) for u in (data[0] or b"").split() if int(u) > last_uid][:MAX_PER_SYNC]
            max_uid = last_uid
            for uid in uids:
                typ, msg_data = imap.uid("FETCH", str(uid), "(BODY.PEEK[])")
                raw = next((p[1] for p in msg_data if isinstance(p, tuple)), None)
                if raw:
                    stats["lus"] += 1
                    stats["depenses"] += process_message(conn, account_id, parse_message(raw))
                max_uid = max(max_uid, uid)
                conn.commit()
            imap.logout()
            conn.execute("UPDATE accounts SET last_uid=?, uidvalidity=?, last_sync=datetime('now'), last_error=NULL WHERE id=?",
                         (max_uid, uidvalidity, account_id))
        except Exception as e:
            conn.execute("UPDATE accounts SET last_sync=datetime('now'), last_error=? WHERE id=?", (str(e)[:500], account_id))
            stats["error"] = str(e)
        return stats


def sync_all() -> dict:
    with db.get() as conn:
        ids = [r["id"] for r in conn.execute("SELECT id FROM accounts WHERE active=1")]
    return {i: sync_account(i) for i in ids}


def test_connection(host: str, port: int, username: str, password: str, folder: str) -> str | None:
    """Renvoie None si la connexion marche, sinon le message d'erreur."""
    try:
        imap = imaplib.IMAP4_SSL(host, port, timeout=30)
        imap.login(username, password)
        typ, _ = imap.select(f'"{folder}"', readonly=True)
        imap.logout()
        return None if typ == "OK" else f"Dossier introuvable : {folder}"
    except Exception as e:
        return str(e)


# ---------- Scanner : recherche par sujet ----------

def _search_term(imap, key: str, value: str) -> set[int]:
    """UID SEARCH <key> <value>, en UTF-8 si le texte contient des accents."""
    try:
        if value.isascii():
            typ, data = imap.uid("SEARCH", None, key, '"' + value.replace('"', "") + '"')
        else:
            imap.literal = value.encode("utf-8")
            typ, data = imap.uid("SEARCH", "CHARSET", "UTF-8", key)
    except imaplib.IMAP4.error:
        return set()
    if typ != "OK" or not data or not data[0]:
        return set()
    return {int(u) for u in data[0].split()}


NOISE = re.compile(r"welcome to|bienvenue|calendrier de l|newsletter|password|mot de passe|r[ée]servez|"
                   r"est en route|en pr[ée]paration|vous attend|a [ée]t[ée] r[ée]cup[ée]r[ée]e|exp[ée]di[ée]e|livraison|"
                   r"mis(es)? en vente|offre|promo|-\d+ ?%|newsletter|verify|v[ée]rifi", re.I)


BANK_SENDER = re.compile(r"soci[ée]t[ée]\s*g[ée]n[ée]rale|societegenerale|socgen|[@.]sg\.fr|particuliers\.sg|^\W*sg\W|\bsg\s*(?:<|$)|"
                         r"bnp\s*paribas|bnpparibas|cr[ée]dit\s*agricole|credit-agricole|\blcl\b|boursorama|boursobank|revolut|"
                         r"\bqonto\b|\bshine\b|\bn26\b|caisse\s*d.?[ée]pargne|caisse-epargne|banque\s*populaire|banquepopulaire|"
                         r"banque\s*postale|labanquepostale|\bhsbc\b|\bwise\.com|\blydia\b|sumeria|fortuneo|hello\s*bank|monabanq|"
                         r"cr[ée]dit\s*mutuel|creditmutuel|\bcic\.fr|americanexpress|\bbanque\b|\bbank\b", re.I)
BANK_SUBJECT = re.compile(r"relev[ée]s?\s+de\s+compte|e-?relev[ée]|virement|pr[ée]l[èe]vement|op[ée]ration\s+(?:carte|bancaire)|"
                          r"alerte\s+(?:solde|compte|carte)|votre\s+(?:carte|compte)\s+bancaire|code\s+de\s+s[ée]curit[ée]|"
                          r"authentification|3d\s*secure|\bsolde\b|d[ée]couvert|bank\s+statement|card\s+payment", re.I)


def is_bank(sender: str, subject: str = "") -> bool:
    """Mails de banque (SG, BNP, Revolut…) ou de relevé/opération bancaire : jamais un achat de billet."""
    return bool(BANK_SENDER.search(sender or "") or BANK_SUBJECT.search(subject or ""))


def purge_banks() -> list[tuple]:
    """Efface les dépenses déjà importées depuis un mail de banque. Renvoie (id, expéditeur, sujet) des lignes effacées."""
    with db.get() as c:
        rows = [(r["id"], r["email_from"], r["email_subject"]) for r in
                c.execute("SELECT id, email_from, email_subject FROM expenses WHERE account_id IS NOT NULL")
                if is_bank(r["email_from"], r["email_subject"])]
    db.delete_expenses([r[0] for r in rows])
    return rows


def is_noise(subject: str) -> bool:
    """Sujets qui ne sont jamais des achats de billets (pubs, comptes, suivi de colis)."""
    return bool(NOISE.search(subject or ""))


def _scan_folder(imap, acc) -> str:
    """Gmail : on cherche dans « Tous les messages » pour trouver aussi les mails archivés ou rangés
    sous un libellé (Billetterie, Tickets…). Les autres boîtes gardent leur dossier."""
    if "gmail" not in (acc["host"] or "") and "googlemail" not in (acc["host"] or ""):
        return acc["folder"]
    try:
        typ, boxes = imap.list()
        for b in boxes or []:
            line = b.decode("utf-8", "replace") if isinstance(b, bytes) else str(b)
            if "\\All" in line:
                m = re.search(r'"([^"]+)"\s*$', line) or re.search(r"(\S+)\s*$", line)
                if m:
                    return m.group(1)
    except Exception:
        pass
    return acc["folder"]


SKIP_FLAGS = ("\\Trash", "\\Junk", "\\Drafts", "\\Sent", "\\Noselect", "\\NonExistent")
SKIP_NAMES = re.compile(r"trash|corbeille|junk|spam|ind[ée]sirable|drafts?|brouillon|sent|envoy[ée]|deleted|supprim", re.I)


def _scan_folders(imap, acc) -> list[str]:
    """Dossiers où chercher : Gmail → « Tous les messages » ; autres boîtes → le dossier réglé puis tous les
    autres (Archive, sous-dossiers…), sauf corbeille, spam, brouillons et envoyés."""
    first = _scan_folder(imap, acc)
    if "gmail" in (acc["host"] or "") or "googlemail" in (acc["host"] or ""):
        return [first]
    out = [first]
    try:
        typ, boxes = imap.list()
        for b in boxes or []:
            line = b.decode("utf-8", "replace") if isinstance(b, bytes) else str(b)
            m = re.match(r'\((?P<flags>[^)]*)\)\s+(?:"[^"]*"|NIL)\s+(?P<name>.+)$', line)
            if not m:
                continue
            name = m.group("name").strip()
            name = name[1:-1] if name.startswith('"') and name.endswith('"') else name
            if any(f.lower() in m.group("flags").lower() for f in SKIP_FLAGS) or SKIP_NAMES.search(name) or name in out:
                continue
            out.append(name)
    except Exception:
        pass
    return out


def _split_uid(v) -> tuple[str | None, int]:
    """« 123 » (dossier par défaut) ou « 123@Archive »."""
    v = str(v)
    uid, _, folder = v.partition("@")
    return (folder or None), int(uid)


def scan(account_id: int, subjects: list[str], since: str | None = None, before: str | None = None,
         sender: str = "", limit: int = 500) -> dict:
    """Cherche les e-mails dont le sujet contient l'un des termes. Ne modifie rien, renvoie un aperçu."""
    with db.get() as conn:
        acc = conn.execute("SELECT * FROM accounts WHERE id=?", (account_id,)).fetchone()
        known = {r[0] for r in conn.execute("SELECT message_id FROM expenses WHERE account_id=?", (account_id,))}
        deleted = {r[0] for r in conn.execute("SELECT message_id FROM deleted_messages WHERE account_id=?", (account_id,))}
    if not acc:
        return {"error": "Boîte introuvable", "items": []}
    try:
        imap = imaplib.IMAP4_SSL(acc["host"], acc["port"], timeout=60)
        imap.login(acc["username"], crypto.decrypt(acc["password_enc"]))
        folders = _scan_folders(imap, acc)
        items, total = [], 0
        for fi, folder in enumerate(folders):
            typ, _ = imap.select(f'"{folder}"', readonly=True)
            if typ != "OK":
                if fi == 0:
                    raise RuntimeError(f"Dossier introuvable : {folder}")
                continue
            found: set[int] = set()
            for term in subjects:
                found |= _search_term(imap, "SUBJECT", term)
            if sender:
                found &= _search_term(imap, "FROM", sender)
            if found and (since or before):
                crit = []
                if since:
                    crit += ["SINCE", datetime.fromisoformat(since).strftime("%d-%b-%Y")]
                if before:
                    crit += ["BEFORE", (datetime.fromisoformat(before) + timedelta(days=1)).strftime("%d-%b-%Y")]
                typ, data = imap.uid("SEARCH", None, *crit)
                found &= {int(u) for u in (data[0] or b"").split()} if typ == "OK" else set()
            uids = sorted(found, reverse=True)
            total += len(uids)
            for uid in uids[:max(0, limit - len(items))]:
                typ, msg_data = imap.uid("FETCH", str(uid), "(BODY.PEEK[HEADER.FIELDS (SUBJECT FROM DATE MESSAGE-ID TO)])")
                raw = next((p[1] for p in msg_data if isinstance(p, tuple)), None)
                if not raw:
                    continue
                h = email.message_from_bytes(raw)
                try:
                    d = parsedate_to_datetime(h.get("Date")).date().isoformat()
                except Exception:
                    d = None
                mid = h.get("Message-ID") or ""
                if is_noise(_dh(h.get("Subject"))) or is_bank(_dh(h.get("From")), _dh(h.get("Subject"))):
                    total -= 1
                    continue
                items.append({"uid": str(uid) if fi == 0 else f"{uid}@{folder}", "folder": folder if fi else None,
                              "subject": _dh(h.get("Subject")), "from": _dh(h.get("From")),
                              "to": _addr_only(_dh(h.get("To"))), "date": d, "already": mid in known, "deleted": mid in deleted})
        items.sort(key=lambda i: i["date"] or "", reverse=True)
        imap.logout()
        return {"items": items, "total": total}
    except Exception as e:
        return {"error": str(e), "items": []}


def import_uids(account_id: int, uids: list, category: str = "Billetterie") -> dict:
    """Importe les e-mails choisis dans le scanner, sans repasser par la détection automatique."""
    stats = {"lus": 0, "depenses": 0}
    with db.get() as conn:
        acc = conn.execute("SELECT * FROM accounts WHERE id=?", (account_id,)).fetchone()
        try:
            imap = imaplib.IMAP4_SSL(acc["host"], acc["port"], timeout=60)
            imap.login(acc["username"], crypto.decrypt(acc["password_enc"]))
            default = _scan_folder(imap, acc)
            current = None
            for v in sorted(uids, key=lambda v: _split_uid(v)[0] or ""):
                folder, uid = _split_uid(v)
                folder = folder or default
                if folder != current:
                    imap.select(f'"{folder}"', readonly=True)
                    current = folder
                typ, msg_data = imap.uid("FETCH", str(uid), "(BODY.PEEK[])")
                raw = next((p[1] for p in msg_data if isinstance(p, tuple)), None)
                if raw:
                    stats["lus"] += 1
                    stats["depenses"] += process_message(conn, account_id, parse_message(raw), force_category=category, explicit=True)
                    conn.commit()
            imap.logout()
        except Exception as e:
            stats["error"] = str(e)
    db.set_setting("last_import", f"{stats['depenses']} billet(s) importé(s) sur {stats['lus']} e-mail(s)"
                   + (f" — erreur : {stats['error']}" if stats.get("error") else ""))
    return stats


# ---------- Relecture d'une dépense déjà importée ----------

def _fetch_anywhere(imap, acc, message_id: str):
    """Cherche le mail dans le dossier réglé puis dans les autres (Archive…)."""
    for folder in _scan_folders(imap, acc):
        if imap.select(f'"{folder}"', readonly=True)[0] != "OK":
            continue
        raw = _fetch_by_message_id(imap, message_id)
        if raw:
            return raw
    return None


def _fetch_by_message_id(imap, message_id: str):
    mid = message_id.strip()
    try:
        typ, data = imap.uid("SEARCH", None, "HEADER", "Message-ID", '"' + mid.replace('"', "") + '"')
    except imaplib.IMAP4.error:
        return None
    uids = (data[0] or b"").split() if typ == "OK" and data else []
    if not uids:
        return None
    typ, msg_data = imap.uid("FETCH", uids[-1].decode(), "(BODY.PEEK[])")
    return next((p[1] for p in msg_data if isinstance(p, tuple)), None)


def reextract(expense_ids: list[int]) -> dict:
    """Relit les e-mails d'origine et complète les dépenses : places, événement, montants manquants.
    Les champs déjà remplis à la main ne sont pas écrasés (sauf les places, recalculées si trouvées)."""
    stats = {"relus": 0, "maj": 0, "introuvables": 0}
    with db.get() as conn:
        rows = conn.execute(f"SELECT * FROM expenses WHERE id IN ({','.join('?' * len(expense_ids))}) AND account_id IS NOT NULL",
                            expense_ids).fetchall() if expense_ids else []
        by_acc: dict[int, list] = {}
        for r in rows:
            by_acc.setdefault(r["account_id"], []).append(r)
        for aid, items in by_acc.items():
            acc = conn.execute("SELECT * FROM accounts WHERE id=?", (aid,)).fetchone()
            if not acc:
                stats["introuvables"] += len(items)
                continue
            try:
                imap = imaplib.IMAP4_SSL(acc["host"], acc["port"], timeout=60)
                imap.login(acc["username"], crypto.decrypt(acc["password_enc"]))
                imap.select(f'"{_scan_folder(imap, acc)}"', readonly=True)
            except Exception as e:
                stats["error"] = str(e)
                continue
            for r in items:
                raw = _fetch_by_message_id(imap, r["message_id"]) or _fetch_anywhere(imap, acc, r["message_id"])
                if not raw:
                    stats["introuvables"] += 1
                    continue
                stats["relus"] += 1
                m = parse_message(raw)
                pdf_texts = [pdf_to_text(a["data"]) for a in m["attachments"]
                             if a["type"] == "application/pdf" or a["name"].lower().endswith(".pdf")]
                text = m["body"] + "\n\n" + "\n\n".join(pdf_texts)
                pdf = next((a for a in m["attachments"] if a["type"] == "application/pdf"), None)
                d = extract.extract(text, m["subject"], m["from"], m["date"],
                                    pdf["data"] if pdf and not "".join(pdf_texts).strip() else None,
                                    "application/pdf" if pdf else None)
                upd = {}
                if d.get("seats"):
                    upd["seats"] = json.dumps(d["seats"], ensure_ascii=False)
                for k in ("event_name", "event_date", "quantity", "amount_ttc", "amount_ht", "vat", "vat_rate",
                          "invoice_number", "payment_method"):
                    if r[k] in (None, "") and d.get(k) not in (None, ""):
                        upd[k] = d[k]
                if "amount_ttc" in upd and d.get("currency") and d["currency"] != "EUR":
                    upd.update(currency=d["currency"], amount_orig=d.get("amount_orig"), fx_rate=d.get("fx_rate"),
                               vat=None, vat_rate=None)
                if upd:
                    conn.execute(f"UPDATE expenses SET {', '.join(k + '=?' for k in upd)} WHERE id=?", (*upd.values(), r["id"]))
                    stats["maj"] += 1
                conn.commit()
            imap.logout()
    db.set_setting("last_reextract", f"{stats['maj']} billet(s) complété(s) sur {stats['relus']} relu(s)"
                   + (f", {stats['introuvables']} e-mail(s) introuvable(s)" if stats["introuvables"] else "")
                   + (f" — erreur : {stats['error']}" if stats.get("error") else ""))
    return stats


def message_view(raw: bytes) -> dict:
    """E-mail complet pour l'affichage : en-têtes, HTML (ou texte) et pièces jointes."""
    msg = email.message_from_bytes(raw)
    html, plain, atts = None, [], []
    for part in msg.walk():
        if part.is_multipart():
            continue
        ctype = part.get_content_type()
        fname = part.get_filename()
        disp = (part.get("Content-Disposition") or "").lower()
        payload = part.get_payload(decode=True) or b""
        if fname or disp.startswith("attachment"):
            atts.append({"name": _dh(fname) or "piece", "type": ctype, "size": len(payload)})
            continue
        if ctype not in ("text/html", "text/plain"):
            continue
        charset = part.get_content_charset() or "utf-8"
        try:
            txt = payload.decode(charset, errors="replace")
        except LookupError:
            txt = payload.decode("utf-8", errors="replace")
        if ctype == "text/html" and html is None:
            html = txt
        elif ctype == "text/plain":
            plain.append(txt)
    return {"subject": _dh(msg.get("Subject")), "from": _dh(msg.get("From")), "to": _dh(msg.get("To")),
            "date": _dh(msg.get("Date")), "html": html, "text": "\n".join(plain), "attachments": atts}


def attachment_by_index(raw: bytes, idx: int):
    msg = email.message_from_bytes(raw)
    i = 0
    for part in msg.walk():
        if part.is_multipart():
            continue
        fname = part.get_filename()
        if fname or (part.get("Content-Disposition") or "").lower().startswith("attachment"):
            if i == idx:
                return _dh(fname) or "piece", part.get_content_type(), part.get_payload(decode=True) or b""
            i += 1
    return None


def fetch_original(expense_id: int):
    """Va chercher l'e-mail d'origine d'une dépense dans sa boîte (lecture seule, sans le marquer lu)."""
    with db.get() as conn:
        r = conn.execute("SELECT e.message_id, a.* FROM expenses e JOIN accounts a ON a.id=e.account_id WHERE e.id=?",
                         (expense_id,)).fetchone()
    if not r or not r["message_id"]:
        return None, "Cette dépense n'a pas d'e-mail d'origine (saisie à la main)."
    acc = dict(r)
    try:
        imap = imaplib.IMAP4_SSL(acc["host"], acc["port"], timeout=60)
        imap.login(acc["username"], crypto.decrypt(acc["password_enc"]))
        raw = _fetch_anywhere(imap, acc, r["message_id"])
        imap.logout()
    except Exception as e:
        return None, f"Connexion à la boîte impossible : {e}"
    if not raw:
        return None, "E-mail introuvable dans la boîte (supprimé ou déplacé ?)."
    return raw, None
