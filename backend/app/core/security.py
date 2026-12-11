from cryptography.fernet import Fernet, InvalidToken

from backend.app.config import get_settings


def _get_fernet(fernet_key: str | None = None) -> Fernet:
    """Build a Fernet cipher from an explicit key or configured settings."""
    key = fernet_key or get_settings().fernet_key
    key_bytes = key.encode("utf-8") if isinstance(key, str) else key
    return Fernet(key_bytes)


def encrypt_secret(plaintext: str, fernet_key: str | None = None) -> str:
    """Encrypt a plaintext secret (e.g. PDF password) using AES-256 Fernet."""
    if plaintext is None:
        raise ValueError("Cannot encrypt None value")
    cipher = _get_fernet(fernet_key)
    return cipher.encrypt(plaintext.encode("utf-8")).decode("utf-8")


def decrypt_secret(ciphertext: str, fernet_key: str | None = None) -> str:
    """Decrypt a Fernet-encrypted ciphertext back to plaintext."""
    if not ciphertext:
        raise ValueError("Cannot decrypt empty ciphertext")
    cipher = _get_fernet(fernet_key)
    try:
        return cipher.decrypt(ciphertext.encode("utf-8")).decode("utf-8")
    except InvalidToken as exc:
        raise ValueError("Invalid Fernet key or corrupted ciphertext") from exc
