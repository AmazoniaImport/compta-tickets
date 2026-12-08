import os, sys, tempfile
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp())
os.environ["USE_CLAUDE"] = "0"
os.environ["COOKIE_SECURE"] = "0"
from cryptography.fernet import Fernet
os.environ.setdefault("SECRET_KEY", Fernet.generate_key().decode())
os.environ.setdefault("APP_PASSWORD", "test")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import config
config.SECRET_KEY = os.environ["SECRET_KEY"]; config.APP_PASSWORD = "test"; config.USE_CLAUDE = False
from app import db, seatiks

EV = {"id": "123", "name": "Tyson Fury vs Anthony Joshua", "start_date": "2026-12-11T17:00:00+00:00", "venue": "Principality Stadium",
      "city": "Cardiff", "listable": True, "sections": [{"key": "1:U31", "category": "Upper", "name": "U31"}, {"key": "1:L1", "category": "Lower", "name": "L1"}]}
LST = {"id": "l-1", "short_id": "L1", "event": EV, "section": {"key": "1:U31", "name": "U31"}, "row": "18", "first_seat": "1", "quantity": 2,
       "price": {"amount": 180, "currency": "EUR"}, "status": "published", "internal_note": "compta#1", "inventory_version": 3,
       "distribution": {"published_count": 4, "error_count": 0}, "transfer_method": "External Transfer"}
calls = []


def fake(method, path, k=None, params=None, body=None, files=None):
    calls.append((method, path, params, body, [f[0] for f in files or []]))
    if path == "/v1/events":
        return {"data": [EV]}
    if path == "/v1/events/123":
        return EV
    if path == "/v1/platforms":
        return {"data": [{"id": "stubhub", "label": "StubHub", "available": True}, {"id": "ticombo", "label": "Ticombo", "available": True}]}
    if path == "/v1/listings" and method == "POST":
        return {"data": [{"index": 0, "status": "created", "id": "l-1", "listing": LST}]}
    if path == "/v1/listings":
        return {"data": [LST], "has_more": False}
    if path == "/v1/listings/l-1" and method == "GET":
        return LST
    if path.startswith("/v1/sales/s-1/delivery") and method == "GET":
        return {"files": [], "links": [], "proofs": []}
    if path == "/v1/sales/s-1":
        return {"id": "s-1", "status": "awaiting_delivery", "transfer_method": "External Transfer", "marketplace": "StubHub"}
    return {}


def test_annonces_et_livraison(monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app
    monkeypatch.setattr(seatiks, "_req", fake)
    monkeypatch.setattr(seatiks, "key", lambda: "stk_live_x")
    with TestClient(app) as cl:
        for pw in ("test", "nouveau-mdp-123"):
            if cl.post("/login", data={"password": pw}).status_code == 200:
                break
        with db.get() as c:
            c.execute("DELETE FROM sales")
            c.execute("""INSERT INTO expenses (account_id, message_id, email_subject, date, amount_ttc, category, event_name, event_date, quantity, seats, status)
                         VALUES (NULL,'<sell@x>','Order','2026-11-01',100,'Billetterie','Tyson Fury vs Anthony Joshua','2026-12-11',2,'[{"bloc":"U31","rang":"18","place":"1"}]','valide')""")
            eid = c.execute("SELECT id FROM expenses WHERE message_id='<sell@x>'").fetchone()[0]
            c.execute("INSERT INTO sales (account_id, message_id, platform, event_name, quantity, total) VALUES (0,'seatiks:s-1','Seatiks','Fury',2,160)")
            sid = c.execute("SELECT id FROM sales WHERE message_id='seatiks:s-1'").fetchone()[0]
        r = cl.get(f"/billets/{eid}/vendre")
        assert r.status_code == 200 and "Choisir" in r.text
        r = cl.get(f"/billets/{eid}/vendre?event_id=123")
        assert r.status_code == 200 and 'value="1:U31" selected' in r.text and "StubHub" in r.text
        r = cl.post(f"/billets/{eid}/vendre", data={"event_id": "123", "section": "1:U31", "row": "18", "first_seat": "1", "quantity": "2",
                                                  "price": "180,50", "currency": "EUR", "transfer_method": "External Transfer",
                                                  "split_type": "Any split", "platforms": ["stubhub"]})
        assert r.status_code == 200 and "Annonce créée" in r.text
        post = [c for c in calls if c[0] == "POST" and c[1] == "/v1/listings"][0][3]["listings"][0]
        assert post["price"] == 180.5 and post["internal_note"] == f"compta#{eid}" and post["platforms"] == ["stubhub"]
        r = cl.post("/annonces/l-1/modifier", data={"price": "190", "quantity": "1"})
        patch = [c for c in calls if c[0] == "PATCH"][0][3]
        assert patch == {"price": 190.0, "quantity": 1, "expected_inventory_version": 3}
        assert "U31" in cl.get("/annonces").text
        r = cl.get(f"/ventes/{sid}/livrer")
        assert r.status_code == 200 and "Transféré depuis" in r.text
        r = cl.post(f"/ventes/{sid}/livrer/transfert", data={"source": "Ticketmaster"}, files={"proof": ("p.jpg", b"x" * 100, "image/jpeg")})
        assert "Preuve de transfert envoyée" in r.text
        tr = [c for c in calls if c[1] == "/v1/sales/s-1/delivery/transfer"][0]
        assert tr[2] == {"transfer_source": "Ticketmaster"} and tr[4] == ["p.jpg"]
        assert "Livrer" in cl.get("/ventes").text


def test_multipart():
    body, ctype = seatiks._multipart([("a.pdf", b"%PDF", "application/pdf")])
    assert b'name="files"; filename="a.pdf"' in body and ctype.startswith("multipart/form-data; boundary=")
