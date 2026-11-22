"""One-time local Desktop OAuth helper to obtain a Google Drive refresh_token.

Usage:
  python backend/scripts/auth_gdrive.py --client-id <ID> --client-secret <SECRET>
  # or
  python backend/scripts/auth_gdrive.py --client-secret-file path/to/client_secret.json
"""
from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import secrets
import sys
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import Request, urlopen
import webbrowser

SCOPE = "https://www.googleapis.com/auth/drive openid email"


def main() -> int:
    parser = argparse.ArgumentParser(description="Obtain an offline Google Drive OAuth refresh_token.")
    parser.add_argument("--client-secret-file", help="Path to Desktop OAuth client_secret_*.json downloaded from GCP")
    parser.add_argument("--client-id", help="OAuth Client ID")
    parser.add_argument("--client-secret", help="OAuth Client Secret")
    parser.add_argument("--port", type=int, default=8765, help="Local callback port (default: 8765)")
    args = parser.parse_args()

    client_id = (args.client_id or "").strip()
    client_secret = (args.client_secret or "").strip()
    if args.client_secret_file:
        with open(args.client_secret_file, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        cfg = raw.get("installed") or raw.get("web") or raw
        client_id = str(cfg["client_id"]).strip()
        client_secret = str(cfg["client_secret"]).strip()

    if not client_id or not client_secret:
        print("Provide either --client-secret-file or both --client-id and --client-secret.", file=sys.stderr)
        return 1

    redirect_uri = f"http://127.0.0.1:{args.port}/callback"
    expected_state = secrets.token_urlsafe(16)
    captured = {"code": None, "error": None}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            if (qs.get("state") or [None])[0] != expected_state:
                captured["error"] = "Invalid state"
            else:
                captured["code"] = (qs.get("code") or [None])[0]
                captured["error"] = (qs.get("error") or [None])[0]
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"<h2>Authorized. You may close this tab and return to the terminal.</h2>")

        def log_message(self, format, *a):  # noqa: A002
            pass

    params = urlencode(
        {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": SCOPE,
            "state": expected_state,
            "access_type": "offline",
            "prompt": "consent",
        }
    )
    auth_url = f"https://accounts.google.com/o/oauth2/v2/auth?{params}"
    print("Opening browser to authorize Google Drive...")
    print(auth_url)
    webbrowser.open(auth_url)

    server = HTTPServer(("127.0.0.1", args.port), Handler)
    server.handle_request()
    server.server_close()

    if captured["error"] or not captured["code"]:
        print(f"Authorization failed: {captured['error'] or 'No code returned'}", file=sys.stderr)
        return 1

    body = urlencode(
        {
            "code": captured["code"],
            "client_id": client_id,
            "client_secret": client_secret,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
        }
    ).encode("utf-8")
    req = Request(
        "https://oauth2.googleapis.com/token",
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    with urlopen(req, timeout=20) as res:
        tok = json.loads(res.read().decode("utf-8"))

    refresh_token = tok.get("refresh_token")
    if not refresh_token:
        print("No refresh_token returned. Revoke grant and re-run with prompt=consent.", file=sys.stderr)
        return 1

    print("\nSuccess! Save these into /home/Asus/cms_obgortka/.env (or Admin Panel -> Google Drive):\n")
    print(f"GDRIVE_CLIENT_ID={client_id}")
    print(f"GDRIVE_CLIENT_SECRET={client_secret}")
    print(f"GDRIVE_REFRESH_TOKEN={refresh_token}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
