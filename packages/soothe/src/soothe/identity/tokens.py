"""JWT token generation and validation."""

import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import jwt
from soothe_nano.protocols.identity import TokenClaims


def _claims_to_payload(claims: TokenClaims) -> dict[str, Any]:
    """Encode claims into the JWT payload shape."""
    return {
        "jti": claims.jti,
        "sub": claims.user_id,
        "aksk_id": claims.aksk_id,
        "typ": claims.token_type,
        "iat": int(claims.issued_at.timestamp()),
        "exp": int(claims.expires_at.timestamp()),
    }


def _payload_to_claims(payload: dict[str, Any]) -> TokenClaims:
    """Decode a JWT payload into claims."""
    return TokenClaims(
        jti=payload["jti"],
        user_id=payload["sub"],
        aksk_id=payload["aksk_id"],
        token_type=payload["typ"],
        issued_at=datetime.fromtimestamp(payload["iat"], tz=UTC),
        expires_at=datetime.fromtimestamp(payload["exp"], tz=UTC),
    )


class JWTManager:
    """JWT token generation and validation using HS256."""

    def __init__(
        self,
        signing_key: str,
        access_expiry_hours: int = 1,
        refresh_expiry_days: int = 7,
    ) -> None:
        """
        Initialize JWT manager.

        Args:
            signing_key: Secret key for JWT signing (256-bit recommended)
            access_expiry_hours: Access token expiry in hours (1-24)
            refresh_expiry_days: Refresh token expiry in days (1-365)

        (token settings).
        """
        self.signing_key = signing_key
        self.access_expiry_hours = access_expiry_hours
        self.refresh_expiry_days = refresh_expiry_days

    def generate_access_token(
        self,
        user_id: str,
        aksk_id: str,
    ) -> tuple[str, TokenClaims]:
        """
        Generate access token (short-lived).

        Access tokens are used for API authentication and have
        short expiry to minimize exposure window if compromised.

        Args:
            user_id: Soothe user identifier
            aksk_id: AKSK that issued this token

        Returns:
            Tuple of (JWT token string, TokenClaims)

        payload structure.
        """
        return self._issue(
            user_id,
            aksk_id,
            token_type="access",
            lifetime=timedelta(hours=self.access_expiry_hours),
        )

    def generate_refresh_token(
        self,
        user_id: str,
        aksk_id: str,
    ) -> tuple[str, TokenClaims]:
        """
        Generate refresh token (longer-lived).

        Refresh tokens are used to obtain new access tokens
        and are revoked after each use (rotation pattern).

        Args:
            user_id: Soothe user identifier
            aksk_id: AKSK that issued this token

        Returns:
            Tuple of (JWT token string, TokenClaims)

        payload structure.
        """
        return self._issue(
            user_id,
            aksk_id,
            token_type="refresh",
            lifetime=timedelta(days=self.refresh_expiry_days),
        )

    def _issue(
        self,
        user_id: str,
        aksk_id: str,
        *,
        token_type: str,
        lifetime: timedelta,
    ) -> tuple[str, TokenClaims]:
        """Encode a signed token and its claims for one issue."""
        now = datetime.now(UTC)
        jti = str(uuid.uuid4())
        claims = TokenClaims(
            jti=jti,
            user_id=user_id,
            aksk_id=aksk_id,
            token_type=token_type,
            issued_at=now,
            expires_at=now + lifetime,
        )
        token = jwt.encode(_claims_to_payload(claims), self.signing_key, algorithm="HS256")
        return token, claims

    def validate_token(self, token: str) -> TokenClaims | None:
        """
        Validate JWT token signature and expiry.

        This method validates JWT signature and expiry ONLY.
        Revocation checking is done by IdentityService.validate_token()
        which calls this method and then checks revoked_jtis table.

        Args:
            token: JWT token string

        Returns:
            TokenClaims if valid, None if invalid or expired

        Flow (JWT validation).
        """
        try:
            payload = jwt.decode(
                token,
                self.signing_key,
                algorithms=["HS256"],
            )
            return _payload_to_claims(payload)
        except jwt.ExpiredSignatureError:
            return None
        except jwt.InvalidTokenError:
            return None

    def get_token_expiry_seconds(self) -> int:
        """
        Get access token expiry in seconds.

        Used for expires_in field in auth_response.

        Returns:
            Expiry duration in seconds
        """
        return self.access_expiry_hours * 3600


def resolve_jwt_key(config_jwt_key: str | None = None) -> str | None:
    """
    Resolve JWT signing key from multiple sources.

    Priority order:
    1. Environment variable: SOOTHE_JWT_KEY
    2. Config value: identity.tokens.jwt_signing_key
    3. Auto-generated file: $SOOTHE_HOME/.jwt_key

    Args:
        config_jwt_key: JWT key from config file (optional)

    Returns:
        JWT signing key, or None if not available

    key resolution.
    """
    import os
    from pathlib import Path

    # Priority 1: Environment variable
    key = os.environ.get("SOOTHE_JWT_KEY")
    if key:
        return key

    # Priority 2: Config value
    if config_jwt_key:
        return config_jwt_key

    # Priority 3: Auto-generated file
    soothe_home = os.environ.get("SOOTHE_HOME")
    if soothe_home:
        key_file = Path(soothe_home) / ".jwt_key"
        if key_file.exists():
            return key_file.read_text().strip()

    return None


def generate_jwt_key() -> str:
    """
    Generate a new JWT signing key.

    Creates a 256-bit key suitable for HS256 algorithm.

    Returns:
        URL-safe base64 encoded key string

    key auto-generation.
    """
    import secrets

    return secrets.token_urlsafe(32)  # 256-bit key


def save_jwt_key(key: str, soothe_home: str) -> Path:
    """
    Save JWT key to file for persistence.

    Key file is stored at $SOOTHE_HOME/.jwt_key with
    secure permissions (0600).

    Args:
        key: JWT signing key
        soothe_home: SOOTHE_HOME directory path

    Returns:
        Path to key file

    key auto-generation.
    """
    key_file = Path(soothe_home) / ".jwt_key"
    key_file.parent.mkdir(parents=True, exist_ok=True)
    key_file.write_text(key)
    # Set secure permissions: owner read/write only
    key_file.chmod(0o600)
    return key_file
