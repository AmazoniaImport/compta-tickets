# Compta tickets

Application web qui relève tes boîtes mail en IMAP, repère les factures, tickets et confirmations d'achat, en extrait les données comptables (date, fournisseur, HT, TVA, TTC, catégorie, n° de pièce) et les range dans un tableau à valider puis exporter en CSV pour ta compta.

## Écrans

- **Tableau de bord** : dépenses, TVA déductible, reventes et marge sur la période choisie (mois, trimestre, année, 12 mois), avec l'évolution par rapport à la période précédente. Graphiques des achats et reventes par mois, de la marge cumulée et de la TVA, répartition par catégorie, prochains concerts et principaux fournisseurs.
- **Dépenses** : liste filtrable, validation en lot, fiche détaillée avec la pièce jointe à côté.
- **Billets** : stock de billets à venir, invendus, revendus ; prix de revente, frais, plateforme et marge par commande.
- **Compta & TVA** : charges par compte du plan comptable, TVA déductible par trimestre ou par mois et par taux, export du journal des achats (HA) pour le comptable.
- **Réglages** : boîtes mail IMAP, thème clair / sombre / automatique, installation sur téléphone, IA, mot de passe.

L'app est une PWA : sur iPhone (Safari → Partager → Sur l'écran d'accueil) ou Android (Chrome → Installer l'application), elle s'installe comme une app native.

## Fonctionnement

1. **Boîtes mail** : ajoute chaque boîte (Gmail, Fastmail, mailcow…) avec un mot de passe d'application. La connexion est testée avant l'enregistrement. Le mot de passe est chiffré en base (clé `SECRET_KEY`).
2. **Relève** : toutes les 30 min (réglable), ou via le bouton « Relever ». Les e-mails sont lus en lecture seule (jamais marqués comme lus). La première relève remonte 90 jours, ou depuis la date choisie.
3. **Détection** : mots-clés (facture, reçu, commande, billets…), montants en €, pièces jointes PDF nommées « facture », « invoice », etc.
4. **Extraction** :
   - par règles (gratuit, toujours actif) : texte de l'e-mail et des PDF ;
   - par l'IA Claude si `ANTHROPIC_API_KEY` est renseignée : plus fiable, lit aussi les PDF scannés et les photos de tickets.
5. **Validation** : chaque dépense arrive « À valider ». Tu corriges si besoin, tu valides, ou tu l'ignores.
6. **Export** : CSV (séparateur `;`, compatible Excel) filtrable par mois, catégorie, statut.

Pour les billets de concert, l’app relève aussi l’événement, sa date et le nombre de billets (colonnes dédiées dans le tableau et l’export).

La colonne « Compte » affiche l'adresse destinataire, pratique avec un domaine catch-all (mailcow) qui reçoit les achats de plusieurs comptes.

## Installation sur le VPS (Docker)

Prérequis : Docker et Docker Compose, un nom de domaine (ou sous-domaine) dont l'enregistrement A pointe vers l'IP du VPS, ports 80 et 443 ouverts.

```bash
git clone https://github.com/<toi>/compta-tickets.git
cd compta-tickets
cp .env.example .env
# Générer la clé de chiffrement et la coller dans SECRET_KEY :
docker run --rm python:3.12-slim sh -c "pip -q install cryptography && python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'"
nano .env        # DOMAIN, APP_PASSWORD, SECRET_KEY, ANTHROPIC_API_KEY (option)
docker compose up -d --build
```

L'app est ensuite sur `https://<DOMAIN>` (certificat HTTPS automatique par Caddy).

Mise à jour : `git pull && docker compose up -d --build`.
Sauvegarde : le volume Docker `compta_data` (base SQLite + pièces jointes) et le fichier `.env`.

> Si un autre service occupe déjà les ports 80/443 sur le VPS (nginx de mailcow, Traefik…), lance plutôt `docker compose -f docker-compose.no-caddy.yml up -d --build` : l'app écoute sur `127.0.0.1:8010`, et tu ajoutes un proxy vers cette adresse dans la config existante.

## Paramètres IMAP

| Fournisseur | Serveur | Port | Mot de passe |
|---|---|---|---|
| Gmail | imap.gmail.com | 993 | Mot de passe d'application (validation en 2 étapes requise) : myaccount.google.com/apppasswords |
| Fastmail | imap.fastmail.com | 993 | Paramètres → Confidentialité et sécurité → Mots de passe d'application (accès IMAP) |
| mailcow | nom d'hôte de ton mailcow (ex. mail.mondomaine.fr) | 993 | Mot de passe de la boîte ou mot de passe d'application |

Pour Gmail, tu peux mettre `[Gmail]/All Mail` (ou `[Gmail]/Tous les messages`) comme dossier pour inclure les e-mails archivés.

## Option IA (Claude)

Renseigne `ANTHROPIC_API_KEY` (clé créée sur console.anthropic.com). Le modèle par défaut est `claude-opus-5-5` ; pour réduire le coût, mets `CLAUDE_MODEL=claude-haiku-5-5`. Sans clé, seules les règles sont utilisées. Les e-mails d'achat détectés (et seulement eux) sont envoyés à l'API pour l'extraction.

## Développement

```bash
pip install -r requirements-dev.txt
COOKIE_SECURE=0 pytest -q
SECRET_KEY=... APP_PASSWORD=test COOKIE_SECURE=0 uvicorn app.main:app --reload
```

`COOKIE_SECURE=0` est nécessaire en local (http) ; en production derrière HTTPS, laisse la valeur par défaut.
