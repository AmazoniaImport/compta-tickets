import os, sys, tempfile
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp())
os.environ["USE_CLAUDE"] = "0"
from cryptography.fernet import Fernet
os.environ.setdefault("SECRET_KEY", Fernet.generate_key().decode())
os.environ.setdefault("APP_PASSWORD", "test")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import config
config.SECRET_KEY = os.environ["SECRET_KEY"]; config.APP_PASSWORD = "test"; config.USE_CLAUDE = False
from app import alerts, db, extract, imap_sync, sales

VIAGOGO = """Merci d'avoir confirmé votre vente de billets pour Tyson Fury vs Anthony Joshua sur viagogo.

Numéro de commande: 661500665
Mode de livraison: Billets au format mobile
Billets: Bloc U31, Rang 18, (2 Billets)
Événement: Tyson Fury vs Anthony Joshua
Lieu: Principality Stadium (Millennium Stadium)
Date: vendredi, décembre 11, 2026 | 17:00
Date limite pour l'envoi: jeudi, décembre 10, 2026 | 17:00 UTC
Nombre de billets: 2
Prix par billet: 70,32 €
Remboursement des frais d'expédition: 0,00 €
Montant Total: 140,64 €
"""


def test_extract_sale_viagogo():
    s = extract.extract_sale(VIAGOGO, "Votre vente", "viagogo <automated@viagogo.com>", "2026-12-08T09:00:00")
    assert s["platform"] == "viagogo" and s["order"] == "661500665"
    assert s["event_name"] == "Tyson Fury vs Anthony Joshua" and s["event_date"] == "2026-12-11"
    assert s["quantity"] == 2 and s["price_each"] == 70.32 and s["total"] == 140.64
    assert s["seats"] == [{"bloc": "U31", "rang": "18"}]


def test_mail_kind():
    assert extract.mail_kind("Vente confirmée", VIAGOGO) == "sale"
    assert extract.mail_kind("Vos billets ont été vendus !") == "sale"
    assert extract.mail_kind("Vos billets ont été mis en vente") == "listing"
    assert extract.mail_kind("Vos billets définitifs sont disponibles") == "ready"
    assert extract.mail_kind("Confirmation de commande", "Merci pour votre achat") is None
    assert extract.parse_long_date("Friday, December 11, 2026") == "2026-12-11"
    assert extract.parse_long_date("11 décembre 2026") == "2026-12-11"


def _setup():
    db.init()
    with db.get() as c:
        c.execute("DELETE FROM expenses"); c.execute("DELETE FROM sales"); c.execute("DELETE FROM alerts_sent")
        c.execute("""INSERT INTO expenses (account_id, message_id, email_subject, date, amount_ttc, category, event_name, event_date, quantity, seats)
                     VALUES (NULL,'<buy1@x>','Booking confirmation','2026-11-01',100,'Billetterie','Fury v Joshua Principality','2026-12-11',2,
                     '[{"bloc":"U31","rang":"18","place":"1"},{"bloc":"U31","rang":"18","place":"2"}]')""")
        c.execute("""INSERT INTO expenses (account_id, message_id, email_subject, date, amount_ttc, category, event_name, event_date, quantity)
                     VALUES (NULL,'<buy2@x>','Order','2026-11-02',80,'Billetterie','Celine Dion BST Hyde Park','2027-07-04',2)""")


def test_vente_rattachee_au_billet():
    _setup()
    m = {"message_id": "<sale1@x>", "subject": "Vente confirmée", "from": "viagogo <a@viagogo.com>", "to": "x",
         "date": "2026-12-08T09:00:00", "body": VIAGOGO, "attachments": []}
    with db.get() as c:
        assert imap_sync.process_message(c, 1, m) == 0  # pas de dépense d'achat
        assert c.execute("SELECT COUNT(*) FROM expenses").fetchone()[0] == 2
        e = c.execute("SELECT * FROM expenses WHERE message_id='<buy1@x>'").fetchone()
        assert e["resale_price"] == 140.64 and e["resale_platform"] == "viagogo" and e["sold_at"] == "2026-12-08"
        # même e-mail relu : pas de doublon
        imap_sync.process_message(c, 1, dict(m, message_id="<sale1-fwd@x>"))
        assert c.execute("SELECT COUNT(*) FROM sales").fetchone()[0] == 1
        sid = c.execute("SELECT id FROM sales").fetchone()[0]
        sales.link(c, sid, None)
        assert c.execute("SELECT resale_price FROM expenses WHERE message_id='<buy1@x>'").fetchone()[0] is None


def test_alertes_discord(monkeypatch):
    _setup()
    sent = []
    monkeypatch.setattr(alerts, "webhook", lambda: "https://discord.com/api/webhooks/1/abc")
    monkeypatch.setattr(alerts, "post", lambda url, content: sent.append(content))
    with db.get() as c:
        sales.record(c, 1, {"message_id": "<s@x>", "subject": "Vente", "from": "viagogo <a@viagogo.com>",
                            "date": "2026-12-08", "body": VIAGOGO})
        c.execute("UPDATE expenses SET event_date='2026-12-20', resale_price=NULL WHERE message_id='<buy2@x>'")
    r = alerts.run(today="2026-12-08")
    assert r["sent"] == 2 and len(sent) == 1
    assert "Vendu" in sent[0] and "J-12" in sent[0]
    assert alerts.run(today="2026-12-08")["sent"] == 0  # une seule fois
    assert alerts.run(today="2026-12-14")["sent"] == 1  # passe à J-6


def test_banques_ecartees():
    from app import imap_sync
    assert imap_sync.is_bank("SG <noreply@particuliers.sg.fr>", "Votre opération carte")
    assert imap_sync.is_bank("Société Générale <info@societegenerale.fr>", "Paiement de 120,00 €")
    assert imap_sync.is_bank("Revolut <no-reply@revolut.com>", "Payment")
    assert imap_sync.is_bank("x <a@b.fr>", "Votre relevé de compte")
    assert not imap_sync.is_bank("Ticketmaster UK <customer_support@email.ticketmaster.co.uk>", "You're in! Your American Express presents BST order confirmation")
    assert not imap_sync.is_bank("viagogo <automated@viagogo.com>", "Vente confirmée")
    m = {"message_id": "<sg@x>", "subject": "Paiement par carte", "from": "SG <alertes@sg.fr>", "to": "x",
         "date": "2026-12-08", "body": "Paiement carte 45,00 € chez TICKETMASTER", "attachments": []}
    with db.get() as c:
        assert imap_sync.process_message(c, 1, m) == 0


def test_seatiks_api(monkeypatch):
    from app import seatiks
    _setup()
    sale = {"object": "sale", "id": "u-1", "short_id": "SK123", "mode": "live", "marketplace": "StubHub", "status": "awaiting_delivery",
            "event": {"name": "Tyson Fury vs Anthony Joshua", "start_date": "2026-12-11T17:00:00+00:00", "venue": "Principality Stadium", "city": "Cardiff"},
            "section": "U31", "row": "18", "first_seat": "1", "quantity": 2,
            "payout": {"unit_amount": 80.0, "total_amount": 160.0, "currency": "EUR"}, "created_at": "2026-12-08T10:00:00Z"}
    pages = [{"object": "list", "data": [sale, dict(sale, id="t-1", mode="test")], "has_more": False, "next_cursor": None}]
    monkeypatch.setattr(seatiks, "key", lambda: "stk_live_x")
    monkeypatch.setattr(seatiks, "_get", lambda path, k, params=None: pages[0])
    assert seatiks.sync()["new"] == 1
    with db.get() as c:
        e = c.execute("SELECT * FROM expenses WHERE message_id='<buy1@x>'").fetchone()
        assert e["resale_price"] == 160.0 and e["resale_platform"] == "Seatiks"
    assert seatiks.sync()["same"] == 1  # relu : pas de doublon
    pages[0] = dict(pages[0], data=[dict(sale, status="cancelled", cancelled_at="2026-12-09T10:00:00Z")])
    assert seatiks.sync()["cancelled"] == 1
    with db.get() as c:
        assert c.execute("SELECT resale_price FROM expenses WHERE message_id='<buy1@x>'").fetchone()[0] is None
