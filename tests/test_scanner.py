import os, sys, tempfile
from email.message import EmailMessage
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp())
os.environ["USE_CLAUDE"] = "0"
from cryptography.fernet import Fernet
os.environ.setdefault("SECRET_KEY", Fernet.generate_key().decode())
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import config
config.SECRET_KEY = os.environ["SECRET_KEY"]; config.USE_CLAUDE = False
from app import crypto, db, imap_sync


def _mail(uid, subject, sender, body, date="Mon, 02 Nov 2026 10:00:00 +0100"):
    m = EmailMessage(); m["From"] = sender; m["To"] = f"achat{uid}@seatside.net"; m["Subject"] = subject
    m["Date"] = date; m["Message-ID"] = f"<s{uid}@x>"; m.set_content(body)
    return m.as_bytes()


MAILS = {
    1: _mail(1, "Vos billets pour Orelsan", "Ticketmaster <noreply@ticketmaster.fr>", "Commande 123. 2 billets. Montant total : 110,00 €"),
    # pas de montant ni de mot-clé d'achat : ignoré par la relève auto, importé par le scanner
    2: _mail(2, "Vos e-billets sont prêts", "Dice <hello@dice.fm>", "Tes billets sont dans l'app."),
    3: _mail(3, "Newsletter de la semaine", "Shop <news@shop.fr>", "Promo"),
    4: _mail(4, "Réservation confirmée : Angèle", "See Tickets <no@seetickets.com>", "Total 89,00 €"),
}


class FakeIMAP:
    literal = None
    def __init__(self, *a, **k): pass
    def login(self, u, p): pass
    def select(self, f, readonly=False): return "OK", [b"4"]
    def response(self, c): return c, [b"1"]
    def logout(self): pass
    def uid(self, cmd, *args):
        import email as em
        if cmd == "SEARCH":
            args = [a for a in args if a is not None]
            if args[:2] == ["CHARSET", "UTF-8"]:
                key, val = args[2], self.literal.decode()
            else:
                key, val = args[0], args[1].strip('"') if len(args) > 1 else ""
            out = []
            for u, raw in MAILS.items():
                h = em.message_from_bytes(raw)
                from email.header import decode_header, make_header
                if key == "SUBJECT" and val.lower() in str(make_header(decode_header(h["Subject"]))).lower(): out.append(u)
                elif key == "FROM" and val.lower() in h["From"].lower(): out.append(u)
                elif key in ("SINCE", "BEFORE"): out.append(u)
                elif key == "HEADER" and args[2].strip('"') == h["Message-ID"]: out.append(u)
            return "OK", [" ".join(map(str, out)).encode()]
        u = int(args[0])
        if "HEADER.FIELDS" in args[1]:
            raw = MAILS[u].split(b"\n\n")[0] + b"\n\n"
            return "OK", [(b"x", raw), b")"]
        return "OK", [(b"x", MAILS[u]), b")"]


def test_scan_and_import(monkeypatch):
    monkeypatch.setattr(imap_sync.imaplib, "IMAP4_SSL", FakeIMAP)
    db.init()
    with db.get() as c:
        c.execute("INSERT INTO accounts (label,host,username,password_enc) VALUES ('s','h','u',?)", (crypto.encrypt("p"),))
        aid = c.execute("SELECT last_insert_rowid()").fetchone()[0]
    r = imap_sync.scan(aid, ["billets", "Réservation"], "2026-01-01", None, "")
    assert r.get("error") is None, r
    assert sorted(i["uid"] for i in r["items"]) == ["1", "2", "4"]
    r2 = imap_sync.scan(aid, ["billets"], None, None, "dice")
    assert [i["uid"] for i in r2["items"]] == ["2"]
    s = imap_sync.import_uids(aid, [1, 2, 4])
    assert s == {"lus": 3, "depenses": 3}, s
    with db.get() as c:
        rows = {r["message_id"]: dict(r) for r in c.execute("SELECT * FROM expenses WHERE account_id=?", (aid,))}
    assert all(r["category"] == "Billetterie" for r in rows.values())
    assert rows["<s1@x>"]["amount_ttc"] == 110.0 and rows["<s1@x>"]["quantity"] == 2
    assert rows["<s2@x>"]["amount_ttc"] is None  # importé quand même, montant à compléter
    # second scan : marqués « déjà importé », et ré-import sans doublon
    r3 = imap_sync.scan(aid, ["billets", "Réservation"])
    assert all(i["already"] for i in r3["items"])
    assert imap_sync.import_uids(aid, [1])["depenses"] == 0


def test_subject_rules_in_auto_sync(monkeypatch):
    db.init()
    db.set_setting("subject_rules", "e-billets")
    with db.get() as c:
        n = imap_sync.process_message(c, 1, imap_sync.parse_message(_mail(9, 'Tes e-billets Dice', 'Dice <a@dice.fm>', 'Dans l app.')))
        n3 = imap_sync.process_message(c, 1, imap_sync.parse_message(MAILS[3]))
    assert n == 1 and n3 == 0
    db.set_setting("subject_rules", "")


def test_reextract_seats(monkeypatch):
    monkeypatch.setattr(imap_sync.imaplib, "IMAP4_SSL", FakeIMAP)
    db.init()
    MAILS[5] = _mail(5, "Vos billets Coldplay", "Ticketmaster <n@ticketmaster.fr>",
                     "Coldplay - Stade de France\nCatégorie : Catégorie 2\nBloc : 214\nRang : 8\nPlaces : 12 à 13\nTotal TTC 190,00 €")
    with db.get() as c:
        c.execute("INSERT INTO accounts (label,host,username,password_enc) VALUES ('r','h','u',?)", (crypto.encrypt("p"),))
        aid = c.execute("SELECT last_insert_rowid()").fetchone()[0]
        c.execute("INSERT INTO expenses (account_id,message_id,category,amount_ttc,status,attachment) VALUES (?,?,?,?,?,?)",
                  (aid, "<s5@x>", "Billetterie", 190.0, "valide", ""))
        eid = c.execute("SELECT last_insert_rowid()").fetchone()[0]
    st = imap_sync.reextract([eid])
    assert st["relus"] == 1 and st["maj"] == 1, st
    import json
    with db.get() as c:
        r = c.execute("SELECT * FROM expenses WHERE id=?", (eid,)).fetchone()
    seats = json.loads(r["seats"])
    assert [s["place"] for s in seats] == ["12", "13"] and seats[0]["bloc"] == "214" and seats[0]["rang"] == "8"
    assert r["quantity"] == 2 and r["amount_ttc"] == 190.0


def test_gmail_tous_les_messages():
    from app import imap_sync

    class I:
        def list(self):
            return "OK", [b'(\\HasNoChildren) "/" "INBOX"', b'(\\All \\HasNoChildren) "/" "[Gmail]/Tous les messages"']
    assert imap_sync._scan_folder(I(), {"host": "imap.gmail.com", "folder": "INBOX"}) == "[Gmail]/Tous les messages"
    assert imap_sync._scan_folder(I(), {"host": "imap.fastmail.com", "folder": "INBOX"}) == "INBOX"


def test_une_ligne_par_mail_et_pas_de_doublon(monkeypatch):
    db.init()
    with db.get() as c:
        c.execute("INSERT INTO accounts (label, host, port, username, password_enc, folder) VALUES ('t','h',993,'u','x','INBOX')")
        acc = c.execute("SELECT MAX(id) FROM accounts").fetchone()[0]
    texts = {"billet.pdf": "E-BILLET Commande n° 777123 Total : 150,00 €", "CGV.pdf": "Conditions générales de vente ... Total 150,00 €"}
    monkeypatch.setattr(imap_sync, "pdf_to_text", lambda data: texts[data.decode()])
    def msg(mid, subject):
        return {"message_id": mid, "subject": subject, "from": "Ticketmaster <noreply@ticketmaster.fr>", "to": "a@x.fr",
                "date": "2026-11-02", "body": "Confirmation de votre commande 777123",
                "attachments": [{"name": n, "type": "application/pdf", "data": n.encode()} for n in texts]}
    with db.get() as c:
        n1 = imap_sync.process_message(c, acc, msg("<o1@x>", "Confirmation de votre commande 777123"), "Billetterie")
        n2 = imap_sync.process_message(c, acc, msg("<f1@x>", "Fwd: Confirmation de votre commande 777123"), "Billetterie")
        rows = c.execute("SELECT attachment FROM expenses WHERE account_id=?", (acc,)).fetchall()
    assert (n1, n2) == (1, 0) and len(rows) == 1 and "billet" in rows[0][0]


def test_cgv_et_numero_dans_le_sujet():
    from app import extract
    assert imap_sync.is_annex_pdf("15264418b24f4c52__CGV_defaut.pdf", "")
    assert not imap_sync.is_annex_pdf("eTicket_463963413.pdf", "Billet n°1")
    assert extract._order_from_subject("Fwd: Order Confirmation 451899977") == "451899977"
    assert extract._order_from_subject("Confirmation de votre commande 459878875") == "459878875"


def test_scan_tous_les_dossiers(monkeypatch):
    """Fastmail : un mail rangé dans Archive est trouvé et importé ; corbeille et spam sont ignorés."""
    from email.message import EmailMessage
    m = EmailMessage(); m["From"] = "Ticketmaster <no-reply@email.ticketmaster.co.uk>"; m["To"] = "ohm.setts.1d@icloud.com"
    m["Subject"] = "You're in! Your TYSON FURY V ANTHONY JOSHUA ticket confirmation"; m["Date"] = "Fri, 09 Oct 2026 10:00:00 +0100"
    m["Message-ID"] = "<fury@x>"; m.set_content("Order number: 12-34567/LON\nTYSON FURY V ANTHONY JOSHUA\nFri 11 Dec 2026\nTotal £150.00")
    raw = m.as_bytes()
    boxes = {"INBOX": {}, "Archive": {7: raw}, "Trash": {9: raw}}

    class Multi:
        def __init__(self, *a, **k): self.cur = None
        def login(self, u, p): pass
        def logout(self): pass
        def list(self):
            return "OK", [b'(\\HasNoChildren) "/" INBOX', b'(\\HasNoChildren \\Archive) "/" Archive', b'(\\HasNoChildren \\Trash) "/" Trash']
        def select(self, f, readonly=False):
            self.cur = f.strip('"'); return ("OK", [b"1"]) if self.cur in boxes else ("NO", [b""])
        def uid(self, cmd, *args):
            mails = boxes[self.cur]
            if cmd == "SEARCH":
                args = [a for a in args if a is not None]
                if args[:2] == ["CHARSET", "UTF-8"]:
                    return "OK", [" ".join(str(u) for u in mails).encode()]
                if args[0] == "SUBJECT":
                    return "OK", [" ".join(str(u) for u, r in mails.items() if args[1].strip('"').lower() in r.decode().lower()).encode()]
                return "OK", [" ".join(str(u) for u in mails).encode()]
            return "OK", [(b"x", mails[int(args[0])]), b")"]

    monkeypatch.setattr(imap_sync.imaplib, "IMAP4_SSL", Multi)
    from app import fx as _fx; monkeypatch.setattr(_fx, "rate_to_eur", lambda c, d: (1.2, True), raising=False)
    with db.get() as c:
        c.execute("INSERT INTO accounts (label, host, port, username, password_enc, folder) VALUES ('f','imap.fastmail.com',993,'u',?,'INBOX')", (crypto.encrypt("p"),))
        aid = c.execute("SELECT max(id) FROM accounts").fetchone()[0]
    r = imap_sync.scan(aid, ["Fury"])
    assert [i["uid"] for i in r["items"]] == ["7@Archive"] and r["items"][0]["folder"] == "Archive"
    st = imap_sync.import_uids(aid, ["7@Archive"])
    assert st["depenses"] == 1, st
