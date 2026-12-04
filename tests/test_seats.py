import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app.seats import extract_seats, label


def L(t):
    return [label(s) for s in extract_seats(t)]


def test_ticketmaster_lines():
    t = "Catégorie : Catégorie 1\nBloc : K\nRang : 12\nPlace : 45\nPorte : D\nCatégorie : Catégorie 1\nBloc : K\nRang : 12\nPlace : 46\nPorte : D"
    assert L(t) == ["Catégorie 1 · Bloc K · Rang 12 · Place 45 · Porte D", "Catégorie 1 · Bloc K · Rang 12 · Place 46 · Porte D"]


def test_english_range():
    assert L("Section 214, Row L, Seats 5-8. Gate 3") == [f"Bloc 214 · Rang L · Place {i} · Porte 3" for i in range(5, 9)]


def test_reverse_order_and_cat_abbrev():
    assert L("Seat 12 Row C Section 101") == ["Bloc 101 · Rang C · Place 12"]
    t = "Billet 1 : CAT 2 - BLOC 305 - RANG 7 - SIEGE 14\nBillet 2 : CAT 2 - BLOC 305 - RANG 7 - SIEGE 15"
    assert L(t) == ["Catégorie 2 · Bloc 305 · Rang 7 · Place 14", "Catégorie 2 · Bloc 305 · Rang 7 · Place 15"]


def test_french_range_and_tribune():
    assert L("Tribune Nord Bloc 112 Rang 5 Places 10 à 11") == ["Bloc 112 · Rang 5 · Place 10", "Bloc 112 · Rang 5 · Place 11"]


def test_standing_and_nothing():
    assert L("2 billets Fosse - Placement libre. Entrée Porte A") == ["Fosse · Placement libre · Porte A"]
    assert L("Merci pour votre commande de 2 places pour Angèle. Montant 89 €") == []
    assert L("Vous avez 2 places a 45 euros") == []
