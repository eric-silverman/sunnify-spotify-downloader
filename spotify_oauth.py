"""Spotify OAuth (PKCE) + lightweight Web API client for Sunnify.

This module lets a user log into *their own* Spotify account and browse their
library (playlists, saved albums, liked songs) so those can be queued for
download. It only ever reads metadata — Spotify's Web API does not expose audio
— so the actual download still flows through the existing URL-based pipeline
(playlist/album/track URLs are expanded and the audio is sourced from YouTube).

Design notes:
- Uses the Authorization Code flow with PKCE, the correct secret-less flow for
  a desktop/native app. No client secret is stored anywhere; the user supplies
  only a Client ID (from a free app they register at developer.spotify.com).
- Everything here is Qt-free so it can be unit-tested without a QApplication.
  The Qt layer (Spotify_Downloader.py) drives the browser/callback/threads.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlencode, urlparse

import requests

# Read-only scopes: private/collaborative playlists + the saved-tracks/albums
# library. No write, no playback, no streaming scope (we never touch audio).
SCOPES = "playlist-read-private playlist-read-collaborative user-library-read"

AUTHORIZE_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"
API_BASE = "https://api.spotify.com/v1"

# Default loopback redirect. Must be registered verbatim in the user's Spotify
# app settings (Spotify allows http only for explicit loopback addresses).
DEFAULT_REDIRECT_URI = "http://127.0.0.1:8888/callback"


class OAuthError(Exception):
    """Raised for any login / token / API failure surfaced to the user."""


# --- PKCE helpers ---------------------------------------------------------


def generate_code_verifier(length: int = 64) -> str:
    """Return a high-entropy PKCE code verifier (RFC 7636: 43-128 chars)."""
    length = max(43, min(128, length))
    # token_urlsafe yields the unreserved [A-Za-z0-9_-] alphabet PKCE allows.
    verifier = secrets.token_urlsafe(96)
    return verifier[:length]


def code_challenge(verifier: str) -> str:
    """Return the S256 PKCE challenge for a verifier (base64url, no padding)."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def build_authorize_url(
    client_id: str,
    redirect_uri: str,
    challenge: str,
    state: str,
    scopes: str = SCOPES,
) -> str:
    """Build the Spotify authorize URL the user's browser is sent to."""
    params = {
        "client_id": client_id,
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "scope": scopes,
        "code_challenge_method": "S256",
        "code_challenge": challenge,
        "state": state,
    }
    return f"{AUTHORIZE_URL}?{urlencode(params)}"


# --- Token exchange / refresh --------------------------------------------


def exchange_code(
    client_id: str,
    code: str,
    redirect_uri: str,
    code_verifier: str,
    session: requests.Session | None = None,
) -> dict:
    """Trade an authorization code for an access + refresh token."""
    data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "client_id": client_id,
        "code_verifier": code_verifier,
    }
    return _post_token(data, session)


def refresh_access_token(
    client_id: str,
    refresh_token: str,
    session: requests.Session | None = None,
) -> dict:
    """Get a fresh access token from a stored refresh token.

    Spotify may or may not return a new refresh_token; callers should keep the
    old one if a new one is absent.
    """
    data = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": client_id,
    }
    return _post_token(data, session)


def _post_token(data: dict, session: requests.Session | None) -> dict:
    http = session or requests
    try:
        resp = http.post(TOKEN_URL, data=data, timeout=30)
    except requests.RequestException as exc:
        raise OAuthError(f"Network error contacting Spotify: {exc}") from exc
    if resp.status_code != 200:
        detail = _safe_error(resp)
        raise OAuthError(f"Spotify token request failed ({resp.status_code}): {detail}")
    try:
        return resp.json()
    except ValueError as exc:
        raise OAuthError("Spotify returned an unreadable token response") from exc


def _safe_error(resp: requests.Response) -> str:
    try:
        body = resp.json()
    except ValueError:
        return resp.text[:200]
    if isinstance(body, dict):
        # Token endpoint uses {error, error_description}; API uses {error:{message}}.
        if "error_description" in body:
            return str(body.get("error_description"))
        err = body.get("error")
        if isinstance(err, dict):
            return str(err.get("message", err))
        if err:
            return str(err)
    return str(body)[:200]


# --- Loopback callback server --------------------------------------------


class _CallbackHandler(BaseHTTPRequestHandler):
    """Captures the single OAuth redirect, then tells the browser it's done."""

    def do_GET(self):  # noqa: N802 (http.server API)
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        self.server.oauth_code = (query.get("code") or [None])[0]
        self.server.oauth_state = (query.get("state") or [None])[0]
        self.server.oauth_error = (query.get("error") or [None])[0]
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        message = (
            "Login failed - you can close this tab and return to Sunnify."
            if self.server.oauth_error
            else "Sunnify is now connected to Spotify. You can close this tab."
        )
        self.wfile.write(
            f"<html><body style='font-family:sans-serif;text-align:center;"
            f"margin-top:80px'><h2>{message}</h2></body></html>".encode()
        )

    def log_message(self, *_args):  # silence default stderr logging
        pass


class CallbackServer:
    """One-shot loopback HTTP server that waits for the OAuth redirect.

    Bound to the host/port of the redirect URI. wait() blocks (with a timeout)
    until the browser hits /callback, then returns (code, state, error).
    """

    def __init__(self, redirect_uri: str = DEFAULT_REDIRECT_URI):
        parsed = urlparse(redirect_uri)
        self._host = parsed.hostname or "127.0.0.1"
        self._port = parsed.port or 8888
        self._httpd: HTTPServer | None = None

    def start(self) -> None:
        try:
            self._httpd = HTTPServer((self._host, self._port), _CallbackHandler)
        except OSError as exc:
            raise OAuthError(
                f"Could not start the login listener on {self._host}:{self._port} ({exc}). "
                "Is another login in progress?"
            ) from exc
        self._httpd.oauth_code = None
        self._httpd.oauth_state = None
        self._httpd.oauth_error = None
        threading.Thread(target=self._httpd.serve_forever, daemon=True).start()

    def wait(self, timeout: float = 180.0) -> tuple[str | None, str | None, str | None]:
        """Block until the redirect arrives or `timeout` seconds elapse."""
        assert self._httpd is not None, "start() must be called first"
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._httpd.oauth_code is not None or self._httpd.oauth_error is not None:
                break
            time.sleep(0.1)
        return (
            self._httpd.oauth_code,
            self._httpd.oauth_state,
            self._httpd.oauth_error,
        )

    def close(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None


# --- Web API client + response parsing -----------------------------------


def _spotify_url(kind: str, spotify_id: str) -> str:
    return f"https://open.spotify.com/{kind}/{spotify_id}"


def parse_playlists(payload: dict) -> list[dict]:
    """Extract the fields we display from a /me/playlists page."""
    items = []
    for entry in (payload or {}).get("items", []):
        if not entry or not entry.get("id"):
            continue
        owner = (entry.get("owner") or {}).get("display_name") or ""
        items.append(
            {
                "name": entry.get("name") or "Untitled playlist",
                "url": _spotify_url("playlist", entry["id"]),
                "track_count": (entry.get("tracks") or {}).get("total") or 0,
                "owner": owner,
            }
        )
    return items


def parse_albums(payload: dict) -> list[dict]:
    """Extract album fields from a /me/albums page."""
    items = []
    for entry in (payload or {}).get("items", []):
        album = (entry or {}).get("album") or {}
        if not album.get("id"):
            continue
        artists = ", ".join(a.get("name", "") for a in album.get("artists", []) if a)
        items.append(
            {
                "name": album.get("name") or "Untitled album",
                "url": _spotify_url("album", album["id"]),
                "track_count": album.get("total_tracks") or 0,
                "artists": artists,
            }
        )
    return items


def parse_liked_tracks(payload: dict) -> list[dict]:
    """Extract individual saved tracks from a /me/tracks page.

    Liked Songs has no playlist URL, so each track is surfaced as its own
    open.spotify.com/track URL for the queue to download individually.
    """
    items = []
    for entry in (payload or {}).get("items", []):
        track = (entry or {}).get("track") or {}
        if not track.get("id"):
            continue
        artists = ", ".join(a.get("name", "") for a in track.get("artists", []) if a)
        name = track.get("name") or "Unknown track"
        items.append(
            {
                "name": name,
                "url": _spotify_url("track", track["id"]),
                "label": f"{name} - {artists}".strip(" -"),
            }
        )
    return items


class SpotifyUserClient:
    """Reads the signed-in user's library via the Spotify Web API.

    Holds only an access token (the Qt layer refreshes it when needed). All
    methods page through results so libraries larger than one page are complete.
    """

    def __init__(self, access_token: str, session: requests.Session | None = None):
        self._token = access_token
        self._session = session or requests.Session()

    def _get(self, url: str, params: dict | None = None) -> dict:
        try:
            resp = self._session.get(
                url,
                params=params,
                headers={"Authorization": f"Bearer {self._token}"},
                timeout=30,
            )
        except requests.RequestException as exc:
            raise OAuthError(f"Network error talking to Spotify: {exc}") from exc
        if resp.status_code == 401:
            raise OAuthError("Spotify session expired")
        if resp.status_code != 200:
            raise OAuthError(f"Spotify API error ({resp.status_code}): {_safe_error(resp)}")
        try:
            return resp.json()
        except ValueError as exc:
            raise OAuthError("Spotify returned an unreadable response") from exc

    def _paged(self, path: str, parser, limit: int = 50, hard_cap: int = 10000) -> list[dict]:
        """Follow `next` links, parsing each page, up to a sanity cap."""
        url = f"{API_BASE}{path}"
        params: dict | None = {"limit": limit}
        out: list[dict] = []
        while url and len(out) < hard_cap:
            page = self._get(url, params=params)
            out.extend(parser(page))
            url = page.get("next")
            params = None  # `next` already carries limit/offset
        return out

    def get_playlists(self) -> list[dict]:
        return self._paged("/me/playlists", parse_playlists)

    def get_saved_albums(self) -> list[dict]:
        return self._paged("/me/albums", parse_albums)

    def get_liked_tracks(self) -> list[dict]:
        return self._paged("/me/tracks", parse_liked_tracks)
