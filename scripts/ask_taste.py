"""
ask_taste.py — Taste Engine natural language query interface.

Routes queries through Layer 1 intent classification:
  - DATABASE: SQL-backed queries with auto-retry
  - VIBE: Conversational questions answered from the semantic taste profile
  - JUDGE: FaR-based taste judgments on specific named items

Layer 3 output actions (post-processing):
  - Spotify playback: triggered when user says "play" and results contain tracks

Usage:
  python3 ask_taste.py "what are my top 10 movies?"
  python3 ask_taste.py "would I like the new Dune movie?"
  python3 ask_taste.py "play my top indie songs"
"""
import argparse
import json
import os
import re
import sqlite3
import sys
import urllib.request

# --- Constants ---
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = "taste.db"
DB_TIMEOUT = 30.0
PROFILE_PATH = "./semantic_taste_profile.md"
LLM_URL = "http://litellm:4000/v1/chat/completions"
MODEL = "gpt-5.4"
ROUTER_MODEL = "gemini-3.1-flash-lite-preview"
HTTP_TIMEOUT = 60  # seconds
MAX_SQL_RETRIES = 3

# Load env file to get TMDB_API_KEY
env_path = "/data/workspace/.env"
if os.path.exists(env_path):
    with open(env_path) as f:
        for line in f:
            if line.startswith("TMDB_API_KEY="):
                os.environ["TMDB_API_KEY"] = line.strip().split("=", 1)[1]

JUDGE_MODEL = "claude-sonnet-4-6"

# --- Playback Intent Detection (Layer 3) ---
_PLAY_KEYWORDS = re.compile(
    r'\b(play|queue|put on|push to spotify|start playing|throw on|spin)\b',
    re.IGNORECASE,
)


def detect_playback_intent(query):
    """Return True if the user wants music pushed to Spotify."""
    return bool(_PLAY_KEYWORDS.search(query))


def try_spotify_push(results, user_query):
    """Layer 3: If playback was requested and results contain tracks, push to Spotify.

    Returns True if playback was triggered, False otherwise.
    """
    if not detect_playback_intent(user_query):
        return False
    if not results or not isinstance(results, list):
        return False

    tracks_with_uri = []
    tracks_to_search = []

    for row in results:
        uri = row.get("spotify_track_uri") or row.get("uri")
        artist = row.get("artist_name") or row.get("artist") or ""
        title = row.get("song_title") or row.get("title") or row.get("track_name") or ""

        if uri and uri.startswith("spotify:track:"):
            tracks_with_uri.append(uri)
        elif artist and title:
            tracks_to_search.append((artist, title))

    if not tracks_with_uri and not tracks_to_search:
        return False

    try:
        from spotify_utils import get_access_token, search_track_by_name, play_uris
    except ImportError:
        print("\u26a0\ufe0f spotify_utils.py not found — cannot push to Spotify.")
        return False

    try:
        token = get_access_token()
    except Exception as e:
        print(f"\u26a0\ufe0f Spotify auth failed: {e}")
        return False

    for artist, title in tracks_to_search:
        uri = search_track_by_name(token, artist, title)
        if uri:
            tracks_with_uri.append(uri)

    if not tracks_with_uri:
        print("\u26a0\ufe0f Could not find any of the tracks on Spotify.")
        return False

    seen = set()
    unique = []
    for u in tracks_with_uri:
        if u not in seen:
            seen.add(u)
            unique.append(u)

    success = play_uris(token, unique)
    if success:
        print(f"\n\U0001f3b6 Pushed {len(unique)} tracks to Spotify.")
    return success

# Database schema reference (injected into LLM prompt)
DB_SCHEMA = """
RULES FOR SQL GENERATION:
- SQLite dialect only. Do NOT use MONTH(), YEAR(), DATEPART(), or DATEDIFF(). Use strftime('%Y', parsed_date), strftime('%m', parsed_date), or string slicing (substr) on ISO 8601 date strings (YYYY-MM-DD).
- NULL handling: When using ORDER BY ... ASC on any metric, you MUST include WHERE column IS NOT NULL to prevent NULLs from appearing as lowest values.
- Cartesian prevention: NEVER join two unaggregated domain tables directly on a date string. Always pre-aggregate in a CTE with GROUP BY before joining on parsed_date.
- Only query tables and columns listed below. Do not invent foreign keys or assume columns exist in tables where they are not listed.

Table: films
Columns: id, tmdb_id, title, year, genres, directors, cast_top5, runtime, original_language, is_bw, streaming_providers_us

Table: interactions
Columns: id, film_id, interaction_type (watched, rated, diary, watchlisted), interaction_date, watched_date, rating_value, rewatch_flag, review_text
Notes: Use interaction_type = 'diary' to calculate watch/rewatch counts. Join film_id to films.id.

View: v_master_movies
Columns: film_id, tmdb_id, title, year, directors, cast_top5, genres, runtime, is_bw, original_language, streaming_providers_us, letterboxd_rating, is_watchlisted, letterboxd_diary_logs, owned_on_amazon, amazon_purchase_date, streamed_on_prime, total_prime_seconds_viewed, last_streamed_on_prime
Notes: 'streaming_providers_us' shows where the movie is currently available on subscription (e.g. 'Max', 'Hulu', 'Amazon Prime Video', 'Criterion Channel').

View: v_master_music_distinct (USE THIS for music queries — deduplicated, one row per unique track)
Columns: last_played_timestamp, last_played_date, song_title, spotify_track_uri, artist_name, artist_genres, album_name, album_release_year, danceability, energy, valence, tempo, lifetime_song_plays, lifetime_artist_plays
Notes: lifetime_song_plays = total non-skipped play events. Use this view for top songs, artist stats, play counts. WARNING: artist_genres is currently unpopulated (NULL for all rows) — do NOT write queries that filter by genre from this view. The old v_master_music view has duplicate rows per play event — avoid it.

Table: mb_artist_tags (MusicBrainz genre/tag data for artists — USE THIS for genre queries)
Columns: artist_id (FK to music_artists.id), tag_name, vote_count, is_genre (BOOLEAN — 1 = curated genre, 0 = freeform tag)
Notes: Join to music_artists on artist_id. For genre analysis, filter WHERE is_genre = 1. vote_count indicates community confidence. ~529 tags across 51 artists.

Table: mb_song_tags (MusicBrainz genre/tag data for songs)
Columns: song_id (FK to music_songs.id), tag_name, vote_count, is_genre (BOOLEAN)
Notes: Join to music_songs on song_id. ~3,588 tags across 471 songs.

Table: music_song_reviews (PopMegaphone's explicit song ratings)
Columns: id, song_id (FK to music_songs.id), rating (REAL 1.0-5.0), review_text (optional), review_date, source, created_at
Notes: Latest review per song is canonical. Use MAX(id) GROUP BY song_id for latest.

Table: music_artists
Columns: id, name, spotify_artist_id, mb_artist_id, mb_genres, mb_tags, artist_country, artist_type, begin_year, artist_mb_rating, artist_mb_rating_count
Notes: For genre/tag queries, prefer joining mb_artist_tags for granular data, or use the mb_genres column for a quick comma-separated list.

Table: music_songs
Columns: id, artist_id (FK to music_artists.id), title, album_id, spotify_track_uri, isrc, youtube_id, popularity, mb_recording_id, mb_rating, mb_rating_count, first_release_date

View: v_master_gaming_library
Columns: game_title, platform, total_hours_played_lifetime, current_status, personal_rating
Notes: personal_rating is NULL for all unrated games (uses NULLIF to avoid misleading 0.0 values). For avg/sort queries, filter WHERE personal_rating IS NOT NULL.

View: v_master_gaming_sessions (INNER JOIN on gaming_library where is_game=1 — only verified games, no apps/services)
Columns: session_date, game_title, publisher, platform, current_status

View: v_master_food (excludes supplements via is_supplement=0 filter — supplement data is intentionally hidden from this view)
Columns: parsed_date, datetime_logged, restaurant_name, restaurant_category, location, price_tier, meal_total_cost, meal_notes, dish_name, course_type, ingredients_raw, dish_price, dish_rating, dish_notes, ingredient_tags

Table: streaming_history
Columns: id, service, title, media_type, start_date, parsed_date, seconds_viewed, device_model, tmdb_id
Foreign Keys: To get movie metadata (genres, directors, cast), join streaming_history.tmdb_id to films.tmdb_id.
Notes: parsed_date is YYYY-MM-DD. Each row is one daily viewing session (title + date). seconds_viewed is the total for that session. Data range: 2015-09-26 to 2026-03-06.

Table: amazon_retail
Columns: product_name, asin, parsed_date, amount_paid, quantity
Notes: 2,392 orders (2007-2026). amount_paid is the total per line (includes tax/shipping). Rows with amount_paid=0 or quantity=0 are returns/refunds/cancellations. For spend analysis, filter WHERE amount_paid > 0.

Table: amazon_digital
Columns: title, media_type, source_type, purchase_date, parsed_date, offer_type, tmdb_id, amount_paid
Foreign Keys: To link digital purchases to film metadata, join amazon_digital.tmdb_id to films.tmdb_id.
Notes: Digital library (movies/TV/books owned or rented). amount_paid is populated for ~550 of 1149 rows ($2,837.66 total). Some rows have NULL amount_paid (free Prime content or unmatchable imports).

Table: youtube_history
Columns: video_title, channel_name, parsed_date, video_url, video_id, isrc, spotify_uri
Notes: Google Takeout import. Rows with video_url LIKE '%music.youtube%' are YouTube Music plays. No skip/duration data — binary play signal only.

View: vw_unified_play_counts
Columns: song_id, title, artist_name, spotify_plays, spotify_committed, spotify_skips, avg_ms_played, yt_music_plays, yt_first_play, yt_last_play, weighted_plays, cross_platform
Notes: Combines Spotify + YouTube Music plays. weighted_plays = spotify_committed + (yt_music_plays * 0.5). cross_platform=1 means played on both platforms.

Table: people
Columns: person_id, display_name, relationship_type

Table: life_events
Columns: id, event_date, category, description

Table: event_people
Columns: id, event_type, domain_id, event_date, person_id, context_note

Table: spotify_history
Columns: ts (ISO 8601 timestamp, e.g. '2023-06-15T14:30:00Z'), ms_played, track_name, artist_name, album_name, spotify_track_uri, platform, conn_country, ip_addr, reason_start, reason_end, shuffle, skipped, offline, isrc
Notes: Use substr(ts, 1, 10) for date comparisons. Data has a 5.5-year gap (Apr 2015 → Sep 2020) — this is expected, not data loss. The column is 'ts', NOT 'played_at'. For play counts and deduped track queries, prefer v_master_music_distinct instead of this raw table. For SKIP-related queries (most skipped, skip rate), use this table with: skipped = 1 for skips, ms_played < 30000 also indicates likely skips. Example: SELECT track_name, artist_name, COUNT(*) as skips FROM spotify_history WHERE skipped = 1 GROUP BY track_name, artist_name ORDER BY skips DESC.

Table: derived_signals
Columns: id, signal_type (safe_fit/stretch_fit/likely_miss/mood_fit), subject_type (tag/film/mood), subject_value, score, confidence, evidence_json, generated_at, notes

View: vw_unwatched_owned
Columns: amazon_id, amazon_title, tmdb_id, purchase_date, offer_type, amount_paid, film_id, db_title, year, directors, genres, runtime, overview, cast_top5, original_language, streaming_providers_us
Notes: Films PopMegaphone owns digitally but has NOT watched (via tmdb_id join).

View: vw_unwatched_streaming
Columns: film_id, title, year, directors, genres, runtime, overview, cast_top5, original_language, streaming_providers_us
Notes: Films available on PopMegaphone's active streaming subscriptions (Max, Hulu, Criterion, Prime) that he has NOT watched.

View: master_timeline
Columns: parsed_date, category, event_name, amount
Notes: Unified chronological view. Amazon rows pre-filtered to exclude returns/refunds (amount_paid > 0).
CRITICAL — 'amount' units differ by category (do NOT sum across categories):
  'Amazon Retail': dollars spent (float)
  'Amazon Digital': dollars spent (float)
  'Prime Video': seconds viewed (integer)
  'Spotify': ms_played (integer)
  'Food': meal cost in dollars (float)
  'Gaming', 'YouTube', 'Life Event': 0 (ignore amount for these)
"""


def get_api_key():
    """Get LiteLLM API key from environment."""
    key = os.environ.get("LITELLM_API_KEY", "")
    if not key:
        print("Error: LITELLM_API_KEY not set")
        sys.exit(1)
    return key


def llm_call(messages, model=None, temperature=0.2, api_key=None, response_format=None):
    """Make a stateless LLM call. Returns response text."""
    payload = {
        "model": model or MODEL,
        "messages": messages,
        "temperature": temperature,
    }
    if response_format:
        payload["response_format"] = response_format
        
    req = urllib.request.Request(
        LLM_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as res:
            result = json.loads(res.read().decode("utf-8"))
            return result["choices"][0]["message"]["content"].strip()
    except Exception as e:
        print(f"LLM Error: {e}")
        sys.exit(1)


def run_sql(query):
    """Run a strictly read-only SQL query. Returns list of dicts, or error string.

    Uses SQLite URI mode=ro to enforce read-only at the C-extension level,
    making it physically impossible for hallucinated INSERT/UPDATE/DROP to execute.
    """
    # Reject obviously mutative SQL before touching the DB
    first_token = query.strip().split()[0].upper() if query.strip() else ""
    if first_token not in ("SELECT", "WITH", "EXPLAIN"):
        return f"Security Violation: Only SELECT/WITH queries are permitted (got {first_token})."

    try:
        db_uri = f"file:{DB_PATH}?mode=ro"
        conn = sqlite3.connect(db_uri, uri=True, timeout=DB_TIMEOUT)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute(query)
        rows = [dict(r) for r in cursor.fetchall()]
        conn.close()
        return rows
    except Exception as e:
        return f"SQL Error: {e}"


def strip_sql_fences(text):
    """Remove markdown code fences from LLM SQL output."""
    text = text.strip()
    if text.startswith("```sql"):
        text = text[6:]
    elif text.startswith("```"):
        text = text[3:]
    if text.endswith("```"):
        text = text[:-3]
    return text.strip()


def classify_intent(query, api_key):
    """Use Flash Lite to classify as DATABASE, VIBE, or JUDGE."""
    prompt = f'''Classify this user request into one of THREE categories:

- DATABASE: Asking for specific facts, counts, lists, dates, money spent, or playing music. (e.g. "What are my top movies?", "When did I go to X?").
- VIBE: Asking a conversational question about their personality, general tastes, aesthetic, what their vibe is, OR asking for open-ended recommendations without naming a specific item. (e.g. "What kind of person am I?", "Recommend me something dark", "What should I listen to when I'm sad?", "What's good for working out?").
- JUDGE: Asking for a specific recommendation judgment on a NAMED item (a specific movie, song, artist, game, restaurant). The query must mention a specific title or name. (e.g. "Would I like the new Dune movie?", "Will I like Nosferatu?", "Should I play Elden Ring?").

Request: "{query}"

Reply with ONLY: DATABASE, VIBE, or JUDGE'''

    result = llm_call(
        [{"role": "user", "content": prompt}],
        model=ROUTER_MODEL,
        temperature=0.0,
        api_key=api_key,
    )
    if "JUDGE" in result: return "JUDGE"
    if "VIBE" in result: return "VIBE"
    return "DATABASE"


def answer_from_vibe_profile(query, api_key):
    """Answer conversational questions using the semantic taste profile.

    When recommending specific songs/tracks, the model also outputs a
    structured JSON block that Layer 3 can use for Spotify push.
    """
    print("🧠 Routing to Semantic Vibe Profile (No DB query required)...\n")

    try:
        with open(PROFILE_PATH, "r") as f:
            profile = f.read()
    except Exception:
        profile = "Profile not generated yet."

    # Detect if this is a music recommendation request
    is_music = bool(re.search(
        r'\b(song|songs|music|track|tracks|listen|album|artist|band|play|playlist)\b',
        query, re.IGNORECASE,
    ))

    track_instruction = ""
    if is_music:
        track_instruction = """\n\nIMPORTANT: If you recommend specific songs, you MUST also output a JSON block at the very end of your response, after all prose, in this exact format:
```tracks
[{"artist": "Artist Name", "title": "Song Title"}, ...]
```
Include ONLY your top picks (up to 12). This block will be parsed by a machine — do not omit it when recommending specific songs."""

    prompt = f"""You are Sabby, PopMegaphone's highly analytical personal Taste Engine. 
The user is asking a conversational question about their tastes, personality, or looking for a holistic recommendation.

Here is PopMegaphone's extracted Semantic Vibe Profile:
{profile}

Question: "{query}"

Answer the question directly, thoughtfully, and conversationally based ON THIS PROFILE. Do not mention that you are reading from a markdown file. Speak directly to PopMegaphone.{track_instruction}"""

    result = llm_call(
        [{"role": "system", "content": prompt}],
        temperature=0.6,
        api_key=api_key,
    )
    print(result)

    # Layer 3: Extract structured tracks and push to Spotify if playback requested
    if is_music and detect_playback_intent(query):
        tracks = _extract_tracks_from_vibe(result)
        if tracks:
            try_spotify_push(tracks, query)


def _extract_tracks_from_vibe(text):
    """Parse the ```tracks JSON block from VIBE output. Returns list of dicts."""
    match = re.search(r'```tracks\s*\n(\[.*?\])\s*```', text, re.DOTALL)
    if not match:
        return []
    try:
        items = json.loads(match.group(1))
        # Normalize to the format try_spotify_push expects
        return [{"artist_name": t.get("artist", ""), "song_title": t.get("title", "")} for t in items if t.get("artist") and t.get("title")]
    except (json.JSONDecodeError, TypeError):
        return []



def log_judgment(domain, title, year, film_id, model, facts, judgment_json, context):
    try:
        conn = sqlite3.connect(DB_PATH, timeout=DB_TIMEOUT)
        conn.execute(
            "INSERT INTO log_judgments (domain, candidate_title, candidate_year, candidate_id, model_used, facts_json, judgment_json, context_snapshot) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (domain, title, year, film_id, model, facts, judgment_json, context)
        )
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"Failed to log judgment: {e}")

def fetch_tmdb_movie(title):
    key = os.environ.get("TMDB_API_KEY")
    if not key: return None
    import urllib.parse
    url = f"https://api.themoviedb.org/3/search/movie?query={urllib.parse.quote(title)}"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {key}", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as res:
            data = json.loads(res.read())
            if not data.get("results"): return None
            return data["results"][0]
    except Exception:
        return None

def classify_judge_domain(query, api_key):
    """Classify which domain a JUDGE query targets, distinguishing song vs artist for music."""
    prompt = f"""Classify which taste domain this recommendation question is about.

- FILM: movies, TV shows, directors, actors (e.g. "Would I like Dune?", "Should I watch The Bear?")
- MUSIC_SONG: a specific song (e.g. "Would I like Loud Places by Jamie xx?", "Is Elephant by Tame Impala a fit?")
- MUSIC_ARTIST: an artist, band, or album broadly (e.g. "Would I like Radiohead?", "Should I listen to Bjork?")
- FOOD: restaurants, cuisines, dishes (e.g. "Would I like sushi?", "Should I try Girl & The Goat?")
- GAMING: video games (e.g. "Would I like Elden Ring?", "Should I play Hades?")

If the query mentions a specific song title + artist, choose MUSIC_SONG.
If it mentions only an artist/band name, choose MUSIC_ARTIST.

Request: "{query}"

Reply with ONLY: FILM, MUSIC_SONG, MUSIC_ARTIST, FOOD, or GAMING"""
    result = llm_call([{"role": "user", "content": prompt}], model=ROUTER_MODEL, temperature=0.0, api_key=api_key)
    for d in ["MUSIC_SONG", "MUSIC_ARTIST", "FOOD", "GAMING"]:
        if d in result:
            return d
    if "MUSIC" in result:
        return "MUSIC_ARTIST"
    return "FILM"


def judge_music_candidate(query, api_key):
    """JUDGE engine for music: would PopMegaphone like this artist/album?"""
    print(f"\U0001f3b5 Routing to Music JUDGE Engine for query: '{query}'...\n")

    # 1. Extract artist/album name
    extract_prompt = f"Extract the artist or band name the user is asking about from this query. Return ONLY the artist/band name, nothing else. Query: '{query}'"
    artist_name = llm_call([{"role": "user", "content": extract_prompt}], model=ROUTER_MODEL, api_key=api_key)
    if not artist_name or artist_name.strip().lower() in ("none", "n/a", ""):
        print("  \u26a0\ufe0f Could not extract a specific artist from this query.")
        print("  This looks like a general recommendation \u2014 routing to Vibe Profile instead.\n")
        answer_from_vibe_profile(query, api_key)
        return
    print(f"  Target identified: {artist_name}")

    # 2. Look up in DB
    clean_name = artist_name.replace("'", "''")
    candidate_db = run_sql(f"SELECT * FROM vw_music_judgement_context WHERE artist_name = '{clean_name}' COLLATE NOCASE LIMIT 1")
    if not isinstance(candidate_db, list) or not candidate_db:
        candidate_db = run_sql(f"SELECT * FROM vw_music_judgement_context WHERE artist_name LIKE '%{clean_name}%' COLLATE NOCASE ORDER BY LENGTH(artist_name) ASC LIMIT 1")

    candidate = None
    if isinstance(candidate_db, list) and candidate_db:
        c = candidate_db[0]
        candidate = (f"Artist: {c['artist_name']}\n"
                     f"Total Plays: {c['total_plays']} ({c['committed_plays']} committed)\n"
                     f"Skip Rate: {c['skip_rate']}\n"
                     f"Unique Tracks: {c['unique_tracks']}\n"
                     f"Active Months: {c['active_months']}\n"
                     f"Engagement Tier: {c['engagement_tier']}\n"
                     f"Recency: {c['recency']}\n"
                     f"Top Tracks: {c['top_tracks_summary']}")
        # Append MusicBrainz metadata if available
        if c.get('mb_genres'):
            candidate += f"\nGenres: {c['mb_genres']}"
        if c.get('mb_tags'):
            candidate += f"\nTags: {c['mb_tags']}"
        if c.get('artist_country'):
            candidate += f"\nCountry: {c['artist_country']}"
        if c.get('artist_type'):
            candidate += f"\nType: {c['artist_type']}"
        if c.get('begin_year'):
            candidate += f"\nActive Since: {c['begin_year']}"
        if c.get('artist_mb_rating'):
            candidate += f"\nMB Community Rating: {c['artist_mb_rating']}/5 ({c['artist_mb_rating_count']} votes)"
        # YouTube Music data (supplemental signal)
        if c.get('yt_music_plays') and int(c['yt_music_plays']) > 0:
            candidate += f"\nYouTube Music Plays: {c['yt_music_plays']} (separate platform, blunt signal — no skip/duration data)"
            if c.get('yt_music_last_play'):
                candidate += f" (last: {c['yt_music_last_play']})"
            if c.get('cross_platform_tracks') and int(c['cross_platform_tracks']) > 0:
                candidate += f"\nCross-Platform Tracks: {c['cross_platform_tracks']} tracks played on both Spotify and YouTube Music"
        artist_name = c['artist_name']
        print(f"  Found in local database (engagement: {c['engagement_tier']}).")
    else:
        candidate = f"Artist: {artist_name}\n(Not in listening history \u2014 no prior data)"
        print("  Not found in listening history. Judging from profile only.")

    # 3. Get profile
    try:
        with open(PROFILE_PATH, "r") as f:
            profile = f.read()
    except Exception:
        profile = "Profile not generated yet."

    # 4. Get historical anchors - core artists
    anchors = run_sql("SELECT artist_name, committed_plays, skip_rate, unique_tracks, active_months, top_tracks_summary FROM vw_music_judgement_context WHERE engagement_tier = 'core' ORDER BY committed_plays DESC LIMIT 8")
    if isinstance(anchors, list):
        anchors_text = "\n".join([f"Core artist: {r['artist_name']} ({r['committed_plays']} plays, {r['skip_rate']} skip rate, {r['active_months']} months) \u2014 Top: {(r['top_tracks_summary'] or '')[:100]}" for r in anchors])
    else:
        anchors_text = ""

    # Low-engagement artists as aversion signals
    triggers = run_sql("SELECT artist_name, total_plays, skip_rate, committed_plays FROM vw_music_judgement_context WHERE engagement_tier IN ('sampled', 'passing') AND skip_rate > 0.5 AND total_plays >= 5 ORDER BY skip_rate DESC LIMIT 5")
    if isinstance(triggers, list):
        triggers_text = "\n".join([f"Rejected: {r['artist_name']} ({r['total_plays']} plays, {r['skip_rate']} skip rate, only {r['committed_plays']} committed)" for r in triggers])
    else:
        triggers_text = ""

    # Explicit song reviews for reference
    artist_reviews = run_sql(f"SELECT s.title, r.rating, r.review_text FROM music_song_reviews r JOIN music_songs s ON s.id=r.song_id LEFT JOIN music_artists a ON a.id=s.artist_id JOIN (SELECT song_id, MAX(id) AS max_id FROM music_song_reviews GROUP BY song_id) latest ON latest.song_id=r.song_id AND latest.max_id=r.id WHERE a.name LIKE '%{clean_name}%' COLLATE NOCASE")
    artist_reviews_text = ""
    if isinstance(artist_reviews, list) and artist_reviews:
        artist_reviews_text = "\n".join([f'{r["title"]}: {r["rating"]}/5' + (f' — {r["review_text"]}' if r.get("review_text") else '') for r in artist_reviews])

    all_reviews = run_sql("SELECT s.title, a.name, r.rating, r.review_text FROM music_song_reviews r JOIN music_songs s ON s.id=r.song_id LEFT JOIN music_artists a ON a.id=s.artist_id JOIN (SELECT song_id, MAX(id) AS max_id FROM music_song_reviews GROUP BY song_id) latest ON latest.song_id=r.song_id AND latest.max_id=r.id ORDER BY r.rating DESC LIMIT 30")
    all_reviews_text = ""
    if isinstance(all_reviews, list) and all_reviews:
        all_reviews_text = "\n".join([f'{r["title"]} by {r["name"]}: {r["rating"]}/5' + (f' — {r["review_text"]}' if r.get("review_text") else '') for r in all_reviews])

    context_snapshot = f"Candidate:\n{candidate}\n\nAnchors:\n{anchors_text}\n\nTriggers:\n{triggers_text}"

    # 5. FaR Prompting
    judge_prompt = f"""You are an advanced Music Taste Judgment Oracle for a single user (PopMegaphone).
You use the Fact-and-Reflection (FaR) reasoning architecture.

PopMegaphone's listening behavior is the ground truth. Pay attention to:
- Committed plays (listened >30s) vs skips \u2014 this reveals real preference, not just algorithmic exposure
- Active months \u2014 long-term loyalty vs brief curiosity
- Skip rate \u2014 high skip rate does NOT always mean dislike. Some liked tracks get skipped due to mood, intro length, or context. Look at committed play COUNT alongside skip rate.
- His core artists define his actual taste center; everything is relative to them

CRITICAL CALIBRATION RULES (from verified testing):
- "Twee" is a strong aversion: breezy, wholesome, or precious indie-pop registers as empty/bland, even if well-crafted (e.g. Vampire Weekend reads as "14-year-old's first hipster band")
- "Slick production" can be negative: over-polished pop sheen without hooks or edge reads as bland, not professional
- Do NOT over-index on "atmospheric/dreamy" as a positive signal \u2014 PopMegaphone needs music to GO SOMEWHERE (hooks, builds, payoff). Atmospheric stasis is NOT a fit.
- Be conservative with "Likely Fit" \u2014 only use when strong positive signals exist, not just absence of negatives. For unknown artists, prefer "Stretch" unless evidence is compelling.
- PopMegaphone's fun mode is EARNEST SPECTACLE (Chappell Roan, Girl Talk, Charli xcx) \u2014 not gentle, breezy, or chill.

--- SEMANTIC TASTE PROFILE ---
{profile}

--- TARGET CANDIDATE ---
{candidate}

--- HISTORICAL ANCHORS (Core Artists \u2014 Highest Engagement) ---
{anchors_text}

--- AVERSION SIGNALS (High Skip Rate / Low Commitment) ---
{triggers_text}

--- POPMEGAPHONE'S EXPLICIT SONG RATINGS FOR THIS ARTIST ---
{artist_reviews_text if artist_reviews_text else '(None yet)'}

--- POPMEGAPHONE'S EXPLICIT SONG RATINGS (ALL ARTISTS) ---
{all_reviews_text if all_reviews_text else '(No explicit song ratings yet)'}

You must respond with EXACTLY this JSON structure, and nothing else. Do not wrap in markdown tags:
{{
  "facts": ["fact 1 about candidate", "fact 2 about candidate"],
  "judgment": {{
    "Fit": "Safe Fit | Likely Fit | Stretch | Likely Miss",
    "Angle": "Specific narrative linking this artist's sound/style to patterns in PopMegaphone's listening behavior and taste profile.",
    "Risk": "The single most probable reason PopMegaphone might skip or abandon this artist.",
    "Confidence": "High | Medium | Low",
    "Unknowns": "What missing metadata would make this judgment more certain"
  }}
}}"""

    print("  Synthesizing FaR Judgment via Sonnet...\n")

    response = llm_call(
        [{"role": "user", "content": judge_prompt}],
        model=JUDGE_MODEL,
        api_key=api_key
    )

    try:
        clean_resp = response.strip()
        if clean_resp.startswith("```json"): clean_resp = clean_resp[7:]
        if clean_resp.startswith("```"): clean_resp = clean_resp[3:]
        if clean_resp.endswith("```"): clean_resp = clean_resp[:-3]

        data = json.loads(clean_resp.strip())

        j = data.get("judgment", {})
        print(f"\U0001f3af JUDGMENT: {artist_name}")
        print(f"Fit:        {j.get('Fit')}")
        print(f"Confidence: {j.get('Confidence')}")
        print(f"Angle:      {j.get('Angle')}")
        print(f"Risk:       {j.get('Risk')}")
        print(f"Unknowns:   {j.get('Unknowns')}")

        log_judgment("music", artist_name, None, None, JUDGE_MODEL, json.dumps(data.get("facts", [])), json.dumps(j), context_snapshot)

    except Exception as e:
        print(f"Failed to parse JSON judgment: {e}\nRaw response:\n{response}")


def judge_music_song_candidate(query, api_key):
    """JUDGE engine for music at the SONG level: would PopMegaphone like this specific song?"""
    print(f"\U0001f3b5 Routing to Song-Level Music JUDGE for: '{query}'...\n")

    # 1. Extract artist + song
    extract_prompt = f'Extract the artist name AND song title from this query. Return as JSON: {{"artist": "...", "song": "..."}}. Query: \'{query}\''
    raw = llm_call([{"role": "user", "content": extract_prompt}], model=ROUTER_MODEL, api_key=api_key)
    clean = raw.strip()
    if clean.startswith("```json"): clean = clean[7:]
    if clean.startswith("```"): clean = clean[3:]
    if clean.endswith("```"): clean = clean[:-3]
    parsed = json.loads(clean.strip())
    artist = parsed.get("artist")
    song = parsed.get("song")
    if not artist or not song or artist.lower() == "none" or song.lower() == "none":
        print("  ⚠️ Could not extract a specific song + artist from this query.")
        print("  This looks like a general recommendation — routing to Vibe Profile instead.\n")
        answer_from_vibe_profile(query, api_key)
        return
    print(f'  Target: "{song}" by {artist}')

    # 2. Track-specific context from spotify_history
    clean_song = song.replace("'", "''")
    clean_artist = artist.replace("'", "''")

    track_data = run_sql(f"""
        SELECT track_name, artist_name, album_name,
               COUNT(*) as plays,
               SUM(CASE WHEN ms_played>=30000 THEN 1 ELSE 0 END) as committed,
               ROUND(AVG(CASE WHEN skipped=1 THEN 1.0 ELSE 0.0 END),3) as skip_rate,
               ROUND(AVG(ms_played)/1000.0, 1) as avg_seconds,
               MIN(ts) as first_played, MAX(ts) as last_played
        FROM spotify_history
        WHERE track_name = '{clean_song}' COLLATE NOCASE
          AND artist_name LIKE '%{clean_artist}%' COLLATE NOCASE
        GROUP BY track_name, artist_name
    """)

    track_ctx = None
    if isinstance(track_data, list) and track_data:
        r = track_data[0]
        track_ctx = (f'Track: "{r["track_name"]}" by {r["artist_name"]}\n'
                     f'Album: {r.get("album_name","")}\n'
                     f'Total Plays: {r["plays"]} ({r["committed"]} committed)\n'
                     f'Skip Rate: {r["skip_rate"]}\n'
                     f'Avg Listen: {r["avg_seconds"]}s\n'
                     f'First: {r["first_played"]} | Last: {r["last_played"]}')
        print(f'  Found track data: {r["plays"]} plays, {r["committed"]} committed')
    else:
        print("  No listening data for this specific track.")

    # 2b. Song-level MB tags
    song_tags = run_sql(f"""
        SELECT GROUP_CONCAT(t.tag_name || '(' || t.vote_count || ')', ', ') as tags,
               s.mb_rating, s.mb_rating_count, s.first_release_date
        FROM music_songs s
        JOIN mb_song_tags t ON t.song_id = s.id
        JOIN music_artists a ON a.id = s.artist_id
        WHERE s.title LIKE '%{clean_song}%' COLLATE NOCASE
          AND a.name LIKE '%{clean_artist}%' COLLATE NOCASE
          AND t.vote_count >= 1
        GROUP BY s.id LIMIT 1
    """)
    if isinstance(song_tags, list) and song_tags:
        st = song_tags[0]
        if track_ctx and st.get('tags'):
            track_ctx += f"\nSong Tags: {st['tags']}"
            if st.get('mb_rating'):
                track_ctx += f"\nMB Rating: {st['mb_rating']}/5 ({st['mb_rating_count']} votes)"
            if st.get('first_release_date'):
                track_ctx += f"\nFirst Released: {st['first_release_date']}"

    # 3. Artist-level context (secondary)
    artist_data = run_sql(f"SELECT * FROM vw_music_judgement_context WHERE artist_name LIKE '%{clean_artist}%' COLLATE NOCASE ORDER BY LENGTH(artist_name) ASC LIMIT 1")
    artist_ctx = None
    if isinstance(artist_data, list) and artist_data:
        a = artist_data[0]
        artist_ctx = (f'Artist Overview: {a["artist_name"]}\n'
                      f'  Total Plays: {a["total_plays"]} ({a["committed_plays"]} committed)\n'
                      f'  Skip Rate: {a["skip_rate"]}\n'
                      f'  Engagement Tier: {a["engagement_tier"]}\n'
                      f'  Top Tracks: {a["top_tracks_summary"]}')
        if a.get('mb_genres'):
            artist_ctx += f'\n  Genres: {a["mb_genres"]}'
        if a.get('mb_tags'):
            artist_ctx += f'\n  Tags: {a["mb_tags"]}'
        if a.get('artist_country'):
            artist_ctx += f'\n  Country: {a["artist_country"]}'
        if a.get('begin_year'):
            artist_ctx += f'\n  Active Since: {a["begin_year"]}'
        if a.get('yt_music_plays') and int(a['yt_music_plays']) > 0:
            artist_ctx += f'\n  YouTube Music Plays: {a["yt_music_plays"]} (blunt signal, no skip/duration data)'
            if a.get('cross_platform_tracks') and int(a['cross_platform_tracks']) > 0:
                artist_ctx += f' | {a["cross_platform_tracks"]} cross-platform tracks'

    # Build candidate section
    if track_ctx:
        candidate_section = track_ctx
        if artist_ctx:
            candidate_section += f"\n\n{artist_ctx}"
    elif artist_ctx:
        candidate_section = f'Track: "{song}" by {artist}\n(No data for this specific track)\n\n{artist_ctx}'
    else:
        candidate_section = f'Track: "{song}" by {artist}\n(Not in listening history \u2014 no prior data)'

    # 4. Get anchors and triggers
    anchors = run_sql("SELECT artist_name, committed_plays, skip_rate, active_months, top_tracks_summary FROM vw_music_judgement_context WHERE engagement_tier = 'core' ORDER BY committed_plays DESC LIMIT 8")
    anchors_text = ""
    if isinstance(anchors, list):
        anchors_text = "\n".join([f'Core: {r["artist_name"]} ({r["committed_plays"]} committed, {r["skip_rate"]} skip, {r["active_months"]}mo)' for r in anchors])

    triggers = run_sql("SELECT artist_name, total_plays, skip_rate, committed_plays FROM vw_music_judgement_context WHERE engagement_tier IN ('sampled','passing') AND skip_rate > 0.5 AND total_plays >= 5 ORDER BY skip_rate DESC LIMIT 5")
    triggers_text = ""
    if isinstance(triggers, list):
        triggers_text = "\n".join([f'Rejected: {r["artist_name"]} ({r["total_plays"]} plays, {r["skip_rate"]} skip, {r["committed_plays"]} committed)' for r in triggers])

    # 5. Explicit song reviews (rated by PopMegaphone)
    reviews = run_sql("SELECT s.title, a.name, r.rating, r.review_text FROM music_song_reviews r JOIN music_songs s ON s.id=r.song_id LEFT JOIN music_artists a ON a.id=s.artist_id JOIN (SELECT song_id, MAX(id) AS max_id FROM music_song_reviews GROUP BY song_id) latest ON latest.song_id=r.song_id AND latest.max_id=r.id ORDER BY r.rating DESC LIMIT 30")
    reviews_text = ""
    if isinstance(reviews, list) and reviews:
        reviews_text = "\n".join([f'{r["title"]} by {r["name"]}: {r["rating"]}/5' + (f' — {r["review_text"]}' if r.get("review_text") else '') for r in reviews])

    # 6. Profile
    try:
        with open(PROFILE_PATH, "r") as f:
            profile = f.read()
    except Exception:
        profile = "Profile not generated yet."

    # 7. FaR Prompt (tuned from song-level calibration April 2026)
    judge_prompt = f"""You are a Song Taste Judgment Oracle for a single user (PopMegaphone).
You use the Fact-and-Reflection (FaR) reasoning architecture.

You are judging a SPECIFIC SONG, not the artist's entire catalog.
A song can be a fit even if the artist overall isn't, and vice versa.

Key signals:
- Committed plays (>30s) vs skips \u2014 reveals real preference
- Skip rate on THIS track specifically \u2014 more important than artist-level skip rate
- A high skip rate does NOT always mean dislike. Some liked tracks get skipped due to mood, intro length, or context. Look at committed play COUNT alongside skip rate.
- Core artists define his taste center; everything is relative

CRITICAL CALIBRATION RULES (verified via testing):
- "Twee" is a strong aversion: breezy, wholesome, or precious indie-pop reads as bland (e.g. Vampire Weekend = "14-year-old's first hipster band")
- "Slick production" can be negative: over-polished pop without hooks or edge = bland
- Do NOT over-index on "atmospheric/dreamy" as positive \u2014 PopMegaphone needs music to GO SOMEWHERE (hooks, builds, payoff). Atmospheric stasis is NOT a fit.
- Be conservative with "Likely Fit" \u2014 only when strong positive signals exist, not just absence of negatives. For unknown tracks, prefer "Stretch" unless evidence is compelling.
- PopMegaphone's fun mode is EARNEST SPECTACLE (Chappell Roan, Girl Talk, Charli xcx) \u2014 not gentle, breezy, or chill
- Songs must earn attention with hooks, builds, or emotional payoff. Repetition without progression = skip risk.

--- SEMANTIC TASTE PROFILE ---
{profile}

--- TARGET SONG ---
{candidate_section}

--- CORE ARTIST ANCHORS ---
{anchors_text}

--- AVERSION SIGNALS ---
{triggers_text}

--- POPMEGAPHONE'S EXPLICIT SONG RATINGS ---
{reviews_text if reviews_text else '(No explicit song ratings yet)'}

Respond with EXACTLY this JSON, no markdown wrapping:
{{
  "facts": ["fact 1", "fact 2", "fact 3", "fact 4", "fact 5"],
  "judgment": {{
    "Fit": "Safe Fit | Likely Fit | Stretch | Likely Miss",
    "Angle": "Why this specific song does or doesn't connect \u2014 reference the song's qualities, not just the artist.",
    "Risk": "The most likely reason PopMegaphone might skip this specific track.",
    "Confidence": "High | Medium | Low",
    "Unknowns": "What would sharpen this judgment"
  }}
}}"""

    print("  Synthesizing FaR Judgment via Sonnet...\n")
    response = llm_call([{"role": "user", "content": judge_prompt}], model=JUDGE_MODEL, api_key=api_key)

    try:
        clean_resp = response.strip()
        if clean_resp.startswith("```json"): clean_resp = clean_resp[7:]
        if clean_resp.startswith("```"): clean_resp = clean_resp[3:]
        if clean_resp.endswith("```"): clean_resp = clean_resp[:-3]

        data = json.loads(clean_resp.strip())
        j = data.get("judgment", {})
        print(f'\U0001f3af JUDGMENT: "{song}" by {artist}')
        print(f'Fit:        {j.get("Fit")}')
        print(f'Confidence: {j.get("Confidence")}')
        print(f'Angle:      {j.get("Angle")}')
        print(f'Risk:       {j.get("Risk")}')
        print(f'Unknowns:   {j.get("Unknowns")}')

        log_judgment("music_song", f"{artist} - {song}", None, None, JUDGE_MODEL,
                     json.dumps(data.get("facts", [])), json.dumps(j), candidate_section)

    except Exception as e:
        print(f"Failed to parse JSON judgment: {e}\nRaw response:\n{response}")


def judge_candidate(query, api_key):
    print(f"⚖️ Routing to JUDGE Engine for query: '{query}'...\n")
    
    # 1. Extract item name
    extract_prompt = f"Extract the title of the media/item the user is asking about from this query. Return ONLY the title string, nothing else. Query: '{query}'"
    title = llm_call([{"role": "user", "content": extract_prompt}], model=ROUTER_MODEL, api_key=api_key)
    if not title or title.strip().lower() in ("none", "n/a", ""):
        print("  \u26a0\ufe0f Could not extract a specific title from this query.")
        print("  This looks like a general recommendation \u2014 routing to Vibe Profile instead.\n")
        answer_from_vibe_profile(query, api_key)
        return
    print(f"  Target identified: {title}")
    
    # 2. Look up in DB
    clean_title = title.replace("'", "''")
    # Prefer exact match, then shortest LIKE match (avoids 'Maniac' hitting 'Nymphomaniac')
    candidate_db = run_sql(f"SELECT * FROM vw_taste_judgement_context WHERE title = '{clean_title}' COLLATE NOCASE LIMIT 1")
    if not isinstance(candidate_db, list) or not candidate_db:
        candidate_db = run_sql(f"SELECT * FROM vw_taste_judgement_context WHERE title LIKE '%{clean_title}%' COLLATE NOCASE ORDER BY LENGTH(title) ASC LIMIT 1")
    candidate = None
    film_id = None
    year = None
    
    if isinstance(candidate_db, list) and candidate_db:
        c = candidate_db[0]
        # Redact genre per architecture constraint
        kw = c.get('tmdb_keywords', '')
        countries = c.get('production_countries', '')
        companies = c.get('production_companies', '')
        langs = c.get('spoken_languages', '')
        budget_val = c.get('budget')
        candidate = f"Title: {c['title']}\nYear: {c['year']}\nDirectors: {c['directors']}\nCast: {c['cast_top5']}\nRuntime: {c['runtime']}m\nOverview: {c['overview']}"
        if kw:
            candidate += f"\nKeywords: {kw}"
        if countries:
            candidate += f"\nCountries: {countries}"
        if companies:
            candidate += f"\nProduction Companies: {companies}"
        if langs:
            candidate += f"\nLanguages: {langs}"
        if budget_val and budget_val > 0:
            candidate += f"\nBudget: ${budget_val:,}"
        film_id = c['film_id']
        year = c['year']
        title = c['title']
        print("  Found in local database.")
    else:
        print("  Not found in local DB. Searching TMDB...")
        tmdb = fetch_tmdb_movie(title)
        if tmdb:
            title = tmdb['title']
            year = tmdb.get('release_date', '')[:4] if tmdb.get('release_date') else 'Unknown'
            candidate = f"Title: {tmdb['title']}\nYear: {year}\nOverview: {tmdb['overview']}"
            print("  Found via TMDB API.")
        else:
            print("  Could not locate metadata. Judgment aborted.")
            return

    # 3. Get profile
    try:
        with open(PROFILE_PATH, "r") as f:
            profile = f.read()
    except Exception:
        profile = "Profile not generated yet."
        
    # 4. Get historical anchors
    anchors = run_sql("SELECT f.title, f.year, f.overview, fps.avg_rating FROM v_film_preference_summary fps JOIN films f ON f.id=fps.film_id WHERE fps.avg_rating >= 4.5 ORDER BY fps.avg_rating DESC LIMIT 5")
    anchors_text = "\\n\\n".join([f"Like: {r['title']} ({r['year']}) - {r['overview']}" for r in anchors]) if isinstance(anchors, list) else ""
    
    triggers = run_sql("SELECT f.title, f.year, f.overview, fps.avg_rating FROM v_film_preference_summary fps JOIN films f ON f.id=fps.film_id WHERE fps.avg_rating <= 2.0 AND fps.avg_rating IS NOT NULL ORDER BY fps.avg_rating ASC LIMIT 5")
    triggers_text = "\\n\\n".join([f"Dislike: {r['title']} ({r['year']}) - {r['overview']}" for r in triggers]) if isinstance(triggers, list) else ""

    context_snapshot = f"Candidate:\n{candidate}\n\nAnchors:\n{anchors_text}\n\nTriggers:\n{triggers_text}"

    # 5. FaR Prompting
    judge_prompt = f"""You are an advanced Taste Judgment Oracle for a single user (PopMegaphone).
You use the Fact-and-Reflection (FaR) reasoning architecture.

--- SEMANTIC TASTE PROFILE ---
{profile}

--- TARGET CANDIDATE ---
{candidate}

--- HISTORICAL ANCHORS (High Confidence Likes) ---
{anchors_text}

--- AVERSION TRIGGERS (Low Rated) ---
{triggers_text}

You must respond with EXACTLY this JSON structure, and nothing else. Do not wrap in markdown tags:
{{
  "facts": ["fact 1 about candidate", "fact 2 about candidate"],
  "judgment": {{
    "Fit": "Safe Fit | Likely Fit | Stretch | Likely Miss",
    "Angle": "Specific narrative linking a detail of the item to a psychological trait in the profile.",
    "Risk": "The single most probable reason PopMegaphone might abandon or dislike the experience.",
    "Confidence": "High | Medium | Low",
    "Unknowns": "What missing metadata would make this judgment more certain"
  }}
}}"""

    print("  Synthesizing FaR Judgment via Sonnet...\n")
    
    response = llm_call(
        [{"role": "user", "content": judge_prompt}],
        model=JUDGE_MODEL,
        api_key=api_key
    )
    
    try:
        # Sometimes models wrap in markdown despite instructions
        clean_resp = response.strip()
        if clean_resp.startswith("```json"): clean_resp = clean_resp[7:]
        if clean_resp.startswith("```"): clean_resp = clean_resp[3:]
        if clean_resp.endswith("```"): clean_resp = clean_resp[:-3]
        
        data = json.loads(clean_resp.strip())
        
        j = data.get("judgment", {})
        print(f"🎯 JUDGMENT: {title} ({year})")
        print(f"Fit:        {j.get('Fit')}")
        print(f"Confidence: {j.get('Confidence')}")
        print(f"Angle:      {j.get('Angle')}")
        print(f"Risk:       {j.get('Risk')}")
        print(f"Unknowns:   {j.get('Unknowns')}")
        
        # Log it
        log_judgment("movie", title, year, film_id, JUDGE_MODEL, json.dumps(data.get("facts", [])), json.dumps(j), context_snapshot)
        
    except Exception as e:
        print(f"Failed to parse JSON judgment: {e}\nRaw response:\n{response}")


def query_database(query, api_key):
    """Generate SQL from natural language, execute with retry, optionally trigger playback."""
    print(f"Analyzing query: '{query}'...\n")

    system_prompt = f"""You are an expert SQLite Data Architect powering a highly private, personalized 'Taste Engine'. Your core directive is to translate natural language into robust, highly accurate SQLite SELECT statements based on the user's life-logging database.

DATABASE SCHEMA
{DB_SCHEMA}

CRITICAL EXECUTION RULES
1. Response Format: Return ONLY valid, executable SQLite code. Do not use markdown blocks (nosql). Do not explain your reasoning. Keep the query robust.
2. Text Matching: Always use LIKE with wildcards (e.g., '%keyword%') for text comparisons to account for capitalization and partial matches in natural language.
3. Result Limits: Unless a specific count is requested by the user, append LIMIT 20 to all queries to prevent excessive data retrieval.

DOMAIN ROUTING AND SCHEMA LINKING
- Music Queries: Always use v_master_music_distinct (NOT v_master_music). Do not attempt to aggregate play counts manually; rely on lifetime_song_plays or lifetime_artist_plays where applicable. When returning song results, ALWAYS include spotify_track_uri in the SELECT so tracks can be played.
- Gaming Queries: To check IF a game was played on a specific date or session length, query v_master_gaming_sessions. To check LIFETIME stats, total hours, ratings, or ownership, query v_master_gaming_library. NEVER sum lifetime hours across the session data.
- Timeline Queries: Use master_timeline strictly for general chronological questions across multiple categories (e.g., 'What did I do yesterday?').
- Cross-Domain Analysis: If the user attempts to analyze or compare two distinct domains simultaneously (e.g., Food costs vs. Amazon Digital costs, or Gaming time vs. Music time), do not use master_timeline. Instead, write Common Table Expressions (CTEs) to aggregate each domain separately, then combine them using UNION ALL or JOIN on formatted date strings (e.g., STRFTIME('%Y-%m', date_column)).
- Impossible Queries: Some cross-domain questions sound reasonable but CANNOT be answered accurately. Example: 'What music do I listen to while gaming?' — there is no sub-day timestamp correlation between Spotify and gaming sessions. If the best you can do is a daily co-occurrence join, explicitly state that limitation in a SQL comment (e.g., '-- NOTE: daily co-occurrence only, not simultaneous activity') so the user understands the approximation.

FEW-SHOT DEMONSTRATIONS

User Request: 'Play my top 5 indie songs.'
Valid Query: SELECT m.song_title, m.artist_name, m.spotify_track_uri FROM v_master_music_distinct m JOIN music_artists a ON a.name = m.artist_name JOIN mb_artist_tags t ON t.artist_id = a.id WHERE t.tag_name LIKE '%indie%' AND t.is_genre = 1 ORDER BY m.lifetime_song_plays DESC LIMIT 5;

User Request: 'How many hours of Elden Ring have I played?'
Valid Query: SELECT total_hours_played_lifetime FROM v_master_gaming_library WHERE game_title LIKE '%Elden Ring%';

User Request: 'Did I spend more money on restaurants or amazon digital last month?'
Valid Query: WITH FoodCosts AS ( SELECT 'Food' AS category, SUM(meal_total_cost) AS total_spent FROM v_master_food WHERE STRFTIME('%Y-%m', parsed_date) = STRFTIME('%Y-%m', 'now', '-1 month') ), AmazonCosts AS ( SELECT 'Digital' AS category, SUM(amount_paid) AS total_spent FROM amazon_digital WHERE STRFTIME('%Y-%m', parsed_date) = STRFTIME('%Y-%m', 'now', '-1 month') ) SELECT * FROM FoodCosts UNION ALL SELECT * FROM AmazonCosts;"""

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": query},
    ]

    results = None
    for attempt in range(MAX_SQL_RETRIES):
        sql = strip_sql_fences(llm_call(messages, api_key=api_key))
        print(f"Generated SQL (Attempt {attempt + 1}): {sql}\n")

        results = run_sql(sql)

        if not isinstance(results, str):
            break

        print(f"  -> {results}")
        if attempt < MAX_SQL_RETRIES - 1:
            print("  -> Retrying...\n")
            messages.append({"role": "assistant", "content": sql})
            messages.append({
                "role": "user",
                "content": f"That generated this SQLite error: {results}. Please fix the SQL query and try again. Return ONLY the raw SQL code.",
            })
        else:
            print("  -> Max retries reached. Query failed.")
            return

    if not results:
        # Route empty results back to LLM for conversational handling
        empty_prompt = (
            f'The user asked: "{query}". '
            f'The database returned 0 rows for the SQL: {sql}. '
            'Respond directly to the user as Sabby. Explain conversationally that '
            'there is no matching data in their timeline. Do not mention SQL or databases. '
            'Be helpful and suggest alternatives if appropriate.'
        )
        empty_response = llm_call(
            [{"role": "system", "content": empty_prompt}],
            api_key=api_key,
        )
        print(empty_response)
        return

    print(f"--- Results ({len(results)}) ---")

    for r in results:
        output_parts = []
        for key, value in r.items():
            val_str = f"{value:.2f}" if isinstance(value, float) else str(value)

            if key.lower() in (
                "title", "name", "product_name", "video_title",
                "artist_name", "game_title", "song_title",
            ):
                output_parts.insert(0, val_str)
            else:
                output_parts.append(f"{key}: {val_str}")

        print(f"- {' | '.join(output_parts)}")

    # Layer 3: Spotify push if playback was requested
    try_spotify_push(results, query)


def main():
    api_key = get_api_key()

    parser = argparse.ArgumentParser(description="Taste Engine AI Query")
    parser.add_argument("query", type=str, help="Natural language question")
    args = parser.parse_args()

    intent = classify_intent(args.query, api_key)

    if intent == "JUDGE":
        domain = classify_judge_domain(args.query, api_key)
        print(f"  Domain: {domain}")
        if domain == "MUSIC_SONG":
            judge_music_song_candidate(args.query, api_key)
        elif domain == "MUSIC_ARTIST":
            judge_music_candidate(args.query, api_key)
        elif domain in ("FOOD", "GAMING"):
            print(f"⚠️ {domain} JUDGE not yet implemented. Coming soon.")
        else:
            judge_candidate(args.query, api_key)
    elif intent == "VIBE":
        answer_from_vibe_profile(args.query, api_key)
    else:
        query_database(args.query, api_key)


if __name__ == "__main__":
    main()
