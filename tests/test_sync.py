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
        r = cl.get("/"); assert r.status_code == 200 and "Compta tickets" in r.text
        assert cl.get("/comptes").status_code == 200
        r = cl.post("/nouvelle", data={"texte": "Boulangerie Paul\n04/12/2026\nTotal TTC 8,40 €"})
        assert r.status_code == 200 and "8.4" in r.text
        csv = cl.get("/export.csv").text
        assert "Fournisseur" in csv and "8,40" in csv
        assert cl.get("/piece/../../etc/passwd").status_code == 404
