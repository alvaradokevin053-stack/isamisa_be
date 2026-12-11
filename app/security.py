import hashlib
import hmac
import json
import secrets


PASSWORD_ITERATIONS = 310_000
MODULES = (
    "dashboard",
    "master_data",
    "warehouses",
    "audits",
    "receipts",
    "labels",
    "reports",
    "settings",
)


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PASSWORD_ITERATIONS)
    return f"pbkdf2_sha256${PASSWORD_ITERATIONS}${salt.hex()}${digest.hex()}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        algorithm, iterations, salt_hex, digest_hex = encoded.split("$", 3)
        if algorithm != "pbkdf2_sha256":
            return False
        digest = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), int(iterations)
        )
        return hmac.compare_digest(digest.hex(), digest_hex)
    except (ValueError, TypeError):
        return False


def hash_session_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def serialize_permissions(value: str) -> list[str]:
    try:
        permissions = json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return []
    if not isinstance(permissions, list):
        return []
    return [permission for permission in permissions if permission in MODULES]
