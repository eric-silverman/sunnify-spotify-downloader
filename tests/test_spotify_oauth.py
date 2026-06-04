"""Tests for the Qt-free Spotify OAuth / Web API helpers."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

import spotify_oauth


class _FakeResp:
    def __init__(self, status, payload=None, text=""):
        self.status_code = status
        self._payload = payload
        self.text = text

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class TestPKCE:
    def test_verifier_length_clamped_and_charset(self):
        v = spotify_oauth.generate_code_verifier(64)
        assert 43 <= len(v) <= 128
        assert all(c.isalnum() or c in "-_" for c in v)

    def test_verifier_minimum_enforced(self):
        assert len(spotify_oauth.generate_code_verifier(1)) >= 43

    def test_challenge_matches_rfc7636_vector(self):
        # RFC 7636 Appendix B reference verifier/challenge pair.
        verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
        expected = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
        assert spotify_oauth.code_challenge(verifier) == expected


class TestAuthorizeUrl:
    def test_contains_required_params(self):
        url = spotify_oauth.build_authorize_url(
            "CLIENT", "http://127.0.0.1:8888/callback", "CHAL", "STATE"
        )
        assert url.startswith(spotify_oauth.AUTHORIZE_URL + "?")
        assert "client_id=CLIENT" in url
        assert "code_challenge_method=S256" in url
        assert "code_challenge=CHAL" in url
        assert "state=STATE" in url
        assert "response_type=code" in url
        # redirect_uri is url-encoded
        assert "redirect_uri=http%3A%2F%2F127.0.0.1%3A8888%2Fcallback" in url


class TestTokenExchange:
    def test_exchange_code_posts_pkce_fields(self):
        session = MagicMock()
        session.post.return_value = _FakeResp(200, {"access_token": "AT", "refresh_token": "RT"})
        out = spotify_oauth.exchange_code("CID", "CODE", "REDIR", "VERIFIER", session=session)
        assert out["access_token"] == "AT"
        sent = session.post.call_args
        data = sent.kwargs["data"]
        assert data["grant_type"] == "authorization_code"
        assert data["code"] == "CODE"
        assert data["code_verifier"] == "VERIFIER"
        assert data["client_id"] == "CID"

    def test_refresh_posts_refresh_grant(self):
        session = MagicMock()
        session.post.return_value = _FakeResp(200, {"access_token": "AT2"})
        out = spotify_oauth.refresh_access_token("CID", "RT", session=session)
        assert out["access_token"] == "AT2"
        assert session.post.call_args.kwargs["data"]["grant_type"] == "refresh_token"

    def test_token_error_raises_oautherror(self):
        session = MagicMock()
        session.post.return_value = _FakeResp(400, {"error_description": "bad code"})
        with pytest.raises(spotify_oauth.OAuthError) as exc:
            spotify_oauth.exchange_code("CID", "CODE", "REDIR", "VER", session=session)
        assert "bad code" in str(exc.value)


class TestResponseParsing:
    def test_parse_playlists(self):
        payload = {
            "items": [
                {
                    "id": "abc",
                    "name": "Road Trip",
                    "tracks": {"total": 25},
                    "owner": {"display_name": "Eric"},
                },
                {"id": None},  # skipped
            ]
        }
        (row,) = spotify_oauth.parse_playlists(payload)
        assert row["name"] == "Road Trip"
        assert row["track_count"] == 25
        assert row["owner"] == "Eric"
        assert row["url"] == "https://open.spotify.com/playlist/abc"

    def test_parse_albums(self):
        payload = {
            "items": [
                {
                    "album": {
                        "id": "alb1",
                        "name": "Rumours",
                        "total_tracks": 11,
                        "artists": [{"name": "Fleetwood Mac"}],
                    }
                }
            ]
        }
        (row,) = spotify_oauth.parse_albums(payload)
        assert row["name"] == "Rumours"
        assert row["track_count"] == 11
        assert row["artists"] == "Fleetwood Mac"
        assert row["url"] == "https://open.spotify.com/album/alb1"

    def test_parse_liked_tracks(self):
        payload = {
            "items": [
                {
                    "track": {
                        "id": "trk1",
                        "name": "Dreams",
                        "artists": [{"name": "Fleetwood Mac"}],
                    }
                }
            ]
        }
        (row,) = spotify_oauth.parse_liked_tracks(payload)
        assert row["url"] == "https://open.spotify.com/track/trk1"
        assert row["label"] == "Dreams - Fleetwood Mac"

    def test_parsers_tolerate_empty_payload(self):
        assert spotify_oauth.parse_playlists({}) == []
        assert spotify_oauth.parse_albums(None) == []
        assert spotify_oauth.parse_liked_tracks({"items": []}) == []


class TestSpotifyUserClient:
    def test_paging_follows_next_links(self):
        session = MagicMock()
        page1 = {
            "items": [{"id": "p1", "name": "One", "tracks": {"total": 1}, "owner": {}}],
            "next": "https://api.spotify.com/v1/me/playlists?offset=50",
        }
        page2 = {
            "items": [{"id": "p2", "name": "Two", "tracks": {"total": 2}, "owner": {}}],
            "next": None,
        }
        session.get.side_effect = [_FakeResp(200, page1), _FakeResp(200, page2)]
        client = spotify_oauth.SpotifyUserClient("AT", session=session)
        rows = client.get_playlists()
        assert [r["name"] for r in rows] == ["One", "Two"]
        # Bearer header sent on the first request
        assert session.get.call_args_list[0].kwargs["headers"]["Authorization"] == "Bearer AT"

    def test_401_raises_session_expired(self):
        session = MagicMock()
        session.get.return_value = _FakeResp(401, {"error": {"message": "expired"}})
        client = spotify_oauth.SpotifyUserClient("AT", session=session)
        with pytest.raises(spotify_oauth.OAuthError) as exc:
            client.get_saved_albums()
        assert "expired" in str(exc.value).lower()
