"""Hardened per-profile SQLCipher encryption-at-rest and OS Keychain integration (fail-closed)."""

import os
import secrets
import sys
from typing import Any, Optional

_SQLITE_PLAINTEXT_MAGIC = b"SQLite format 3\x00"
_FORBIDDEN_KEYRING_NAMES = {"PlaintextKeyring", "FailKeyring", "NullKeyring"}


class CryptoUnavailableError(RuntimeError):
    """Raised when optional [crypto] dependencies or secure keyring backends are unavailable."""


def is_sqlcipher_available() -> bool:
    try:
        import sqlcipher3  # noqa: F401
        return True
    except ImportError:
        return False


def is_keyring_available() -> bool:
    try:
        import keyring  # noqa: F401
        return True
    except ImportError:
        return False


def enforce_private_permissions(path: str, is_dir: bool = False) -> None:
    """Enforce 0700 on directories and 0600 on files on POSIX systems."""
    if sys.platform == "win32" or not os.path.exists(path):
        return
    try:
        os.chmod(path, 0o700 if is_dir else 0o600)
    except OSError:
        pass


def verify_encrypted_header(db_path: str) -> None:
    """Fail closed if an existing DB file starts with the plaintext SQLite magic header."""
    if not os.path.exists(db_path) or os.path.getsize(db_path) < len(_SQLITE_PLAINTEXT_MAGIC):
        return
    with open(db_path, "rb") as fh:
        header = fh.read(len(_SQLITE_PLAINTEXT_MAGIC))
    if header == _SQLITE_PLAINTEXT_MAGIC:
        raise ValueError(
            f"Refusing to open plaintext SQLite database as encrypted profile DB: {db_path}"
        )


def validate_keyring_backend(backend: Any) -> None:
    """Reject insecure plaintext or fail-stub keyring backends on headless Linux/WSL."""
    cls_name = type(backend).__name__
    if cls_name in _FORBIDDEN_KEYRING_NAMES or "plaintext" in cls_name.lower():
        raise CryptoUnavailableError(
            f"Refusing insecure keyring backend '{cls_name}'. "
            "Configure a secure OS Keychain (SecretService/Keychain/WinVault) or unlock interactively."
        )


def get_or_create_profile_key(profile_id: str, service: str = "ach-cli") -> str:
    """Retrieve or generate a 256-bit hex encryption key in a verified OS Keychain."""
    if not is_keyring_available():
        raise CryptoUnavailableError(
            "OS Keychain support requires the optional 'keyring' package. "
            "Install with: pip install 'ach-cli[crypto]'"
        )
    import keyring  # type: ignore

    validate_keyring_backend(keyring.get_keyring())
    account = f"profile:{profile_id}"
    existing = keyring.get_password(service, account)
    if existing:
        return existing
    new_key = secrets.token_bytes(32).hex()
    keyring.set_password(service, account, new_key)
    return new_key


def open_encrypted_db(
    db_path: str,
    key: Optional[str] = None,
    profile_id: Optional[str] = None,
) -> Any:
    """
    Open a SQLCipher-encrypted SQLite database (fail-closed, zero plaintext spill).
    """
    if not is_sqlcipher_available():
        raise CryptoUnavailableError(
            "Encrypted profile databases require 'sqlcipher3'. "
            "Install optional extras with: pip install 'ach-cli[crypto]'"
        )
    verify_encrypted_header(db_path)

    if key is None:
        if not profile_id:
            raise ValueError("Either 'key' or 'profile_id' must be provided.")
        key = get_or_create_profile_key(profile_id)

    parent = os.path.dirname(os.path.abspath(db_path))
    os.makedirs(parent, exist_ok=True)
    enforce_private_permissions(parent, is_dir=True)

    from sqlcipher3 import dbapi2 as sqlcipher  # type: ignore

    conn = sqlcipher.connect(db_path, timeout=5.0)
    # Use raw hex key format x'<64-hex>' when 64 hex chars, else quoted passphrase
    if len(key) == 64 and all(c in "0123456789abcdefABCDEF" for c in key):
        conn.execute(f"PRAGMA key = \"x'{key}'\";")
    else:
        escaped_key = key.replace("'", "''")
        conn.execute(f"PRAGMA key = '{escaped_key}';")

    # Force immediate key validation and harden memory/temp handling
    conn.execute("SELECT count(*) FROM sqlite_master;")
    conn.execute("PRAGMA temp_store = MEMORY;")
    conn.execute("PRAGMA cipher_memory_security = ON;")
    conn.execute("PRAGMA secure_delete = ON;")
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA synchronous = NORMAL;")
    conn.execute("PRAGMA foreign_keys = ON;")
    enforce_private_permissions(db_path, is_dir=False)
    return conn


def close_encrypted_db(conn: Any) -> None:
    """Truncate WAL on clean close so no sensitive pages linger in -wal files."""
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
    finally:
        conn.close()


def export_encrypted_backup(conn: Any, dst_path: str, key: str) -> str:
    """Create an encrypted backup using sqlcipher_export() (never plain Connection.backup())."""
    parent = os.path.dirname(os.path.abspath(dst_path))
    os.makedirs(parent, exist_ok=True)
    enforce_private_permissions(parent, is_dir=True)
    escaped_dst = dst_path.replace("'", "''")
    if len(key) == 64 and all(c in "0123456789abcdefABCDEF" for c in key):
        key_expr = f"\"x'{key}'\""
    else:
        key_expr = f"'{key.replace(chr(39), chr(39) * 2)}'"
    conn.execute(f"ATTACH DATABASE '{escaped_dst}' AS encrypted KEY {key_expr};")
    try:
        conn.execute("SELECT sqlcipher_export('encrypted');")
    finally:
        conn.execute("DETACH DATABASE encrypted;")
    enforce_private_permissions(dst_path, is_dir=False)
    return dst_path
