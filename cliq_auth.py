"""
Zoho OAuth2 authentication for Cliq API.

Flow (server-based app, release-ready):
  1. First run: opens browser → user logs in → authorizes → localhost callback catches code
  2. Exchanges code for access_token (1hr) + refresh_token (permanent)
  3. Stores both in token.json
  4. Subsequent runs: uses access_token directly; on 401, refreshes and retries

Zero external dependencies — uses urllib.request + http.server from stdlib.
"""

import json
import logging
import webbrowser
import urllib.request
import urllib.parse
import urllib.error
from http.server import HTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from typing import Optional

logger = logging.getLogger("cliq_auth")

# token.json lives next to this script
TOKEN_PATH = Path(__file__).parent / "token.json"


# ─── Local OAuth Callback Server ─────────────────────────────────────────────

class _OAuthCallbackHandler(BaseHTTPRequestHandler):
    """Tiny HTTP handler that catches the OAuth redirect and extracts the code."""

    auth_code: Optional[str] = None
    error: Optional[str] = None

    def do_GET(self):
        query = urllib.parse.urlparse(self.path).query
        params = urllib.parse.parse_qs(query)

        if "code" in params:
            _OAuthCallbackHandler.auth_code = params["code"][0]
            self._respond(
                200,
                "<html><body style='font-family:sans-serif;text-align:center;padding:60px'>"
                "<h2>✅ Authorization successful!</h2>"
                "<p>You can close this tab and return to the terminal.</p>"
                "</body></html>",
            )
        elif "error" in params:
            _OAuthCallbackHandler.error = params.get("error", ["unknown"])[0]
            self._respond(
                400,
                "<html><body style='font-family:sans-serif;text-align:center;padding:60px'>"
                f"<h2>❌ Authorization failed</h2><p>{_OAuthCallbackHandler.error}</p>"
                "</body></html>",
            )
        else:
            self._respond(404, "Not found")

    def _respond(self, code: int, body: str):
        self.send_response(code)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, format, *args):
        pass  # suppress noisy HTTP logs


# ─── Token Store ─────────────────────────────────────────────────────────────

class TokenStore:
    """
    Read/write token.json — holds refresh_token + cached access_token.

    No expiry timestamps stored — we use error-driven refresh:
    just use the access_token until the API returns 401, then refresh.
    """

    def __init__(self, path: Path = TOKEN_PATH):
        self.path = path
        self._data: dict = {}
        self._load()

    def _load(self):
        if self.path.exists():
            try:
                with open(self.path, "r") as f:
                    self._data = json.load(f)
            except (json.JSONDecodeError, OSError):
                self._data = {}

    def save(self):
        with open(self.path, "w") as f:
            json.dump(self._data, f, indent=2)

    @property
    def refresh_token(self) -> Optional[str]:
        return self._data.get("refresh_token")

    @refresh_token.setter
    def refresh_token(self, value: str):
        self._data["refresh_token"] = value

    @property
    def access_token(self) -> Optional[str]:
        return self._data.get("access_token")

    @access_token.setter
    def access_token(self, value: str):
        self._data["access_token"] = value

    @property
    def api_domain(self) -> str:
        return self._data.get("api_domain", "")

    @api_domain.setter
    def api_domain(self, value: str):
        self._data["api_domain"] = value

    def has_refresh_token(self) -> bool:
        return bool(self.refresh_token)

    def clear(self):
        self._data = {}
        if self.path.exists():
            self.path.unlink()


# ─── OAuth Client ────────────────────────────────────────────────────────────

class CliqAuth:
    """
    Handles the full Zoho OAuth2 lifecycle for Cliq API access.

    Error-driven refresh strategy:
      - Always try the stored access_token first
      - On 401 → refresh using refresh_token → retry once
      - No expiry tracking, no polling

    Usage:
        auth = CliqAuth(cliq_config)
        if not auth.is_authenticated():
            auth.login()  # opens browser
        token = auth.get_access_token()  # returns current token
    """

    def __init__(self, cliq_config: dict):
        self.client_id: str = cliq_config.get("client_id", "")
        self.client_secret: str = cliq_config.get("client_secret", "")
        self.accounts_url: str = cliq_config.get("accounts_url", "https://accounts.zoho.in")
        self.redirect_port: int = cliq_config.get("redirect_port", 8877)
        self.scope: str = cliq_config.get("scope", "ZohoCliq.search.READ")
        self.redirect_uri = f"http://localhost:{self.redirect_port}"
        self.store = TokenStore()

    def is_authenticated(self) -> bool:
        """Check if user has authorized (has a refresh token)."""
        return self.store.has_refresh_token()

    def login(self) -> bool:
        """
        Run the full browser-based OAuth flow.
        1. Start local HTTP server on localhost:PORT
        2. Open browser to Zoho auth URL
        3. Catch redirect with authorization code
        4. Exchange code for access_token + refresh_token
        5. Save to token.json
        Returns True on success, False on failure.
        """
        if not self.client_id or not self.client_secret:
            print("  ❌ client_id / client_secret not configured in config.toml [cliq] section")
            return False

        # Build authorization URL
        auth_params = urllib.parse.urlencode({
            "client_id": self.client_id,
            "response_type": "code",
            "redirect_uri": self.redirect_uri,
            "scope": self.scope,
            "access_type": "offline",  # gives us refresh_token
            "prompt": "consent",
        })
        auth_url = f"{self.accounts_url}/oauth/v2/auth?{auth_params}"

        # Reset handler state
        _OAuthCallbackHandler.auth_code = None
        _OAuthCallbackHandler.error = None

        # Start local server to catch redirect
        try:
            server = HTTPServer(("localhost", self.redirect_port), _OAuthCallbackHandler)
        except OSError as e:
            print(f"  ❌ Could not start local server on port {self.redirect_port}: {e}")
            print(f"     Is something else using that port?")
            return False

        server.timeout = 120  # 2 min timeout

        print(f"\n  🌐 Opening browser for Zoho login...")
        print(f"     If the browser doesn't open, visit this URL:\n")
        print(f"     {auth_url}\n")
        print(f"  ⏳ Waiting for authorization (timeout: 2 min)...\n")

        webbrowser.open(auth_url)

        # Wait for the callback (blocks until request or timeout)
        while _OAuthCallbackHandler.auth_code is None and _OAuthCallbackHandler.error is None:
            server.handle_request()

        server.server_close()

        if _OAuthCallbackHandler.error:
            print(f"  ❌ Authorization failed: {_OAuthCallbackHandler.error}")
            return False

        if not _OAuthCallbackHandler.auth_code:
            print(f"  ❌ No authorization code received (timed out?)")
            return False

        # Exchange code for tokens
        code = _OAuthCallbackHandler.auth_code
        print(f"  ✅ Authorization code received, exchanging for tokens...")

        return self._exchange_code(code)

    def _exchange_code(self, code: str) -> bool:
        """Exchange authorization code for access_token + refresh_token."""
        data = urllib.parse.urlencode({
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self.redirect_uri,
        }).encode()

        try:
            req = urllib.request.Request(
                f"{self.accounts_url}/oauth/v2/token",
                data=data,
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                result = json.loads(resp.read().decode())
        except (urllib.error.URLError, json.JSONDecodeError) as e:
            print(f"  ❌ Token exchange failed: {e}")
            return False

        if "error" in result:
            print(f"  ❌ Token exchange error: {result.get('error')}")
            return False

        # Save tokens — no expiry timestamp, we use error-driven refresh
        self.store.access_token = result["access_token"]
        self.store.refresh_token = result["refresh_token"]
        self.store.api_domain = result.get("api_domain", "")
        self.store.save()

        print(f"  ✅ Logged in successfully! Tokens saved to token.json")
        return True

    def get_access_token(self) -> Optional[str]:
        """
        Get the current access token.
        Callers should use call_api() instead for auto-retry on 401.
        Returns None if not authenticated.
        """
        if not self.is_authenticated():
            return None
        return self.store.access_token

    def refresh(self) -> Optional[str]:
        """
        Use refresh_token to get a new access_token.
        Called when an API call returns 401.
        Returns the new access_token, or None on failure.
        """
        if not self.store.refresh_token:
            return None

        data = urllib.parse.urlencode({
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "grant_type": "refresh_token",
            "refresh_token": self.store.refresh_token,
        }).encode()

        try:
            req = urllib.request.Request(
                f"{self.accounts_url}/oauth/v2/token",
                data=data,
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                result = json.loads(resp.read().decode())
        except (urllib.error.URLError, json.JSONDecodeError) as e:
            print(f"  ⚠️  Token refresh failed: {e}")
            return None

        if "error" in result:
            err = result.get("error")
            print(f"  ⚠️  Token refresh error: {err}")
            if err == "invalid_code":
                print(f"     Refresh token revoked. Run: python main.py login")
                self.store.clear()
            return None

        self.store.access_token = result["access_token"]
        self.store.api_domain = result.get("api_domain", self.store.api_domain)
        self.store.save()

        return self.store.access_token

    def call_api(self, url: str) -> Optional[dict]:
        """
        Make a GET request to a Zoho API endpoint with auto-retry on 401.

        Error-driven flow:
          1. Try with current access_token
          2. If 401 → refresh → retry once
          3. Return parsed JSON or None

        This is the primary method callers should use.
        """
        token = self.get_access_token()
        if not token:
            logger.warning("call_api: no access token available")
            return None

        logger.debug("API GET %s", url)
        result = self._http_get(url, token)

        # If 401, refresh and retry once
        if result is None:
            logger.info("Got 401, refreshing token...")
            new_token = self.refresh()
            if new_token:
                logger.info("Token refreshed, retrying API call")
                result = self._http_get(url, new_token)
            else:
                logger.error("Token refresh failed")

        return result

    def _http_get(self, url: str, token: str) -> Optional[dict]:
        """
        Make a single GET request. Returns parsed JSON on 2xx.
        Returns None on 401 (caller should refresh and retry).
        Raises nothing — errors are printed and return None.
        """
        req = urllib.request.Request(url, method="GET")
        req.add_header("Authorization", f"Zoho-oauthtoken {token}")
        req.add_header("Accept", "application/json")

        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                body = resp.read().decode()
                logger.debug("API response (%d): %s", resp.status, body[:500])
                return json.loads(body)
        except urllib.error.HTTPError as e:
            if e.code == 401:
                logger.debug("API returned 401 for %s", url)
                return None  # signal caller to refresh
            # Other HTTP errors
            body = ""
            try:
                body = e.read().decode()[:500]
            except Exception:
                pass
            logger.warning("API error %d: %s", e.code, body)
            print(f"  ⚠️  API error {e.code}: {body[:200]}")
            return None
        except (urllib.error.URLError, json.JSONDecodeError) as e:
            logger.error("API request failed: %s", e)
            print(f"  ⚠️  API request failed: {e}")
            return None

    def logout(self):
        """Revoke tokens and clear local storage."""
        if self.store.refresh_token:
            try:
                data = urllib.parse.urlencode({
                    "token": self.store.refresh_token,
                }).encode()
                req = urllib.request.Request(
                    f"{self.accounts_url}/oauth/v2/token/revoke",
                    data=data,
                    method="POST",
                )
                urllib.request.urlopen(req, timeout=10)
                print(f"  ✅ Refresh token revoked on Zoho servers")
            except urllib.error.URLError:
                print(f"  ⚠️  Could not revoke token on server (continuing anyway)")

        self.store.clear()
        print(f"  ✅ Local tokens cleared")

    def status(self) -> dict:
        """Get current auth status."""
        if not self.is_authenticated():
            return {
                "authenticated": False,
                "message": "Not logged in. Run: python main.py login",
            }

        return {
            "authenticated": True,
            "has_access_token": bool(self.store.access_token),
            "api_domain": self.store.api_domain,
            "message": (
                f"Logged in. Access token present"
                f" (auto-refreshes on 401)"
            ),
        }


if __name__ == "__main__":
    from config_loader import load_config, get_cliq
    import sys

    cfg = load_config()
    cliq_cfg = get_cliq(cfg)
    auth = CliqAuth(cliq_cfg)

    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"

    if cmd == "login":
        auth.login()
    elif cmd == "logout":
        auth.logout()
    else:
        s = auth.status()
        print(f"  {s['message']}")
