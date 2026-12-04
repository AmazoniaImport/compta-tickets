from cryptography.fernet import Fernet
from . import config


def _fernet() -> Fernet:
    if not config.SECRET_KEY:
        raise RuntimeError("SECRET_KEY manquante : définissez-la dans les variables d'environnement.")
    return Fernet(config.SECRET_KEY.encode())


def encrypt(plain: str) -> str:
    return _fernet().encrypt(plain.encode()).decode()


def decrypt(token: str) -> str:
    return _fernet().decrypt(token.encode()).decode()
