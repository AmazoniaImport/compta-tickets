import os, sys
os.environ["USE_CLAUDE"] = "0"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import extract, seats

SUBJECT = "You're in! Your AMERICAN EXPRESS PRESENTS BST HYDE PARK - CELINE DION ticket confirmation"
BODY = """You got the tickets
ORDER # 12-34567/LON
AMERICAN EXPRESS PRESENTS BST HYDE PARK - CELINE DION
Fri 09 Jul 2027 - 2:00 pm
Hyde Park, London
3x Venue/Partner Ticket
View tickets
Order Summary
3x Venue/Partner Ticket
General Admission Standing - 4th Release (Amex Presale)
General Admission
, .
, U18s with adult 18+
General Admission Standing - 4th Release (Amex Presale)
General Admission
, .
, U18s with adult 18+
General Admission Standing - 4th Release (Amex Presale)
General Admission
, .
, U18s with adult 18+
Payment Summary
3 x General Admission Standing - 4th Release (Amex Presale)
£359.85
£119.95 x3
Per Item Fees
£48.00
£14.50 (Service Charge) x3
£1.50 (Facility Charge) x3
Total (incl. fee)
£407.85
"""


def test_ticketmaster_uk():
    r = extract.extract_rules(BODY, SUBJECT, "Ticketmaster UK <customer_support@email.ticketmaster.co.uk>", "2026-11-20")
    assert r["event_name"] == "Celine Dion BST Hyde Park"
    assert r["event_date"] == "2027-07-09"
    assert r["date"] == "2026-11-20"
    assert r["quantity"] == 3
    assert r["amount_ttc"] == 407.85 and r["currency"] == "GBP"
    assert r["vat"] is None  # TVA britannique non déductible en France
    assert r["category"] == "Billetterie"
    s = r["seats"]
    assert len(s) == 3 and all(x["place"] == "Placement libre" for x in s)
    assert s[0]["categorie"].startswith("General Admission Standing")
    assert r["invoice_number"] == "12-34567/LON"


def test_conversion_eur(monkeypatch):
    from app import fx
    monkeypatch.setattr(fx, "rate_to_eur", lambda cur, day: (1.15, True))
    r = extract.extract(BODY, SUBJECT, "Ticketmaster UK <customer_support@email.ticketmaster.co.uk>", "2026-11-20")
    assert r["currency"] == "GBP" and r["amount_orig"] == 407.85
    assert r["amount_ttc"] == round(407.85 * 1.15, 2) and r["fx_rate"] == 1.15


def test_crlf():
    r = extract.extract_rules(BODY.replace("\n", "\r\n"), SUBJECT, "Ticketmaster UK <customer_support@email.ticketmaster.co.uk>", "2026-11-20")
    assert all("\r" not in (s["categorie"] or "") for s in r["seats"])
    assert "\r" not in (r["event_name"] or "")


def test_short_event_et_adresse():
    assert extract.short_event("AMERICAN EXPRESS PRESENTS BST HYDE PARK - CELINE DION") == "Celine Dion BST Hyde Park"
    assert extract.short_event("Angèle - Accor Arena Paris") == "Angèle - Accor Arena Paris"
    from app.main import _addr
    assert _addr("Hide My Email <aim_codas.1k@icloud.com>") == "aim_codas.1k@icloud.com"


def test_venue_partner_sans_place():
    body = """You got the tickets
ORDER # 58-22101/UK4
AMERICAN EXPRESS PRESENTS BST HYDE PARK - CELINE DION
Thu 08 Jul 2027 - 2:00 pm
Hyde Park, London
2x Venue/Partner Ticket
Order Summary
2x Venue/Partner Ticket
Primary Entry + Premium Bundle - 3rd Release (Amex Presale)
Primary Entry
Payment Summary
2 x Primary Entry + Premium Bundle - 3rd Release (Amex Presale)   £343.90   (£171.95 x2)
Per Item Fees   £3.00   (£1.50 (Facility Charge) x2)
Total (incl. fee)   £346.90
"""
    r = extract.extract_rules(body, "You're in! Your AMERICAN EXPRESS PRESENTS BST HYDE PARK - CELINE DION ticket confirmation",
                              "Ticketmaster <x@icloud.com>", "2026-12-04")
    assert r["quantity"] == 2 and r["amount_ttc"] == 346.90 and r["event_date"] == "2027-07-08"
    assert len(r["seats"]) == 2
    assert r["seats"][0]["categorie"] == "Primary Entry + Premium Bundle - 3rd Release (Amex Presale)"
