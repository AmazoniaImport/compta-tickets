import os
from pathlib import Path

DATA_DIR = Path(os.environ.get("DATA_DIR", "./data")).resolve()
DATA_DIR.mkdir(parents=True, exist_ok=True)
ATTACH_DIR = DATA_DIR / "pieces"
ATTACH_DIR.mkdir(exist_ok=True)
DB_PATH = DATA_DIR / "compta.db"

# Clé de chiffrement des mots de passe IMAP (Fernet). Générer avec:
#   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
SECRET_KEY = os.environ.get("SECRET_KEY", "")
# Mot de passe pour se connecter à l'application
APP_PASSWORD = os.environ.get("APP_PASSWORD", "")
# Intervalle de relève automatique (minutes). 0 = désactivé.
SYNC_INTERVAL_MIN = int(os.environ.get("SYNC_INTERVAL_MIN", "30"))
# Option IA : si une clé Anthropic est présente, l'extraction utilise Claude.
USE_CLAUDE = bool(os.environ.get("ANTHROPIC_API_KEY")) and os.environ.get("USE_CLAUDE", "1") == "1"
CLAUDE_MODEL = os.environ.get("CLAUDE_MODEL", "claude-opus-5-5")

CATEGORIES = [
    "Billetterie", "Carburant", "Transport", "Restauration", "Hébergement", "Fournitures",
    "Matériel informatique", "Logiciels & abonnements", "Télécom & internet",
    "Énergie", "Assurance", "Banque & frais", "Marchandises", "Publicité",
    "Honoraires", "Autre",
]
