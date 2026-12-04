import os, sys
from datetime import date
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import compta


def test_periods():
    t = date(2026, 12, 4)
    assert compta.period_bounds("mois", t) == ("2026-12-01", "2026-12-04")
    assert compta.period_bounds("trimestre", t) == ("2026-10-01", "2026-12-04")
    assert compta.period_bounds("annee", t) == ("2026-01-01", "2026-12-04")
    assert compta.period_bounds("12m", t) == ("2026-01-01", "2026-12-04")
    assert compta.previous_bounds("mois", t) == ("2026-11-01", "2026-11-04")
    assert compta.previous_bounds("trimestre", t) == ("2026-07-01", "2026-09-03")
    assert compta.previous_bounds("trimestre", date(2026, 2, 10)) == ("2025-10-01", "2025-11-10")
    assert compta.month_range("2026-11-15", "2027-02-01") == ["2026-11", "2026-12", "2027-01", "2027-02"]


def test_journal_balanced():
    rows = [dict(id=1, date="2026-03-02", amount_ttc=120.0, amount_ht=100.0, vat=20.0, category="Logiciels & abonnements",
                 invoice_number="F1", vendor="Notion", event_name=None),
            dict(id=2, date="2026-03-05", amount_ttc=50.0, amount_ht=None, vat=None, category="Billetterie",
                 invoice_number=None, vendor="Dice", event_name="Concert")]
    lines = compta.journal_lines(rows)
    assert round(sum(l["debit"] for l in lines), 2) == round(sum(l["credit"] for l in lines), 2) == 170.0
    assert {l["compte"] for l in lines} == {"651", "44566", "401", "607"}
