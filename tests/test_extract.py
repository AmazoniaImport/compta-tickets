import os, sys, tempfile
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp())
os.environ["USE_CLAUDE"] = "0"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import extract


def test_amount_parsing():
    assert extract.parse_amount("1 234,56") == 1234.56
    assert extract.parse_amount("1.234,56") == 1234.56
    assert extract.parse_amount("1,234.56") == 1234.56
    assert extract.parse_amount("12,90") == 12.9


def test_french_invoice():
    t = """Facture n° FA-2026-1187
    Date : 12/11/2026
    Total HT 100,00 €
    TVA 20% 20,00 €
    Total TTC 120,00 €
    Payé par carte bancaire"""
    r = extract.extract_rules(t, "Votre facture OVHcloud", "OVHcloud <noreply@ovh.com>")
    assert r["amount_ttc"] == 120.0 and r["amount_ht"] == 100.0 and r["vat"] == 20.0
    assert r["vat_rate"] == 20.0 and r["date"] == "2026-11-12"
    assert r["invoice_number"] == "FA-2026-1187"
    assert r["vendor"] == "OVHcloud" and r["category"] == "Télécom & internet"
    assert r["payment_method"] == "Carte bancaire"


def test_ticket_confirmation_with_rate_only():
    t = "Merci pour votre commande ! 2 billets Catégorie 1. Montant total : 189,00 € (dont TVA 10 %). Le 3 décembre 2026"
    r = extract.extract_rules(t, "Confirmation de commande - vos billets", "Ticketmaster <noreply@ticketmaster.fr>")
    assert r["amount_ttc"] == 189.0
    assert r["vat_rate"] == 10.0 and r["vat"] == 17.18 and r["amount_ht"] == 171.82
    assert r["date"] == "2026-12-03" and r["category"] == "Billetterie"


def test_english_receipt():
    t = "Receipt #1234-5678\nDate paid: Nov 5, 2026\nSubtotal €40.00\nVAT (20%) €8.00\nAmount paid €48.00"
    r = extract.extract_rules(t, "Your receipt from Notion", "Notion <team@makenotion.com>")
    assert r["amount_ttc"] == 48.0 and r["vat"] == 8.0 and r["amount_ht"] == 40.0
    assert r["date"] == "2026-11-05" and r["category"] == "Logiciels & abonnements"


def test_detection():
    assert extract.is_purchase_email("Votre facture", "Montant : 12,00 €", [])
    assert extract.is_purchase_email("Document", "", ["Facture_2026.pdf"])
    assert not extract.is_purchase_email("Nos nouveautés de l'hiver", "Découvrez la collection", [])


def test_concert_fields():
    t = """Confirmation de commande n° 98765432
    Événement : Angèle - Accor Arena Paris
    Date de l'événement : 14/03/2027 à 20h00
    Quantité : 2
    Total TTC 156,40 €
    Commande passée le 04/12/2026"""
    r = extract.extract_rules(t, "Vos billets Ticketmaster", "Ticketmaster <noreply@ticketmaster.fr>")
    assert r["event_name"].startswith("Angèle - Accor Arena")
    assert r["event_date"] == "2027-03-14" and r["quantity"] == 2
    assert r["amount_ttc"] == 156.4 and r["category"] == "Billetterie"
    assert r["date"] == "2026-12-04"
