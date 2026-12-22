"""Google OAuth2 (OIDC + PKCE) auth with strict email allowlist and signed session cookies."""

from __future__ import annotations

import base64
import hashlib
import secrets
from typing import Any
from urllib.parse import urlencode

import httpx
from fastapi import HTTPException, Request, Response, status
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from app.config import Settings
from app.db import Database

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"

SESSION_COOKIE = "bus_tracker_session"
OAUTH_STATE_COOKIE = "bus_tracker_oauth_state"
SESSION_MAX_AGE_SECONDS = 30 * 24 * 3600  # 30 days
OAUTH_STATE_MAX_AGE_SECONDS = 600  # 10 minutes


class AuthManager:
    """Handles signed cookies, Google OAuth2 PKCE flow, and email allowlist checks."""

    def __init__(self, settings: Settings, db: Database):
        self.settings = settings
        self.db = db
        self.session_signer = URLSafeTimedSerializer(settings.app_secret_key, salt="session-v1")
        self.state_signer = URLSafeTimedSerializer(settings.app_secret_key, salt="oauth-state-v1")

    def is_email_allowed(self, email: str) -> bool:
        norm = email.strip().lower()
        if not norm:
            return False
        if not self.settings.allowed_google_emails:
            return False
        return norm in self.settings.allowed_google_emails

    def _is_dev_user(self, email: str) -> bool:
        return self.settings.allow_dev_auth and email == self.settings.dev_auth_email

    def build_google_login_redirect(self, response: Response) -> str:
        """Creates PKCE verifier + signed state cookie and returns Google OAuth authorize URL."""
        if not self.settings.google_oauth_configured:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=(
                    "Google OAuth is not configured on this server "
                    "(missing GOOGLE_CLIENT_ID/SECRET)."
                ),
            )

        state = secrets.token_urlsafe(24)
        code_verifier = secrets.token_urlsafe(48)
        digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
        code_challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")

        packed_state = self.state_signer.dumps({"state": state, "verifier": code_verifier})
        response.set_cookie(
            key=OAUTH_STATE_COOKIE,
            value=packed_state,
            max_age=OAUTH_STATE_MAX_AGE_SECONDS,
            httponly=True,
            secure=self.settings.is_https,
            samesite="lax",
            path="/",
        )

        params = {
            "client_id": self.settings.google_client_id,
            "redirect_uri": f"{self.settings.base_url}/auth/callback",
            "response_type": "code",
            "scope": "openid email profile",
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "prompt": "select_account",
        }
        return f"{GOOGLE_AUTH_URL}?{urlencode(params)}"

    async def complete_google_callback(
        self, request: Request, code: str, state: str
    ) -> dict[str, Any]:
        """Verifies state cookie, exchanges code with Google, enforces allowlist, upserts user."""
        raw_state_cookie = request.cookies.get(OAUTH_STATE_COOKIE)
        if not raw_state_cookie:
            raise HTTPException(
                status_code=400, detail="Missing OAuth state cookie. Please try signing in again."
            )

        try:
            saved = self.state_signer.loads(raw_state_cookie, max_age=OAUTH_STATE_MAX_AGE_SECONDS)
        except (BadSignature, SignatureExpired) as exc:
            raise HTTPException(
                status_code=400, detail="Expired or invalid OAuth state. Please retry."
            ) from exc

        if not secrets.compare_digest(saved.get("state", ""), state):
            raise HTTPException(status_code=400, detail="OAuth state mismatch.")

        code_verifier = saved.get("verifier", "")
        token_payload = {
            "client_id": self.settings.google_client_id,
            "client_secret": self.settings.google_client_secret,
            "code": code,
            "code_verifier": code_verifier,
            "grant_type": "authorization_code",
            "redirect_uri": f"{self.settings.base_url}/auth/callback",
        }

        async with httpx.AsyncClient(timeout=20.0) as client:
            token_resp = await client.post(GOOGLE_TOKEN_URL, data=token_payload)
            if token_resp.status_code != 200:
                raise HTTPException(status_code=401, detail="Google token exchange failed.")
            access_token = token_resp.json().get("access_token")
            if not access_token:
                raise HTTPException(
                    status_code=401, detail="Google did not return an access token."
                )

            info_resp = await client.get(
                GOOGLE_USERINFO_URL,
                headers={"Authorization": f"Bearer {access_token}"},
            )
            if info_resp.status_code != 200:
                raise HTTPException(status_code=401, detail="Failed to fetch Google user profile.")
            profile = info_resp.json()

        email = (profile.get("email") or "").strip().lower()
        email_verified = bool(profile.get("email_verified"))
        if not email or not email_verified:
            raise HTTPException(status_code=403, detail="Google account email is not verified.")

        if not self.is_email_allowed(email):
            raise HTTPException(
                status_code=403,
                detail=f"Access denied: {email} is not on this portal's allowlist.",
            )

        return self.db.upsert_user(
            email,
            google_sub=profile.get("sub"),
            display_name=profile.get("name") or "",
        )

    def _session_version_key(self, user_id: int) -> str:
        return f"session_version:{user_id}"

    def _session_version(self, user_id: int) -> str:
        return self.db.get_kv(self._session_version_key(user_id)) or ""

    def revoke_user_sessions(self, user_id: int) -> None:
        """Rotates the user's session version so existing cookies stop working on every device."""
        self.db.set_kv(self._session_version_key(user_id), secrets.token_urlsafe(16))

    def set_session_cookie(self, response: Response, user: dict[str, Any]) -> None:
        sv = self._session_version(user["id"])
        token = self.session_signer.dumps({"uid": user["id"], "email": user["email"], "sv": sv})
        response.set_cookie(
            key=SESSION_COOKIE,
            value=token,
            max_age=SESSION_MAX_AGE_SECONDS,
            httponly=True,
            secure=self.settings.is_https,
            samesite="lax",
            path="/",
        )
        response.delete_cookie(OAUTH_STATE_COOKIE, path="/")

    def clear_session_cookie(self, response: Response) -> None:
        response.delete_cookie(SESSION_COOKIE, path="/")
        response.delete_cookie(OAUTH_STATE_COOKIE, path="/")

    def get_current_user(self, request: Request) -> dict[str, Any] | None:
        raw_cookie = request.cookies.get(SESSION_COOKIE)
        if not raw_cookie:
            return None
        try:
            payload = self.session_signer.loads(raw_cookie, max_age=SESSION_MAX_AGE_SECONDS)
        except (BadSignature, SignatureExpired):
            return None

        uid = payload.get("uid")
        if not isinstance(uid, int):
            return None
        user = self.db.get_user_by_id(uid)
        if not user:
            return None
        # Re-verify allowlist on every request so revoking an email takes effect immediately
        if not (self.is_email_allowed(user["email"]) or self._is_dev_user(user["email"])):
            return None
        expected_sv = self._session_version(user["id"])
        cookie_sv = payload.get("sv")
        if cookie_sv is None:
            cookie_sv = ""
        if not isinstance(cookie_sv, str) or not secrets.compare_digest(cookie_sv, expected_sv):
            return None
        return user

    def require_user(self, request: Request) -> dict[str, Any]:
        user = self.get_current_user(request)
        if not user:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication required.",
            )
        return user

    def is_myarc_owner(self, user: dict[str, Any] | None) -> bool:
        """True if this user is permitted to invoke server-side myarc.ca credentials."""
        if not user:
            return False
        email = (user.get("email") or "").strip().lower()
        if not email:
            return False
        if self.settings.myarc_owner_emails:
            return email in self.settings.myarc_owner_emails
        # No owner configured: nobody may use the stored myarc.ca login, except the local dev user.
        return self._is_dev_user(email)

    def require_myarc_owner(self, request: Request) -> dict[str, Any]:
        user = self.require_user(request)
        if not self.is_myarc_owner(user):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    "Server-side myarc.ca sync is restricted to the portal owner. "
                    "Please upload your Arc CSV instead."
                ),
            )
        return user
