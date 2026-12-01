"""
Authentication handlers for NetSuite REST Web Services and RESTlets.

* OAuth2ClientCredentials – OAuth 2.0 machine-to-machine (client credentials
  with a JWT signed by a certificate uploaded to NetSuite). This is the method
  NetSuite recommends for new integrations.
* token_based_auth – OAuth 1.0a Token-Based Authentication (legacy, but still
  common in existing accounts).
"""
import logging
import threading
import time
import uuid
from pathlib import Path

import requests

from .exceptions import NetSuiteAuthError

logger = logging.getLogger("netsuite")


def account_host(account_id: str) -> str:
    """'1234567_SB1' -> '1234567-sb1' (the form used in NetSuite hostnames)."""
    return account_id.strip().lower().replace("_", "-")


def account_realm(account_id: str) -> str:
    """'1234567-sb1' -> '1234567_SB1' (the form used as the OAuth 1.0 realm)."""
    return account_id.strip().upper().replace("-", "_")


class OAuth2ClientCredentials(requests.auth.AuthBase):
    """Fetches and caches an access token using the OAuth 2.0 client credentials flow."""

    SCOPES = ["rest_webservices", "restlets"]

    def __init__(self, account_id, client_id, certificate_id, private_key_path="", algorithm="PS256", timeout=60,
                 private_key=""):
        if not all([account_id, client_id, certificate_id]) or not (private_key or private_key_path):
            raise NetSuiteAuthError(
                "OAuth 2.0 needs the account ID, client ID, certificate ID and private key "
                "(Setup → NetSuite connection)."
            )
        self.token_url = (
            f"https://{account_host(account_id)}.suitetalk.api.netsuite.com/services/rest/auth/oauth2/v1/token"
        )
        self.client_id = client_id
        self.certificate_id = certificate_id
        self.private_key_path = Path(private_key_path) if private_key_path else None
        self.private_key = private_key.encode() if private_key else None
        self.algorithm = algorithm
        self.timeout = timeout
        self._token = None
        self._expires_at = 0.0
        self._lock = threading.Lock()

    def _client_assertion(self) -> str:
        import jwt  # PyJWT

        now = int(time.time())
        payload = {
            "iss": self.client_id,
            "scope": self.SCOPES,
            "aud": self.token_url,
            "iat": now,
            "exp": now + 300,
            "jti": uuid.uuid4().hex,
        }
        try:
            key = self.private_key or self.private_key_path.read_bytes()
            return jwt.encode(payload, key, algorithm=self.algorithm,
                              headers={"kid": self.certificate_id, "typ": "JWT"})
        except (OSError, ValueError, jwt.PyJWTError) as exc:
            # e.g. a pasted key that is not a complete PEM private key: a sign-in error, not a crash
            raise NetSuiteAuthError(
                f"The private key on the NetSuite connection cannot be used to sign in ({exc}). "
                "Paste the whole private key file in Setup → NetSuite connection.") from exc

    def get_token(self) -> str:
        with self._lock:
            if self._token and time.time() < self._expires_at - 60:
                return self._token
            from .integration_log import activity, record_call

            form = {
                "grant_type": "client_credentials",
                "client_assertion_type": "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
                "client_assertion": self._client_assertion(),
            }
            started = time.monotonic()
            try:
                resp = requests.post(self.token_url, data=form, timeout=self.timeout)
            except requests.RequestException as exc:
                with activity("OAuth 2.0 access token"):
                    record_call(direction="outbound", method="POST", endpoint=self.token_url, payload=form,
                                error=str(exc), duration_ms=int((time.monotonic() - started) * 1000))
                raise NetSuiteAuthError(f"Could not reach NetSuite: {exc}") from exc
            with activity("OAuth 2.0 access token"):  # token response body is never stored
                record_call(direction="outbound", method="POST", endpoint=self.token_url, payload=form,
                            response_status=resp.status_code,
                            response_body="" if resp.status_code == 200 else resp.text,
                            success=resp.status_code == 200,
                            duration_ms=int((time.monotonic() - started) * 1000))
            if resp.status_code != 200:
                raise NetSuiteAuthError(f"Token request failed ({resp.status_code}): {resp.text[:500]}")
            data = resp.json()
            self._token = data["access_token"]
            self._expires_at = time.time() + int(data.get("expires_in", 3600))
            logger.debug("Obtained NetSuite OAuth 2.0 access token")
            return self._token

    def __call__(self, r):
        r.headers["Authorization"] = f"Bearer {self.get_token()}"
        return r


def token_based_auth(account_id, consumer_key, consumer_secret, token_id, token_secret):
    if not all([account_id, consumer_key, consumer_secret, token_id, token_secret]):
        raise NetSuiteAuthError(
            "TBA requires NETSUITE_ACCOUNT_ID, NETSUITE_CONSUMER_KEY, NETSUITE_CONSUMER_SECRET, "
            "NETSUITE_TOKEN_ID and NETSUITE_TOKEN_SECRET."
        )
    from requests_oauthlib import OAuth1

    return OAuth1(
        client_key=consumer_key,
        client_secret=consumer_secret,
        resource_owner_key=token_id,
        resource_owner_secret=token_secret,
        signature_method="HMAC-SHA256",
        realm=account_realm(account_id),
    )
