# MY Taste Engine

> **A museum, not a workshop.** This repository is a showcase of a private, local-first recommendation and retrieval system built entirely on the personal data you already own. By law (GDPR/CCPA), tech giants are required to give you your behavioral data. We requested a decade of Spotify streams, Amazon purchases and Prime Video history, YouTube and YouTube Music history, Letterboxd diaries, and Xbox and PlayStation gaming data, unifying them here. This project proves what you can build when you actually ask for it. (A sanitized, synthetic sample database—`taste_sanitized.db`—is included in this repo so you can explore the schema yourself). It is meant to be read as an architecture reference and philosophy document, not deployed as a turnkey product.

## The Philosophy

Most "AI recommendation" systems are just prompt wrappers around ChatGPT, or they rely entirely on the algorithmic drift of opaque providers (like Spotify or TMDB). 

The Taste Engine takes a different stance:
1. **You already own the ground truth.** Every stream, skip, rating, and purchase is legally yours to download. We use that raw behavioral data as the absolute ground truth.
2. **LLMs are reasoning engines, not recommendation engines.** We don't ask the LLM "What should I listen to?" We ask the LLM to write SQL against a decade of local listening history, or we feed it explicit behavioral anchors to evaluate a specific item.
3. **The data stays local.** The database (`taste.db`) contains the literal financial and behavioral footprint of a human life. It doesn't get uploaded to the cloud.

## What It Actually Does

Because the engine holds the complete timeline of a human's digital life, it can answer questions that no single platform can. It isn't just a recommendation bot—it's a cross-domain memory retrieval system.

**Cross-Domain Timeline Queries (The DATABASE Path)**
You can ask it to cross-reference your life:
* *"What movies did I watch on days I bought shoes on Amazon?"*
* *"Show me the YouTube videos I watched the week after I went to that pizza place in Downtown."*

**Real-World Context (Events & People)**
We don't just track digital consumption. The database includes custom `life_events` and `people` tables. We log real-world events (like vacations, moves, or dinners) and tie them to exact dates and people. This means you can ask: *"What was that album I was obsessing over right after I got back from Tokyo?"* or *"What restaurants did I go to with Sarah last year?"* The Engine joins the real-world event dates to your digital streaming and purchase history to find the exact answer.

**The VIBE & JUDGE Paths**
You can ask it hyper-specific aesthetic questions:
* *"Recommend a movie I'd like based on my Spotify listening history."*
* *"Would I like the new Paul Thomas Anderson film? Analyze my Letterboxd ratings and tell me why."*
* *"Play me something weird and propulsive—no twee indie pop."* 

When it resolves a music request, **Layer 3** of the architecture physically reaches out via the Spotify API and pushes the tracks directly to the active speaker in the room. No clicking required.

**Continuous Chat Calibration**
The system is alive. Instead of just relying on passive data dumps, I can text my AI directly from my phone while I'm walking or out to dinner: 
* *"Rate this song 4.5/5, the horn section drop is incredible."* 
* *"Log this movie as a 2/5, felt way too manipulative and twee."*

The AI parses the natural language, writes the structured rating and review notes directly into the SQLite database, and instantly adjusts the baseline weights for all future recommendations. 

## How To Get Your Data (The Mini-Guide)

A huge part of this story is that **this data is yours**. You don't need special API access to get your historical foundation. Under GDPR and CCPA regulations, companies are legally obligated to provide it to you. Here is exactly how to request the data that powers this engine:

* **Spotify (Lifetime History):** Go to your Account page on the web -> Privacy Settings -> scroll down to "Download your data" and request your **Extended streaming history**. 
* **Amazon (Purchases & Prime Video):** Go to Account -> "Request Your Information" -> Select "Your Orders" and "Prime Video" to get your shopping and watch history.
* **YouTube & YouTube Music (Watch/Listen History):** Go to [Google Takeout](https://takeout.google.com/). Deselect all, then select only "YouTube and YouTube Music". Choose JSON format.
* **Xbox & PlayStation (Gaming Data):** Request your lifetime gameplay and achievement data through the privacy/account portals of Microsoft and Sony.
* **Letterboxd (Movie Diary):** Go to Settings -> Import & Export -> "Export Your Data".
* **Other Services:** Netflix, Apple TV, Apple Music, Hulu, Steam... almost every service has a privacy export feature. The sky's the limit. **Reclaim your data!**

Once you have these core files, you have the foundation. The Taste Engine simply enriches them (using public APIs like TMDB and MusicBrainz) and dumps them into a local SQLite database. Automated nightly cron jobs then keep the local database fresh moving forward.

## The Architecture

The system uses a strict 4-layer architecture to separate intent, data retrieval, reasoning, and execution:

- **Layer 0 (Chat Layer):** Conversational interface deciding whether the Taste Engine is needed.
- **Layer 1 (Intent Router):** Fast, cheap model (e.g., Flash Lite) classifying the query into DATABASE, VIBE, or JUDGE paths.
- **Layer 2 (Domain Logic):** The execution layer for each path (generating SQL, synthesizing Vibe profiles, or running the FaR JUDGE evaluation).
- **Layer 3 (Execution):** Pure Python post-processing (e.g., pushing resolved tracks to an active Spotify device). **No LLM is involved in execution.**

Read the full technical breakdown in [ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Vibe Coded

This system was designed, built, and continuously maintained entirely through conversational collaboration with my personal AI agent (running inside an [OpenClaw](https://github.com/openclaw/openclaw) deployment). 

It is living proof that you can "vibe code" serious, multi-layer AI architectures without a traditional software engineering background. The OpenClaw agent isn't just the copilot that helped write the scripts—it actively runs the `ask_taste.py` routing in production, acting as the intelligent bridge between my chat messages and the database.

## Repository Contents

* `docs/` — Architecture and methodology documents.
* `taste_sanitized.db` & `schema.sql` — The SQLite database and schema showing the data model, populated with synthetic data to demonstrate the timeline integration.
* `semantic_taste_profile.md` — An example of the Engine's psychological and aesthetic analysis of the user's taste.
* `scripts/` — Sanitized versions of the core routing and execution scripts (`ask_taste.py`, `spotify_utils.py`).

## License

MIT. 

This project is fully open source. If this architecture helps you reclaim your own data, or inspires you to build your own personal Taste Engine, I'd love a shoutout! Tag me or link back to this repo—I'd love to see what you build.
