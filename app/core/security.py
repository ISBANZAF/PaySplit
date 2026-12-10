
from datetime import datetime, timedelta, timezone

from jose import jwt
from pwdlib import PasswordHash

from app.core.config import settings
import base64
import hashlib

from cryptography.fernet import Fernet

password_hash = PasswordHash.recommended()

ALGORITHM = "HS256"


def hash_password(password: str) -> str:
    return password_hash.hash(password)


def verify_password(password: str, hashed_password: str) -> bool:
    return password_hash.verify(password, hashed_password)


def create_access_token(user_id: int) -> str:
    expires = datetime.now(timezone.utc) + timedelta(
        minutes=settings.access_token_expire_minutes
    )

    payload = {
        "sub": str(user_id),
        "exp": expires
    }

    return jwt.encode(
        payload,
        settings.secret_key,
        algorithm=ALGORITHM
    )


def decode_access_token(token: str):
    return jwt.decode(
        token,
        settings.secret_key,
        algorithms=[ALGORITHM]
    )

def get_encryption():
    key = hashlib.sha256(
        settings.secret_key.encode()
    ).digest()

    return Fernet(base64.urlsafe_b64encode(key))


def encrypt_account_number(account_number: str) -> str:
    return get_encryption().encrypt(
        account_number.encode()
    ).decode()


def decrypt_account_number(encrypted_number: str) -> str:
    return get_encryption().decrypt(
        encrypted_number.encode()
    ).decode()


def mask_account_number(account_number: str) -> str:
    return "*" * max(0, len(account_number) - 4) + account_number[-4:]