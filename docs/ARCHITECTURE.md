Taste Engine: Technical Architecture & Workflow Guide
Audience: Technical Management (PopMegaphone)
Scope: End-to-end architecture, data pipelines, and LLM routing workflows
Status: Production (Film & Music active; Food & Gaming in roadmap)
Last Updated: April 6, 2026

________________

1. Executive Summary

The Taste Engine is a highly private, personalized recommendation and retrieval system running on your local infrastructure. Rather than relying on black-box provider algorithms (like Spotify's or TMDB's native recommendations), the Engine treats your behavioral data—every stream, skip, rating, and purchase—as ground truth.

It uses Large Language Models (LLMs) strictly as reasoning and routing engines layered over a highly curated, local SQLite database (taste.db). By separating the data layer from the reasoning layer, the system guarantees that recommendations are based entirely on your actual behavior, not generic algorithmic drift.

________________

2. System Architecture (High Level)

The architecture is divided into four layers:

Layer 0 — Chat Layer (OpenClaw / Sabby): Decides whether the Taste Engine is the right tool. Routes to the appropriate script. Maintains conversational memory.

Layer 1 — Intent Router: A fast, cheap model classifies user intent into DATABASE, VIBE, or JUDGE.

Layer 2 — Domain Logic: The execution engine for each path:
  • DATABASE: Generates and executes read-only SQL against taste.db.
  • JUDGE: Synthesizes behavioral data into calibrated recommendations (FaR framework).
  • VIBE: Answers conversational questions using a weekly-compiled semantic profile + structured track output for music.

Layer 3 — Execution / Side Effects: Pure Python post-processing. Handles Spotify playback (search, queue, push to device), output formatting, and any external API calls. No LLM involved — the model never sees "Spotify."

High-Level Workflow Diagram

[User Message via Telegram]
      │
      ▼
┌────────────────────────────────────────────────────────┐
│ Layer 0: Chat Layer (OpenClaw / Sabby)                 │
│ Model: GPT-5.4 (default) or Claude Opus (elevated)    │
│                                                        │
│ Decides WHETHER to invoke the Taste Engine at all.     │
│ Routes to the appropriate script:                      │
│   • ask_taste.py  → ALL taste queries (facts, JUDGE,  │
│                     vibe, AND music playback)           │
│   • log_song_review.py → explicit ratings              │
│   • ingest_meal.py → food photo ingestion              │
│   • log_movie.py  → film ratings                       │
│   • Other scripts as needed                            │
│                                                        │
│ Also handles: conversation, memory, non-TE tasks       │
└──────────────────────────┬─────────────────────────────┘
                           │ (when TE query detected)
                           ▼
┌────────────────────────────────────────────────────────┐
│ Layer 1: Intent Router (Model: Gemini Flash Lite)      │
│ Classifies query into: DATABASE, VIBE, or JUDGE        │
└──────┬───────────────────────┬──────────────────┬──────┘
       │                       │                  │
       ▼                       ▼                  ▼
┌──────────────┐       ┌──────────────┐   ┌──────────────┐
│   DATABASE   │       │     VIBE     │   │    JUDGE     │
│ (Facts/Data) │       │ (Chat/Style) │   │ (Evaluation) │
└──────┬───────┘       └───────┬──────┘   └───────┬──────┘
       │                       │                  │
       ▼                       ▼                  ▼
[SQL Generator]         [Semantic Profile] [Domain Router]
(Model: GPT-5.4)        (Markdown Text)    (Flash Lite)
       │                       │                  │
       ▼                       ▼                  ▼
[SQLite: mode=ro]       [Conversational     [FaR Engine]
(taste.db)               + tracks JSON]    (Model: Sonnet)
       │                (Model: GPT-5.4)          │
       │                       │                  │
       ▼                       ▼                  ▼
  [Results List]           [Response +      [JSON Judgment]
  (with URIs)              Track List]
       │                       │
       └───────────┬───────────┘
                   ▼
    ┌────────────────────────────────┐
    │ Layer 3: Execution (Python)    │
    │                                │
    │ • Detect playback intent       │
    │   (keyword regex: play, queue, │
    │    put on, spin, throw on)     │
    │ • Resolve tracks on Spotify    │
    │   (spotify_utils.py)           │
    │ • Push to active device        │
    │                                │
    │ No LLM involved. Pure Python.  │
    └────────────────────────────────┘

________________

3. The Query Workflow: Prompt to DB and Back

When you ask a question like "Would I like Running by Baby Huey?" or "What did I play last week?", the system follows a strict state machine:

Step 0: The Chat Layer (OpenClaw / Sabby)

Your message arrives via Telegram. The Chat Layer — Sabby running on OpenClaw — is a full conversational agent with access to your workspace, memory, and a toolkit of scripts. It decides whether the Taste Engine is even the right tool for the job.

For example:
• "Would I like Dune?" → Sabby recognizes this as a taste query and invokes ask_taste.py.
• "Play something moody" → Also routes to ask_taste.py. The VIBE path generates recommendations with a structured track list, and Layer 3 auto-pushes to Spotify.
• "Play my top indie songs" → Routes to ask_taste.py. The DATABASE path generates SQL with spotify_track_uri in results, and Layer 3 pushes to Spotify.
• "Synthetic World by Swamp Dogg is a 4.5" → Routes to log_song_review.py to record the rating.
• "What's on my calendar tomorrow?" → Doesn't touch the Taste Engine at all.

This layer also handles write operations that the Taste Engine's query path intentionally cannot do (since ask_taste.py is strictly read-only). Logging a movie review, ingesting a meal photo, or recording a song rating all flow through dedicated write scripts that Sabby invokes directly.

Models used: GPT-5.4 (default conversational model) or Claude Opus (for elevated/complex tasks). The Chat Layer is the only layer that maintains conversational memory and context across turns.

Step 1: Intent Classification

Once the Chat Layer invokes ask_taste.py, a fast, cheap model (gemini-3.1-flash-lite-preview) intercepts the query and categorizes it:

• DATABASE: Explicit requests for facts, lists, or playback from data (e.g., "Play my top 5 indie songs").
• VIBE: Open-ended or conversational requests (e.g., "Play songs like Synthetic World by Swamp Dogg").
• JUDGE: Requests for an evaluation of a named entity (e.g., "Would I like the movie Dune?").

Step 2: Execution Path

Path A: DATABASE (The SQL Generator)
• Model: gpt-5.4
• Process: The model is given a strict schema prompt detailing only the views and tables it is allowed to access (e.g., v_master_music_distinct, v_master_gaming_library). It generates a raw SQLite query. For music queries, the prompt instructs the model to always include spotify_track_uri in SELECT results. Genre queries use mb_artist_tags (JOIN pattern) since artist_genres is unpopulated.
• Security & Execution: The query is intercepted by the Python backend and executed using SQLite's ?mode=ro (Read-Only) flag at the C-extension level. This makes accidental or hallucinated DROP or UPDATE commands physically impossible to execute.
• Self-Healing: If the SQL throws an error, the backend feeds the error back to GPT-5.4 for an auto-retry (up to 3 times).
• Layer 3 Hook: Results are Python dicts. If the user expressed playback intent and results contain spotify_track_uri, Layer 3 resolves and pushes tracks to Spotify automatically.

Path B: VIBE (The Conversational Profile)
• Process: For queries that don't require hard database lookups, the system reads semantic_taste_profile.md (a weekly-compiled summary of your tastes) and passes it to GPT-5.4 to answer conversationally.
• Structured Track Output: When the query involves music recommendations, the prompt instructs the model to append a structured JSON track list (artist + title pairs) at the end of its prose response, inside a ```tracks code block.
• Layer 3 Hook: If playback intent is detected, Layer 3 parses the JSON block, resolves each track on Spotify by artist+title search, and pushes to your active device.

Path C: JUDGE (The Evaluation Engine)
• Domain Routing: Flash Lite further categorizes the request into FILM, MUSIC_SONG, MUSIC_ARTIST, FOOD, or GAMING.
• Data Gathering: The backend extracts the item name, looks it up in the database (or external APIs like TMDB if missing), and pulls your highest and lowest-rated items in that domain to serve as "Anchors" and "Triggers."
• Synthesis: Passed to the FaR Engine (see Section 5).
• No Layer 3 Hook: JUDGE answers "would I like X?" — it returns judgments, not playlists. No playback push.

________________

4. Layer 3: The Spotify Execution Layer

Layer 3 is pure Python — no LLM involved. It handles the "last mile" of turning taste query results into actual music playback.

How it works:
1. Playback Intent Detection: A simple keyword regex checks if the user said "play," "queue," "put on," "push to spotify," "start playing," "throw on," or "spin." No LLM needed.
2. Track Resolution:
   • DATABASE path: Results already contain spotify_track_uri — used directly.
   • VIBE path: The ```tracks JSON block is parsed to extract artist+title pairs. Each pair is searched on Spotify via the Web API.
3. Playback Push: Resolved URIs are sent to Spotify's player endpoint, which starts playback on the user's active device.

Key design decisions:
• The model never sees "Spotify" in any prompt. Playback is execution, not reasoning.
• spotify_utils.py is a shared module (OAuth refresh, search, queue, play) imported by ask_taste.py and play_music.py.
• If no active Spotify device is found, Layer 3 reports "NO_ACTIVE_DEVICE" — it doesn't fail silently.

________________

5. The JUDGE Framework & FaR Architecture

The JUDGE engine is the crown jewel of the Taste Engine. Instead of asking an LLM "Will PopMegaphone like X?", we use the Fact-and-Reflection (FaR) architecture.

We supply a heavy prompt containing:
1. Calibration Rules: Hardcoded realities about your taste (e.g., "Twee is an aversion", "Atmospheric stasis without payoff is a skip risk").
2. Candidate Data: The metadata for the requested item.
3. Anchors: Your most engaged/highest-rated historical items.
4. Triggers: Items you frequently skip or rate poorly.

Model: claude-sonnet-4-6 (Chosen for superior nuanced reasoning over GPT-5.4).

Case Study: Film JUDGE
• Accuracy: 95.8% (Calibrated April 2026).
• Data Sources: Uses your Letterboxd ratings, watch history, and 46,000+ TMDB keywords to find semantic overlap between the candidate film and your highly-rated anchors.

Case Study: Music JUDGE
• Accuracy: 84%+ (Calibrated April 2026).
• Innovation: Separates Artist judgment from Song judgment.
• Behavioral Signals: Looks at "Committed Plays" (>30 seconds) vs. Skip Rates.
• Metadata Enrichment: Since Spotify's API gutted its genre data, the Engine now cross-references your listening history with MusicBrainz to pull community-curated genres and tags.
• Explicit Ratings: Integrates a localized table (music_song_reviews) where your direct, 1-to-5 ratings are injected into the context window as absolute ground truth.

________________

6. Data Pipeline & Middleware

The Engine is only as smart as its data.

Ingestion Cron Jobs
• Spotify Sync: Runs every 2 hours (10 AM–6 PM). Pulls recent tracks and updates spotify_history.
• TMDB Sync: Runs nightly at 2:15 AM. Updates local availability for streaming services you subscribe to (Max, Hulu, Prime, Criterion).
• Profile Extraction: Runs weekly to summarize recent behavioral shifts into the Vibe profile.

SQL Middleware (Views)
To prevent the LLM from writing overly complex, hallucination-prone JOIN statements, the database uses pre-computed Views. For example:

• v_master_music_distinct: Rolls up thousands of individual Spotify play events into a clean, deduplicated list of unique songs with their lifetime play counts and skip rates.
• master_timeline: A unified chronological view that normalizes completely different data structures (Amazon dollars spent, Spotify milliseconds played, Prime Video seconds viewed) into a single queryable timeline.

________________

7. Security & Infrastructure Boundaries

1. The DB is an API Key: taste.db contains your literal financial and behavioral footprint. It is secured locally.
2. Read-Only Enforcement: All natural language SQL queries execute in strict read-only mode.
3. Write Paths are Scripted: Writes (like log_song_review.py or ingest_meal.py) never happen via LLM-generated SQL. They use strictly typed Python functions with --dry-run support, ensuring data integrity.
4. Layer 3 Isolation: Spotify credentials (OAuth tokens) are loaded only by spotify_utils.py at execution time. They never appear in any LLM prompt or context window.

________________

8. Roadmap

• P-129 (Multi-Domain Expansion):
  • Phase 2: Food. Expanding JUDGE to evaluate restaurants and dishes based on your logged meals and CookUnity ratings.
  • Phase 3: Gaming. Evaluating game libraries based on session lengths and completion status.
• P-130 (Music Truth Data): Collecting high-leverage explicit song ratings to improve music JUDGE accuracy from 84% toward film JUDGE levels.
• Amazon Purchase Integration: Surfacing purchase history correlations directly into the Timeline and Semantic Profile.
