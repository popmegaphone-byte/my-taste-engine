#!/usr/bin/env python3
"""spotify_utils.py — Shared Spotify utilities for the Taste Engine.

Provides OAuth token refresh, track search, and playback push.
Extracted from play.py and play_music.py as part of P-132.
"""

import base64
import json
import os
import urllib.parse
import urllib.request

# --- Constants ---
ENV_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".env")
HTTP_TIMEOUT = 15  # seconds
TOKEN_URL = "https://accounts.spotify.com/api/token"
PLAY_URL = "https://api.spotify.com/v1/me/player/play"
SEARCH_URL = "https://api.spotify.com/v1/search"


def load_env():
    """Load .env file into os.environ if not already loaded."""
    if not os.path.exists(ENV_PATH):
        return
    with open(ENV_PATH, "r") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "=" in line:
                key, val = line.split("=", 1)
                os.environ.setdefault(key, val)


def get_access_token():
    """Exchange the refresh token for a short-lived Spotify access token."""
    load_env()
    client_id = os.environ.get("SPOTIFY_CLIENT_ID")
    client_secret = os.environ.get("SPOTIFY_CLIENT_SECRET")
    refresh_token = os.environ.get("SPOTIFY_REFRESH_TOKEN")

    if not all([client_id, client_secret, refresh_token]):
        missing = [k for k, v in [
            ("SPOTIFY_CLIENT_ID", client_id),
            ("SPOTIFY_CLIENT_SECRET", client_secret),
            ("SPOTIFY_REFRESH_TOKEN", refresh_token),
        ] if not v]
        raise RuntimeError(f"Missing Spotify credentials: {', '.join(missing)}")

    auth_base64 = base64.b64encode(
        f"{client_id}:{client_secret}".encode("utf-8")
    ).decode("utf-8")

    headers = {
        "Authorization": f"Basic {auth_base64}",
        "Content-Type": "application/x-www-form-urlencoded",
    }
    data = urllib.parse.urlencode({
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
    }).encode("utf-8")

    req = urllib.request.Request(TOKEN_URL, data=data, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
        return json.loads(resp.read().decode("utf-8"))["access_token"]


def search_tracks(token, query, limit=3):
    """Search Spotify for tracks. Returns list of (uri, artist, title) tuples.

    Args:
        token: Spotify access token
        query: Search query (e.g. "artist:Radiohead" or "Radiohead Weird Fishes")
        limit: Max results per search
    """
    encoded = urllib.parse.quote(query)
    url = f"{SEARCH_URL}?q={encoded}&type=track&limit={limit}"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as res:
            data = json.loads(res.read().decode("utf-8"))
            items = data.get("tracks", {}).get("items", [])
            return [
                (item["uri"], item["artists"][0]["name"], item["name"])
                for item in items
            ]
    except Exception:
        return []


def search_track_by_name(token, artist, title):
    """Search for a specific track by artist + title. Returns URI or None."""
    results = search_tracks(token, f"artist:{artist} track:{title}", limit=1)
    if results:
        return results[0][0]  # URI
    # Fallback: looser search
    results = search_tracks(token, f"{artist} {title}", limit=1)
    return results[0][0] if results else None


def play_uris(token, uris):
    """Start playback of the given track URIs on the active Spotify device.

    Args:
        token: Spotify access token
        uris: List of Spotify track URIs

    Returns:
        True on success, False on failure
    """
    if not uris:
        print("No tracks to play.")
        return False

    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    data = json.dumps({"uris": uris}).encode("utf-8")
    try:
        req = urllib.request.Request(PLAY_URL, data=data, headers=headers, method="PUT")
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            return True
    except urllib.error.HTTPError as e:
        if e.code == 404:
            print("❌ No active Spotify device. Open Spotify on your phone or PC.")
        elif e.code == 403:
            print("❌ Premium required or device is busy.")
        else:
            print(f"❌ Spotify playback error: {e.code}")
        try:
            err_body = e.read().decode("utf-8")
            print(f"   Detail: {err_body[:200]}")
        except Exception:
            pass
        return False


def resolve_and_play(tracks):
    """High-level: take a list of (artist, title) tuples, resolve to URIs, play.

    Args:
        tracks: List of (artist, title) tuples or dicts with 'artist' and 'title' keys

    Returns:
        (played_count, total_count, tracklist) where tracklist is list of
        (artist, title, uri) for successfully resolved tracks
    """
    load_env()
    token = get_access_token()

    resolved = []
    for item in tracks:
        if isinstance(item, dict):
            artist = item.get("artist", "")
            title = item.get("title", "")
        else:
            artist, title = item[0], item[1]

        uri = search_track_by_name(token, artist, title)
        if uri:
            resolved.append((artist, title, uri))

    if not resolved:
        print("❌ Could not find any tracks on Spotify.")
        return 0, len(tracks), []

    uris = [r[2] for r in resolved]
    success = play_uris(token, uris)

    if success:
        print(f"🎶 Playing {len(resolved)} tracks:")
        for i, (artist, title, _) in enumerate(resolved, 1):
            print(f"   {i}. {artist} — {title}")

    return len(resolved) if success else 0, len(tracks), resolved


if __name__ == "__main__":
    import sys
    if len(sys.argv) < 2:
        print("Usage: python3 spotify_utils.py <uri1,uri2,...>")
        print("   or: python3 spotify_utils.py --search 'artist:Radiohead'")
        sys.exit(1)

    load_env()

    if sys.argv[1] == "--search":
        query = " ".join(sys.argv[2:])
        token = get_access_token()
        results = search_tracks(token, query, limit=5)
        for uri, artist, title in results:
            print(f"  {artist} — {title} [{uri}]")
    else:
        uris = sys.argv[1].split(",")
        token = get_access_token()
        if play_uris(token, uris):
            print("✅ Playback started!")
        else:
            sys.exit(1)
