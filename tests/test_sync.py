import os, sys, tempfile
from email.message import EmailMessage
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp())
os.environ["USE_CLAUDE"] = "0"
from cryptography.fernet import Fernet
os.environ.setdefault("SECRET_KEY", Fernet.generate_key().decode())
os.environ.setdefault("APP_PASSWORD", "test")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import config
config.SECRET_KEY = os.environ["SECRET_KEY"]; config.APP_PASSWORD = "test"; config.USE_CLAUDE = False
from app import crypto, db, imap_sync


def _pdf_bytes():
    from reportlab.pdfgen import canvas
    import io
    buf = io.BytesIO(); c = canvas.Canvas(buf)
    for i, line in enumerate(["LDLC.com", "Facture N° F998877", "Date : 02/12/2026", "Total HT 250,00", "TVA 20% 50,00", "Total TTC 300,00 EUR"]):
        c.drawString(72, 750 - i * 20, line)
    c.save(); return buf.getvalue()


def _mails():
    m1 = EmailMessage(); m1["From"] = "LDLC <factures@ldlc.com>"; m1["To"] = "achat1@mondomaine.fr"
    m1["Subject"] = "Votre facture"; m1["Date"] = "Wed, 02 Dec 2026 10:00:00 +0100"; m1["Message-ID"] = "<a1@x>"
    m1.set_content("Bonjour, veuillez trouver votre facture en pièce jointe.")
    m1.add_attachment(_pdf_bytes(), maintype="application", subtype="pdf", filename="Facture_F998877.pdf")
    m2 = EmailMessage(); m2["From"] = "Newsletter <news@shop.fr>"; m2["To"] = "achat1@mondomaine.fr"
    m2["Subject"] = "Nos nouveautés"; m2["Message-ID"] = "<a2@x>"; m2.set_content("Découvrez la collection.")
    m3 = EmailMessage(); m3["From"] = "Ticketmaster <noreply@ticketmaster.fr>"; m3["To"] = "achat2@mondomaine.fr"
    m3["Subject"] = "Confirmation de commande"; m3["Date"] = "Thu, 03 Dec 2026 18:00:00 +0100"; m3["Message-ID"] = "<a3@x>"
    m3.set_content("plain"); m3.add_alternative("<html><body><table><tr><td>Total TTC</td><td>89,50&nbsp;€</td></tr></table><p>Commande n° TM-55AB</p></body></html>", subtype="html")
    return {101: m1.as_bytes(), 102: m2.as_bytes(), 103: m3.as_bytes()}


class FakeIMAP:
    mails = None
    def __init__(self, host, port, timeout=None): pass
    def login(self, u, p): assert p == "secret"
    def select(self, folder, readonly=False): return "OK", [b"3"]
    def response(self, code): return code, [b"777"]
    def uid(self, cmd, *args):
        if cmd == "SEARCH": return "OK", [b" ".join(str(u).encode() for u in self.mails)]
        return "OK", [(b"x", self.mails[int(args[0])]), b")"]
    def logout(self): pass


def test_full_sync(monkeypatch):
    FakeIMAP.mails = _mails()
    monkeypatch.setattr(imap_sync.imaplib, "IMAP4_SSL", FakeIMAP)
    db.init()
    with db.get() as c:
        c.execute("INSERT INTO accounts (label,host,username,password_enc) VALUES ('t','h','u',?)", (crypto.encrypt("secret"),))
        aid = c.execute("SELECT last_insert_rowid()").fetchone()[0]
    s = imap_sync.sync_account(aid)
    assert s == {"lus": 3, "depenses": 2}, s
    with db.get() as c:
        rows = {r["vendor"]: dict(r) for r in c.execute("SELECT * FROM expenses")}
        acc = c.execute("SELECT * FROM accounts WHERE id=?", (aid,)).fetchone()
    assert rows["LDLC"]["amount_ttc"] == 300.0 and rows["LDLC"]["vat"] == 50.0 and rows["LDLC"]["date"] == "2026-12-02"
    assert rows["LDLC"]["attachment"].endswith(".pdf") and rows["LDLC"]["category"] == "Matériel informatique"
    assert rows["Ticketmaster"]["amount_ttc"] == 89.5 and rows["Ticketmaster"]["email_to"] == "achat2@mondomaine.fr"
    assert rows["Ticketmaster"]["category"] == "Billetterie" and rows["Ticketmaster"]["invoice_number"] == "TM-55AB"
    assert acc["last_uid"] == 103 and acc["uidvalidity"] == 777
    # seconde relève : rien de nouveau, pas de doublon
    FakeIMAP.mails = {}
    assert imap_sync.sync_account(aid) == {"lus": 0, "depenses": 0}


def test_web(monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app
    with TestClient(app) as cl:
        assert cl.get("/", follow_redirects=False).status_code == 303
        assert cl.post("/login", data={"password": "bad"}).status_code == 401
        cl.post("/login", data={"password": "test"})
        r = cl.post("/nouvelle", data={"texte": "Boulangerie Paul\n04/12/2026\nTotal TTC 8,40 €"})
        assert r.status_code == 200 and "8.4" in r.text
        eid = int(str(r.url).rstrip("/").split("/")[-1])
        # revente d'un billet
        with db.get() as c:
            c.execute("""INSERT INTO expenses (message_id, date, vendor, amount_ttc, amount_ht, vat, vat_rate, category,
                         event_name, event_date, quantity, status) VALUES ('x9','2026-11-20','Ticketmaster',200,181.82,18.18,10,
                         'Billetterie','Angèle - Accor Arena','2027-03-14',2,'valide')""")
            tid = c.execute("SELECT last_insert_rowid()").fetchone()[0]
        r = cl.post(f"/depense/{tid}", data={"date": "2026-11-20", "vendor": "Ticketmaster", "amount_ttc": "200", "amount_ht": "181,82",
                    "vat": "18,18", "vat_rate": "10", "category": "Billetterie", "event_name": "Angèle - Accor Arena",
                    "event_date": "2027-03-14", "quantity": "2", "resale_price": "320", "resale_fees": "20", "sold_at": "2026-12-01"})
        assert r.status_code == 200
        r = cl.post(f"/depense/{tid}", data={"date": "2026-11-20", "vendor": "Ticketmaster", "amount_ttc": "200", "category": "Billetterie",
                    "amount_ht": "181,82", "vat": "18,18", "vat_rate": "10", "event_date": "2027-03-14", "quantity": "2",
                    "resale_price": "320", "resale_fees": "20", "sold_at": "2026-12-01", "event_name": "Angèle - Accor Arena",
                    "seat_categorie": ["Cat 1", "Cat 1"], "seat_bloc": ["K", "K"], "seat_rang": ["12", "12"],
                    "seat_place": ["45", "46"], "seat_porte": ["D", ""]})
        assert "Place 46" in cl.get("/billets?vue=vendus").text
        assert "Bloc K" in cl.get("/export.csv").text
        for url in ["/", "/?periode=mois", "/?periode=trimestre", "/?periode=annee", "/?periode=tout", "/depenses",
                    "/depenses?status=a_valider&q=Paul", f"/depense/{eid}", f"/depense/{tid}", "/billets", "/billets?vue=vendus",
                    "/billets?vue=invendus", "/billets?vue=passes", "/compta", "/compta?annee=2026&par=mois", "/reglages",
                    "/reglages?tab=apparence", "/reglages?tab=app", "/reglages?tab=ia", "/reglages?tab=securite", "/nouvelle", "/api/statut", "/scanner"]:
            r = cl.get(url)
            assert r.status_code == 200, url
        assert "100" in cl.get("/billets?vue=vendus").text  # marge 320-20-200
        csv = cl.get("/export.csv").text
        assert "Fournisseur" in csv and "8,40" in csv and "100,00" in csv
        j = cl.get("/compta/journal.csv?annee=2026").text
        assert "607;" in j and "44566;" in j and "401;" in j and "200,00" in j
        assert "18,18" in cl.get("/compta/tva.csv?annee=2026").text
        cl.post("/depenses/valider", data={"ids": [str(eid)], "action": "valide"})
        with db.get() as c:
            assert c.execute("SELECT status FROM expenses WHERE id=?", (eid,)).fetchone()[0] == "valide"
        # PWA
        assert cl.get("/manifest.webmanifest").json()["display"] == "standalone"
        assert cl.get("/sw.js").status_code == 200 and cl.get("/static/icons/icon-512.png").status_code == 200
        assert cl.get("/piece/../../etc/passwd").status_code == 404
        # changement de mot de passe
        assert "incorrect" in cl.post("/reglages/mot-de-passe", data={"current": "x", "new": "a" * 12, "confirm": "a" * 12}).text
        cl.post("/reglages/mot-de-passe", data={"current": "test", "new": "nouveau-mdp-123", "confirm": "nouveau-mdp-123"})
        cl.get("/logout")
        assert cl.post("/login", data={"password": "test"}).status_code == 401
        assert cl.post("/login", data={"password": "nouveau-mdp-123"}).status_code == 200


class FakeIMAPById(FakeIMAP):
    def uid(self, cmd, *args):
        if cmd == "SEARCH":
            if "Message-ID" in args:
                mid = args[-1].strip('"')
                hits = [u for u, raw in self.mails.items() if mid.encode() in raw]
                return "OK", [b" ".join(str(u).encode() for u in hits)]
            return "OK", [b" ".join(str(u).encode() for u in self.mails)]
        return "OK", [(b"x", self.mails[int(args[0])]), b")"]
    def list(self):
        return "OK", [b'(\\HasNoChildren) "/" "INBOX"']


def test_mail_et_suppression(monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app
    FakeIMAPById.mails = _mails()
    monkeypatch.setattr(imap_sync.imaplib, "IMAP4_SSL", FakeIMAPById)
    db.init()
    with db.get() as c:
        c.execute("INSERT INTO accounts (label,host,username,password_enc) VALUES ('m','h','u',?)", (crypto.encrypt("secret"),))
        aid = c.execute("SELECT last_insert_rowid()").fetchone()[0]
    assert imap_sync.sync_account(aid)["depenses"] == 2
    with db.get() as c:
        ldlc = c.execute("SELECT id FROM expenses WHERE account_id=? AND vendor='LDLC'", (aid,)).fetchone()[0]
        tm = c.execute("SELECT id FROM expenses WHERE account_id=? AND vendor='Ticketmaster'", (aid,)).fetchone()[0]
    with TestClient(app) as cl:
        for pw in ("test", "nouveau-mdp-123"):
            if cl.post("/login", data={"password": pw}).status_code == 200:
                break
        r = cl.get(f"/depense/{tm}/mail")
        assert r.status_code == 200 and "Confirmation de commande" in r.text and "srcdoc=" in r.text and "TM-55AB" in r.text
        assert "<script" not in r.text.split("srcdoc=")[1].split("></iframe>")[0]
        r = cl.get(f"/depense/{ldlc}/mail")
        assert "Facture_F998877.pdf" in r.text
        p = cl.get(f"/depense/{ldlc}/mail/piece/0")
        assert p.status_code == 200 and p.content[:4] == b"%PDF"
        # supprimer = effacé de l'app, e-mail mémorisé pour ne pas être réimporté
        cl.post("/depenses/valider", data={"ids": [str(tm)], "action": "ignore"})
    with db.get() as c:
        assert not c.execute("SELECT 1 FROM expenses WHERE id=?", (tm,)).fetchone()
        assert db.is_deleted(c, aid, "<a3@x>")
        c.execute("UPDATE accounts SET last_uid=0 WHERE id=?", (aid,))
    assert imap_sync.sync_account(aid)["depenses"] == 0  # pas réimporté par la relève
    assert imap_sync.import_uids(aid, [103], "Billetterie")["depenses"] == 1  # réimport volontaire possible
