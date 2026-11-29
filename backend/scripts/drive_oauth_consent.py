"""
Get the Google Drive refresh token the app uses (`DRIVE_REFRESH_TOKEN`). Run it once, locally.

    cd backend
    .venv/bin/python scripts/drive_oauth_consent.py            # reads DRIVE_CLIENT_ID / _SECRET from the env or .env
    .venv/bin/python scripts/drive_oauth_consent.py --client-id ... --client-secret ...

Before running it, in the GCP console (APIs & Services):
  1. Enable the Google Drive API.
  2. Configure the OAuth consent screen, add the Drive scope, and publish it
     ("In production"); in "Testing", Google expires the token after 7 days.
     An unverified app is fine for your own account: click "Advanced" on the warning.
  3. Create an OAuth client ID of type "Desktop app".

The script opens the browser, you consent with the Google account whose Drive the
app will use, and it prints the refresh token. Put it in `backend/.env` (or the
deployed service's environment) and never commit it: it gives full access to that
Drive until revoked (https://myaccount.google.com/permissions).

Only needs python-dotenv, already installed with pydantic-settings.
"""

import argparse
import base64
import hashlib
import http.server
import json
import os
import secrets
import sys
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from dotenv import load_dotenv

AUTH_URI = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URI = "https://oauth2.googleapis.com/token"
DRIVE_SCOPE = "https://www.googleapis.com/auth/drive"


def _wait_for_code(expected_state: str) -> tuple[http.server.HTTPServer, dict[str, str]]:
    """Start a one-shot loopback server; the caller handles one request on it."""
    result: dict[str, str] = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            params = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(self.path).query))
            if params.get("state") != expected_state:
                result["error"] = "state mismatch (possible forged redirect)"
            elif "error" in params:
                result["error"] = params["error"]
            else:
                result["code"] = params.get("code", "")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            message = "Consent received, you can close this tab." if "code" in result else "Consent failed."
            self.wfile.write(message.encode())

        def log_message(self, *args: object) -> None:  # keep the code out of the terminal
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    return server, result


def main() -> int:
    load_dotenv()
    parser = argparse.ArgumentParser(description=(__doc__ or "").strip().split("\n\n")[0])
    parser.add_argument("--client-id", default=os.environ.get("DRIVE_CLIENT_ID"))
    parser.add_argument("--client-secret", default=os.environ.get("DRIVE_CLIENT_SECRET"))
    args = parser.parse_args()
    if not args.client_id or not args.client_secret:
        parser.error("pass --client-id and --client-secret, or set DRIVE_CLIENT_ID and DRIVE_CLIENT_SECRET")

    state = secrets.token_urlsafe(16)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()

    server, result = _wait_for_code(state)
    redirect_uri = f"http://127.0.0.1:{server.server_port}"
    auth_url = AUTH_URI + "?" + urllib.parse.urlencode(
        {
            "client_id": args.client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": DRIVE_SCOPE,
            "access_type": "offline",  # ask for a refresh token
            "prompt": "consent",  # always return one, even if consent was given before
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
    )
    print(f"Opening the browser. If it does not open, visit:\n\n{auth_url}\n", file=sys.stderr)
    webbrowser.open(auth_url)
    server.handle_request()
    server.server_close()

    if "code" not in result or not result["code"]:
        print(f"Consent failed: {result.get('error', 'no code returned')}", file=sys.stderr)
        return 1

    body = urllib.parse.urlencode(
        {
            "code": result["code"],
            "client_id": args.client_id,
            "client_secret": args.client_secret,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
            "code_verifier": verifier,
        }
    ).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(TOKEN_URI, data=body), timeout=30) as response:
            tokens = json.load(response)
    except urllib.error.HTTPError as e:
        print(f"Token exchange failed ({e.code}): {e.read().decode(errors='replace')}", file=sys.stderr)
        return 1

    refresh_token = tokens.get("refresh_token")
    if not refresh_token:
        print("Google returned no refresh token; revoke the app's access and run again.", file=sys.stderr)
        return 1
    if DRIVE_SCOPE not in tokens.get("scope", "").split():
        print("Warning: the Drive scope was not granted (tick the Drive checkbox on consent).", file=sys.stderr)

    print("Add this line to backend/.env (keep it secret):\n", file=sys.stderr)
    print(f"DRIVE_REFRESH_TOKEN={refresh_token}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
