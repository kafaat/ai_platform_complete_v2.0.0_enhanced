"""Fail-closed validation for JWT PEM keys and placeholder configuration."""

from __future__ import annotations

import re

_PLACEHOLDERS = {
    "aasdasdasdasdasdad",
    "changeme",
    "change-me",
    "placeholder",
    "your-public-key",
    "-----begin public key-----...",
}


def _normalized(value: str | None) -> str:
    return (value or "").strip()


def looks_like_placeholder(value: str | None) -> bool:
    raw = _normalized(value)
    lowered = raw.lower()
    if not raw:
        return False
    if lowered in _PLACEHOLDERS:
        return True
    return any(
        token in lowered for token in ("placeholder", "replace_me", "replace-me", "example-only")
    )


def validate_rsa_public_key_pem(value: str | None) -> str:
    """Return normalized PEM or raise ValueError for invalid/placeholder/non-RSA keys."""
    raw = _normalized(value)
    if not raw:
        return ""
    if looks_like_placeholder(raw):
        raise ValueError("JWT_PUBLIC_KEY contains a placeholder value")
    if not re.search(r"-----BEGIN (RSA )?PUBLIC KEY-----", raw):
        raise ValueError("JWT_PUBLIC_KEY must be a PEM encoded public key")
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey

        key = serialization.load_pem_public_key(raw.encode("utf-8"))
    except Exception as exc:  # cryptography deliberately supplies the parser details internally
        raise ValueError("JWT_PUBLIC_KEY is not a valid PEM public key") from exc
    if not isinstance(key, RSAPublicKey):
        raise ValueError("JWT_PUBLIC_KEY must contain an RSA public key")
    if key.key_size < 2048:
        raise ValueError("JWT_PUBLIC_KEY RSA key size must be at least 2048 bits")
    return raw


def validate_rsa_private_key_pem(value: str | None) -> str:
    """Return normalized PEM or raise ValueError for invalid/placeholder/non-RSA keys."""
    raw = _normalized(value)
    if not raw:
        return ""
    if looks_like_placeholder(raw):
        raise ValueError("JWT_PRIVATE_KEY contains a placeholder value")
    if "-----BEGIN" not in raw or "PRIVATE KEY-----" not in raw:
        raise ValueError("JWT_PRIVATE_KEY must be a PEM encoded private key")
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey

        key = serialization.load_pem_private_key(raw.encode("utf-8"), password=None)
    except Exception as exc:
        raise ValueError("JWT_PRIVATE_KEY is not a valid PEM private key") from exc
    if not isinstance(key, RSAPrivateKey):
        raise ValueError("JWT_PRIVATE_KEY must contain an RSA private key")
    if key.key_size < 2048:
        raise ValueError("JWT_PRIVATE_KEY RSA key size must be at least 2048 bits")
    return raw


def validate_rsa_key_pair(private_pem: str | None, public_pem: str | None) -> tuple[str, str]:
    """Validate a complete matching RSA pair; reject partial or mismatched configuration."""
    private_present = bool(_normalized(private_pem))
    public_present = bool(_normalized(public_pem))
    if private_present != public_present:
        raise ValueError("JWT_PRIVATE_KEY and JWT_PUBLIC_KEY must be configured together")
    private_raw = validate_rsa_private_key_pem(private_pem)
    public_raw = validate_rsa_public_key_pem(public_pem)
    if not private_raw:
        return "", ""
    from cryptography.hazmat.primitives import serialization

    private_key = serialization.load_pem_private_key(private_raw.encode("utf-8"), password=None)
    public_key = serialization.load_pem_public_key(public_raw.encode("utf-8"))
    if private_key.public_key().public_numbers() != public_key.public_numbers():
        raise ValueError("JWT private/public keys do not form a matching RSA pair")
    return private_raw, public_raw


# ── ES256 (EC P-256) support ────────────────────────────────────────────────
#: Env var that selects the asymmetric JWT algorithm. Server configuration only;
#: it is never derived from a token header. Unset means ``RS256`` (legacy default).
JWT_ALGORITHM_ENV = "SAHOOL_JWT_ALGORITHM"
ASYMMETRIC_ALGORITHMS = frozenset({"RS256", "ES256"})


def configured_asymmetric_algorithm(raw: str | None = None) -> str:
    """Return ``RS256`` (default when unset) or ``ES256``; reject anything else.

    ``HS256`` is deliberately not selectable here: the symmetric fallback is chosen
    only by the absence of an asymmetric key pair, under the existing production guard.
    """
    import os

    value = (os.getenv(JWT_ALGORITHM_ENV, "") if raw is None else raw).strip()
    if not value:
        return "RS256"
    if value not in ASYMMETRIC_ALGORITHMS:
        raise ValueError(
            f"{JWT_ALGORITHM_ENV} must be one of RS256, ES256 (got an unsupported value)"
        )
    return value


def _load_ec(raw: str, *, private: bool, name: str):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    try:
        loader = (
            serialization.load_pem_private_key if private else serialization.load_pem_public_key
        )
        args = (raw.encode("utf-8"), None) if private else (raw.encode("utf-8"),)
        key = loader(*args)
    except Exception as exc:
        raise ValueError(
            f"{name} is not a valid PEM {'private' if private else 'public'} key"
        ) from exc
    kind = ec.EllipticCurvePrivateKey if private else ec.EllipticCurvePublicKey
    if not isinstance(key, kind):
        raise ValueError(f"{name} must contain an EC P-256 key for ES256")
    if not isinstance(key.curve, ec.SECP256R1):
        raise ValueError(f"{name} must use curve P-256 (prime256v1) for ES256")
    return key


def validate_public_key_pem(value: str | None, algorithm: str = "RS256") -> str:
    """Algorithm-aware public key validation (RS256 keeps the RSA rules)."""
    if algorithm == "RS256":
        return validate_rsa_public_key_pem(value)
    if algorithm != "ES256":
        raise ValueError("Unsupported asymmetric JWT algorithm")
    raw = _normalized(value)
    if not raw:
        return ""
    if looks_like_placeholder(raw):
        raise ValueError("JWT_PUBLIC_KEY contains a placeholder value")
    if not re.search(r"-----BEGIN PUBLIC KEY-----", raw):
        raise ValueError("JWT_PUBLIC_KEY must be a PEM encoded public key")
    _load_ec(raw, private=False, name="JWT_PUBLIC_KEY")
    return raw


def validate_private_key_pem(value: str | None, algorithm: str = "RS256") -> str:
    """Algorithm-aware private key validation (RS256 keeps the RSA rules)."""
    if algorithm == "RS256":
        return validate_rsa_private_key_pem(value)
    if algorithm != "ES256":
        raise ValueError("Unsupported asymmetric JWT algorithm")
    raw = _normalized(value)
    if not raw:
        return ""
    if looks_like_placeholder(raw):
        raise ValueError("JWT_PRIVATE_KEY contains a placeholder value")
    if "-----BEGIN" not in raw or "PRIVATE KEY-----" not in raw:
        raise ValueError("JWT_PRIVATE_KEY must be a PEM encoded private key")
    _load_ec(raw, private=True, name="JWT_PRIVATE_KEY")
    return raw


def validate_key_pair(
    private_pem: str | None, public_pem: str | None, algorithm: str = "RS256"
) -> tuple[str, str]:
    """Validate a complete matching pair for ``algorithm``; reject partial/mismatched."""
    if algorithm == "RS256":
        return validate_rsa_key_pair(private_pem, public_pem)
    if bool(_normalized(private_pem)) != bool(_normalized(public_pem)):
        raise ValueError("JWT_PRIVATE_KEY and JWT_PUBLIC_KEY must be configured together")
    private_raw = validate_private_key_pem(private_pem, algorithm)
    public_raw = validate_public_key_pem(public_pem, algorithm)
    if not private_raw:
        return "", ""
    private_key = _load_ec(private_raw, private=True, name="JWT_PRIVATE_KEY")
    public_key = _load_ec(public_raw, private=False, name="JWT_PUBLIC_KEY")
    if private_key.public_key().public_numbers() != public_key.public_numbers():
        raise ValueError("JWT private/public keys do not form a matching EC pair")
    return private_raw, public_raw
