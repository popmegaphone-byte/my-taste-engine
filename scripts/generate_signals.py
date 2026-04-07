#!/usr/bin/env python3
"""
P-076 — Personal Taste Engine
Signal generator + evidence-weighting engine (P-123)

Purpose:
- derive minimal recommendation-support signals from taste.db
- write them into derived_signals
- generate one compact human-readable projection file
- [P-123] compute α/β/γ evidence scores for judgment queries
"""

from __future__ import annotations

import json
import sqlite3
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable
import re
import sys

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
DB_PATH = Path('taste.db')
OUT_PATH = Path('./summaries/recommendation-notes.md')
SEMANTIC_PROFILE_PATH = Path('./semantic_taste_profile.md')
DB_TIMEOUT = 30.0  # seconds

# P-123 Evidence weights
ALPHA = 3.0   # Strong evidence multiplier
BETA = 0.5    # Weak evidence multiplier
GAMMA = -5.0  # Negative evidence penalty

POSITIVE_REVIEW_MARKERS = [
    'great', 'amazing', 'love', 'masterpiece', 'favorite', 'incredible', 'beautiful',
    'perfect', 'excellent', 'fantastic', 'wonderful', 'one of the best'
]

NEGATIVE_REVIEW_MARKERS = [
    'boring', 'bad', 'terrible', 'awful', 'hate', 'hated', 'dull', 'endured',
    'massacred', 'waste', 'stupid', 'annoying', 'tedious'
]

NON_TASTE_TAGS = {'amazon', 'purchased', 'owned'}

MOOD_KEYWORDS = {
    'melancholy': ['melancholy', 'melancholic', 'sad', 'wistful', 'lonely'],
    'fun': ['fun', 'funny', 'blast', 'delightful', 'playful'],
    'abrasive': ['mean', 'brutal', 'ugly', 'grimy', 'sleazy', 'abrasive'],
    'beautiful': ['beautiful', 'gorgeous', 'sensual', 'romantic', 'tender'],
    'electric': ['electric', 'alive', 'wild', 'feral', 'charged', 'electricity'],
}


@dataclass
class Signal:
    signal_type: str
    subject_type: str
    subject_value: str
    score: float | None
    confidence: float | None
    evidence: dict
    notes: str | None = None


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def normalize_tag(tag: str) -> str:
    return tag.strip().lower()


def parse_tags(text: str | None) -> list[str]:
    if not text:
        return []
    return [normalize_tag(x) for x in text.split(',') if x.strip()]


def confidence_from_count(count: int) -> float:
    # small, simple V1 heuristic
    if count <= 1:
        return 0.35
    if count == 2:
        return 0.5
    if count == 3:
        return 0.65
    if count == 4:
        return 0.78
    return 0.9


def compute_signals(conn: sqlite3.Connection) -> list[Signal]:
    cur = conn.cursor()

    rows = cur.execute(
        """
        SELECT
            f.title,
            f.year,
            i.rating_value,
            i.review_text,
            i.rewatch_flag,
            i.tags_text,
            i.interaction_type,
            i.watched_date,
            i.interaction_date
        FROM interactions i
        JOIN films f ON f.id = i.film_id
        """
    ).fetchall()

    liked_tags = Counter()
    disliked_tags = Counter()
    stretch_tags = Counter()
    mood_hits = defaultdict(Counter)
    safe_films = {}
    miss_films = {}

    for title, year, rating, review_text, rewatch_flag, tags_text, interaction_type, watched_date, interaction_date in rows:
        review_lower = (review_text or '').lower()
        tags = [t for t in parse_tags(tags_text) if t not in NON_TASTE_TAGS]
        rating = float(rating) if rating is not None else None

        positive_review = any(marker in review_lower for marker in POSITIVE_REVIEW_MARKERS)
        negative_review = any(marker in review_lower for marker in NEGATIVE_REVIEW_MARKERS)

        if rating is not None and (rating >= 4.5 or (rating >= 4.0 and (positive_review or rewatch_flag == 1))):
            key = (title, year)
            prev = safe_films.get(key)
            cand = (title, year, rating, bool(rewatch_flag), bool(review_text))
            if prev is None or cand[2:] > prev[2:]:
                safe_films[key] = cand
            for tag in tags:
                liked_tags[tag] += 1

        if rating is not None and 3.5 <= rating < 4.5:
            for tag in tags:
                stretch_tags[tag] += 1

        if rating is not None and (rating <= 2.0 or (rating <= 2.5 and negative_review)):
            key = (title, year)
            prev = miss_films.get(key)
            cand = (title, year, rating, bool(review_text))
            if prev is None or (cand[2], cand[3]) < (prev[2], prev[3]):
                miss_films[key] = cand
            for tag in tags:
                disliked_tags[tag] += 1

        for mood, keywords in MOOD_KEYWORDS.items():
            if any(k in review_lower for k in keywords):
                mood_hits[mood]['review_matches'] += 1
                for tag in tags:
                    mood_hits[mood][tag] += 1

    signals: list[Signal] = []

    # Safe fit tags
    for tag, count in liked_tags.most_common(12):
        if count < 2:
            continue
        signals.append(
            Signal(
                signal_type='safe_fit',
                subject_type='tag',
                subject_value=tag,
                score=float(count),
                confidence=confidence_from_count(count),
                evidence={'support_count': count, 'kind': 'liked_tag_cluster'},
                notes='Repeatedly associated with strong positive interactions',
            )
        )

    # Stretch fit tags
    for tag, count in stretch_tags.most_common(10):
        if count < 2 or tag in liked_tags:
            continue
        signals.append(
            Signal(
                signal_type='stretch_fit',
                subject_type='tag',
                subject_value=tag,
                score=float(count),
                confidence=confidence_from_count(count) * 0.85,
                evidence={'support_count': count, 'kind': 'mid_positive_tag_cluster'},
                notes='Moderately positive pattern; plausible but less proven',
            )
        )

    # Likely miss tags
    for tag, count in disliked_tags.most_common(10):
        if count < 2:
            continue
        signals.append(
            Signal(
                signal_type='likely_miss',
                subject_type='tag',
                subject_value=tag,
                score=float(count),
                confidence=confidence_from_count(count),
                evidence={'support_count': count, 'kind': 'negative_tag_cluster'},
                notes='Repeatedly associated with low-rated or negatively reviewed interactions',
            )
        )

    # Mood fit notes
    for mood, counter in mood_hits.items():
        total = counter.get('review_matches', 0)
        if total == 0:
            continue
        top_tags = [tag for tag, c in counter.most_common() if tag != 'review_matches'][:5]
        signals.append(
            Signal(
                signal_type='mood_fit',
                subject_type='mood',
                subject_value=mood,
                score=float(total),
                confidence=min(0.9, 0.4 + total * 0.08),
                evidence={'review_matches': total, 'top_tags': top_tags},
                notes='First-pass mood cue inferred from review language + associated tags',
            )
        )

    # Safe / miss film exemplars
    safe_films_sorted = sorted(safe_films.values(), key=lambda x: (-x[2], -int(x[3]), -int(x[4]), x[0]))[:12]
    miss_films_sorted = sorted(miss_films.values(), key=lambda x: (x[2], -int(x[3]), x[0]))[:12]

    for title, year, rating, rewatch, has_review in safe_films_sorted[:8]:
        signals.append(
            Signal(
                signal_type='safe_fit',
                subject_type='film',
                subject_value=f'{title} ({year})',
                score=rating,
                confidence=0.95 if rewatch or has_review else 0.8,
                evidence={'rating': rating, 'rewatch': rewatch, 'has_review': has_review},
                notes='High-confidence exemplar of PopMegaphone fit',
            )
        )

    for title, year, rating, has_review in miss_films_sorted[:8]:
        signals.append(
            Signal(
                signal_type='likely_miss',
                subject_type='film',
                subject_value=f'{title} ({year})',
                score=rating,
                confidence=0.9 if has_review else 0.75,
                evidence={'rating': rating, 'has_review': has_review},
                notes='Low-confidence fit / useful anti-rec exemplar',
            )
        )

    return signals


def store_signals(conn: sqlite3.Connection, signals: list[Signal]) -> None:
    cur = conn.cursor()
    cur.execute("DELETE FROM derived_signals WHERE signal_type IN ('safe_fit', 'stretch_fit', 'likely_miss', 'mood_fit')")

    generated_at = now_iso()
    for s in signals:
        cur.execute(
            """
            INSERT INTO derived_signals (
                signal_type,
                subject_type,
                subject_value,
                score,
                confidence,
                evidence_json,
                generated_at,
                notes
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                s.signal_type,
                s.subject_type,
                s.subject_value,
                s.score,
                s.confidence,
                json.dumps(s.evidence, ensure_ascii=False, sort_keys=True),
                generated_at,
                s.notes,
            ),
        )
    conn.commit()


def render_notes(conn: sqlite3.Connection) -> str:
    cur = conn.cursor()

    def fetch(kind: str):
        return cur.execute(
            """
            SELECT signal_type, subject_type, subject_value, score, confidence, evidence_json, notes
            FROM derived_signals
            WHERE signal_type = ?
            ORDER BY COALESCE(confidence, 0) DESC, COALESCE(score, 0) DESC, subject_value ASC
            """,
            (kind,),
        ).fetchall()

    safe = fetch('safe_fit')
    stretch = fetch('stretch_fit')
    miss = fetch('likely_miss')
    mood = fetch('mood_fit')

    lines = []
    lines.append('# Recommendation Notes')
    lines.append('')
    lines.append('_Generated from P-076 taste.db. Internal working notes for recommendation support, not a user-facing report._')
    lines.append('')

    lines.append('## Safe zones')
    if safe:
        for row in safe[:12]:
            label = row[2]
            conf = f"{row[4]:.2f}" if row[4] is not None else 'n/a'
            notes = row[6] or ''
            lines.append(f'- **{label}** — confidence {conf}. {notes}')
    else:
        lines.append('- None yet.')
    lines.append('')

    lines.append('## Stretch zones')
    if stretch:
        for row in stretch[:10]:
            label = row[2]
            conf = f"{row[4]:.2f}" if row[4] is not None else 'n/a'
            notes = row[6] or ''
            lines.append(f'- **{label}** — confidence {conf}. {notes}')
    else:
        lines.append('- None yet.')
    lines.append('')

    lines.append('## Likely misses')
    if miss:
        for row in miss[:12]:
            label = row[2]
            conf = f"{row[4]:.2f}" if row[4] is not None else 'n/a'
            notes = row[6] or ''
            lines.append(f'- **{label}** — confidence {conf}. {notes}')
    else:
        lines.append('- None yet.')
    lines.append('')

    lines.append('## Mood cues')
    if mood:
        for row in mood[:10]:
            evidence = json.loads(row[5]) if row[5] else {}
            top_tags = evidence.get('top_tags', [])
            conf = f"{row[4]:.2f}" if row[4] is not None else 'n/a'
            if top_tags:
                lines.append(f'- **{row[2]}** — confidence {conf}. Top associated tags: {", ".join(top_tags)}')
            else:
                lines.append(f'- **{row[2]}** — confidence {conf}.')
    else:
        lines.append('- None yet.')
    lines.append('')

    lines.append('## Confidence caveats')
    lines.append('- This is a first-pass signal layer from Letterboxd only.')
    lines.append('- Mood fit is especially tentative; it should support judgment, not replace conversation.')
    lines.append('- Safe / stretch / likely-miss labels should be tested against real recommendation prompts before being treated as trustworthy.')
    lines.append('')

    return '\n'.join(lines)


# ---------------------------------------------------------------------------
# P-123: Evidence Weighting for Judgment Queries
# ---------------------------------------------------------------------------

def parse_comma_field(val: str | None) -> list[str]:
    """Split a comma-separated DB field into normalized lowercase tokens."""
    if not val:
        return []
    return [x.strip().lower() for x in val.split(',') if x.strip()]


def load_semantic_profile() -> dict:
    """Parse semantic_taste_profile.md into positive/negative keyword sets.
    
    Returns dict with keys: positive_keywords, negative_keywords, raw_text
    """
    if not SEMANTIC_PROFILE_PATH.exists():
        return {'positive_keywords': set(), 'negative_keywords': set(), 'raw_text': ''}
    
    text = SEMANTIC_PROFILE_PATH.read_text(encoding='utf-8')
    
    # Extract key phrases from the profile sections
    positive_keywords = set()
    negative_keywords = set()
    
    # Known strong positive signals from the profile structure
    # These are traits that repeatedly appear with high-rated films
    pos_patterns = [
        'systems of domination', 'identity under pressure', 'cosmic', 'absurd dread',
        'heightened style', 'stylization', 'verbal sophistication', 'formal beauty',
        'nightmare atmosphere', 'mythic masculinity', 'cinema as texture',
        'psychologically destabilizing', 'morally corrosive', 'visually bold',
        'emotionally severe', 'old hollywood', 'classic wit', 'hypnotic',
        'deadpan intelligence', 'formal rigor', 'dark humor', 'competence',
        'atmosphere', 'intensity of authorship', 'neon', 'dread',
        'precision', 'charm', 'theatricality', 'romantic artifice',
        'controlled', 'immersive', 'composed',
    ]
    positive_keywords.update(pos_patterns)
    
    # Known negative / aversion signals
    # (These would be populated as PopMegaphone identifies explicit aversions)
    neg_patterns = [
        'sentimental', 'manipulative', 'saccharine', 'preachy',
    ]
    negative_keywords.update(neg_patterns)
    
    return {
        'positive_keywords': positive_keywords,
        'negative_keywords': negative_keywords,
        'raw_text': text,
    }


def compute_evidence(conn: sqlite3.Connection, target_title: str, target_year: int | None = None) -> dict:
    """Compute α/β/γ evidence scores for a target movie.
    
    Returns a structured JSON-ready dict for LLM consumption.
    """
    cur = conn.cursor()
    
    # --- Resolve target from the view ---
    if target_year:
        target = cur.execute(
            "SELECT * FROM vw_taste_judgement_context WHERE LOWER(title) = LOWER(?) AND year = ?",
            (target_title, str(target_year))
        ).fetchone()
    else:
        target = cur.execute(
            "SELECT * FROM vw_taste_judgement_context WHERE LOWER(title) = LOWER(?)",
            (target_title,)
        ).fetchone()
    
    col_names = [d[0] for d in cur.description] if cur.description else []
    
    if not target:
        return {
            'status': 'not_found',
            'target': target_title,
            'message': f'No film found matching "{target_title}" in the database.',
            'judgment_possible': False,
        }
    
    t = dict(zip(col_names, target))
    
    target_directors = parse_comma_field(t.get('directors'))
    target_genres = parse_comma_field(t.get('genres'))
    target_cast = parse_comma_field(t.get('cast_top5'))
    target_overview = (t.get('overview') or '').lower()
    
    # If user already has strong opinion on this film, report that directly
    if t.get('user_avg_rating') is not None:
        return {
            'status': 'already_rated',
            'target': f"{t['title']} ({t['year']})",
            'user_avg_rating': t['user_avg_rating'],
            'is_high_confidence_like': bool(t.get('is_high_confidence_like')),
            'interaction_count': t.get('interaction_count'),
            'has_rewatch': bool(t.get('has_rewatch')),
            'message': 'User has already rated this film. Evidence scoring not needed.',
            'judgment_possible': True,
        }
    
    # --- Load semantic profile ---
    profile = load_semantic_profile()
    
    # --- Gather user's historical high-rated films for comparison ---
    high_rated = cur.execute(
        """SELECT title, year, directors, genres, cast_top5, user_avg_rating, overview
           FROM vw_taste_judgement_context
           WHERE user_avg_rating >= 4.5 AND is_high_confidence_like = 1"""
    ).fetchall()
    high_cols = [d[0] for d in cur.description]
    
    low_rated = cur.execute(
        """SELECT title, year, directors, genres, cast_top5, user_avg_rating, overview
           FROM vw_taste_judgement_context
           WHERE user_avg_rating IS NOT NULL AND user_avg_rating <= 2.0"""
    ).fetchall()
    
    # --- Build frequency maps from high-rated films ---
    liked_directors = Counter()
    liked_genres = Counter()
    liked_cast = Counter()
    disliked_directors = Counter()
    disliked_genres = Counter()
    
    for row in high_rated:
        h = dict(zip(high_cols, row))
        for d in parse_comma_field(h.get('directors')):
            liked_directors[d] += 1
        for g in parse_comma_field(h.get('genres')):
            liked_genres[g] += 1
        for c in parse_comma_field(h.get('cast_top5')):
            liked_cast[c] += 1
    
    for row in low_rated:
        h = dict(zip(high_cols, row))
        for d in parse_comma_field(h.get('directors')):
            disliked_directors[d] += 1
        for g in parse_comma_field(h.get('genres')):
            disliked_genres[g] += 1
    
    # --- Compute evidence ---
    strong_evidence = []   # α
    weak_evidence = []     # β
    negative_evidence = [] # γ
    unknowns = []
    
    # Director analysis
    for d in target_directors:
        if liked_directors.get(d, 0) >= 2:
            strong_evidence.append({
                'type': 'director_pattern',
                'value': d,
                'detail': f'Director appears in {liked_directors[d]} high-rated films',
            })
        elif liked_directors.get(d, 0) == 1:
            weak_evidence.append({
                'type': 'director_single',
                'value': d,
                'detail': f'Director appears in 1 high-rated film (outlier)',
            })
        if disliked_directors.get(d, 0) >= 1:
            negative_evidence.append({
                'type': 'director_aversion',
                'value': d,
                'detail': f'Director appears in {disliked_directors[d]} low-rated film(s)',
            })
    
    # Genre analysis — ratio-aware: only flag negative if dislike ratio > 40%
    for g in target_genres:
        liked_count = liked_genres.get(g, 0)
        disliked_count = disliked_genres.get(g, 0)
        total = liked_count + disliked_count
        dislike_ratio = disliked_count / total if total > 0 else 0.0
        
        if liked_count >= 3:
            strong_evidence.append({
                'type': 'genre_deep',
                'value': g,
                'detail': f'Genre appears in {liked_count} high-rated films (dislike ratio {dislike_ratio:.0%})',
            })
        elif liked_count >= 1:
            weak_evidence.append({
                'type': 'genre_shallow',
                'value': g,
                'detail': f'Genre overlap with {liked_count} high-rated film(s) — shallow match',
            })
        # Only flag as negative if the dislike ratio is genuinely high
        if disliked_count >= 2 and dislike_ratio > 0.40:
            negative_evidence.append({
                'type': 'genre_aversion',
                'value': g,
                'detail': f'Genre dislike ratio {dislike_ratio:.0%} ({disliked_count} low / {total} total) exceeds threshold',
            })
    
    # Cast analysis
    for c in target_cast:
        if liked_cast.get(c, 0) >= 2:
            strong_evidence.append({
                'type': 'cast_pattern',
                'value': c,
                'detail': f'Actor appears in {liked_cast[c]} high-rated films',
            })
        elif liked_cast.get(c, 0) == 1:
            weak_evidence.append({
                'type': 'cast_single',
                'value': c,
                'detail': 'Actor appears in 1 high-rated film',
            })
    
    # Semantic profile matching (against overview text)
    for kw in profile['positive_keywords']:
        if kw in target_overview:
            strong_evidence.append({
                'type': 'profile_positive',
                'value': kw,
                'detail': f'Semantic profile keyword "{kw}" found in film overview',
            })
    
    for kw in profile['negative_keywords']:
        if kw in target_overview:
            negative_evidence.append({
                'type': 'profile_negative',
                'value': kw,
                'detail': f'Semantic aversion keyword "{kw}" found in film overview',
            })
    
    # --- Identify unknowns ---
    if not target_directors:
        unknowns.append('Missing director metadata')
    if not target_genres:
        unknowns.append('Missing genre metadata')
    if not target_cast:
        unknowns.append('Missing cast metadata')
    if not target_overview:
        unknowns.append('Missing plot overview — semantic profile matching impossible')
    if not t.get('runtime'):
        unknowns.append('Missing runtime')
    
    # --- Calculate composite evidence score ---
    E = (ALPHA * len(strong_evidence)) + (BETA * len(weak_evidence)) + (GAMMA * len(negative_evidence))
    
    # --- Determine confidence tier ---
    total_evidence = len(strong_evidence) + len(weak_evidence)
    if len(strong_evidence) >= 3 and not negative_evidence:
        confidence = 'High'
    elif len(strong_evidence) >= 1 and len(negative_evidence) == 0:
        confidence = 'Medium'
    elif total_evidence == 0:
        confidence = 'Low'
    else:
        confidence = 'Low'
    
    # If too many unknowns, cap confidence
    if len(unknowns) >= 2:
        confidence = 'Low'
    
    return {
        'status': 'computed',
        'target': f"{t['title']} ({t['year']})",
        'evidence_score': round(E, 2),
        'confidence': confidence,
        'strong_evidence': strong_evidence,
        'strong_count': len(strong_evidence),
        'weak_evidence': weak_evidence,
        'weak_count': len(weak_evidence),
        'negative_evidence': negative_evidence,
        'negative_count': len(negative_evidence),
        'unknowns': unknowns,
        'weights': {'alpha': ALPHA, 'beta': BETA, 'gamma': GAMMA},
        'target_metadata': {
            'directors': target_directors,
            'genres': target_genres,
            'cast_top5': target_cast,
            'runtime': t.get('runtime'),
            'has_overview': bool(target_overview),
        },
        'judgment_possible': len(unknowns) < 3,
    }


def main() -> None:
    import argparse
    parser = argparse.ArgumentParser(description="Generate recommendation signals from taste.db")
    parser.add_argument("--dry-run", action="store_true", help="Compute signals but skip DB writes")
    parser.add_argument("--judge", type=str, default=None, metavar='TITLE',
                        help="P-123: Compute evidence score for a target movie title")
    parser.add_argument("--year", type=int, default=None, help="Optional year to disambiguate --judge target")
    args = parser.parse_args()

    if not DB_PATH.exists():
        raise SystemExit(f'Missing DB: {DB_PATH}')

    # P-123: Judge mode — compute evidence for a single target
    if args.judge:
        conn = sqlite3.connect(DB_PATH, timeout=DB_TIMEOUT)
        try:
            result = compute_evidence(conn, args.judge, args.year)
            print(json.dumps(result, indent=2, ensure_ascii=False))
        finally:
            conn.close()
        return

    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(DB_PATH, timeout=DB_TIMEOUT)
    try:
        signals = compute_signals(conn)
        if args.dry_run:
            print(f'[DRY RUN] Generated {len(signals)} signals (not written)')
            for s in signals[:10]:
                print(f'  {s.signal_type}: {s.subject_value} (score={s.score}, conf={s.confidence})')
            if len(signals) > 10:
                print(f'  ... and {len(signals) - 10} more')
            conn.close()
            return
        store_signals(conn, signals)
        OUT_PATH.write_text(render_notes(conn))

        cur = conn.cursor()
        counts = dict(cur.execute(
            "SELECT signal_type, COUNT(*) FROM derived_signals GROUP BY signal_type"
        ).fetchall())

        print('SIGNAL GENERATION COMPLETE')
        for key in ['safe_fit', 'stretch_fit', 'likely_miss', 'mood_fit']:
            print(f'{key}: {counts.get(key, 0)}')
        print(f'notes_file: {OUT_PATH}')
    finally:
        conn.close()


if __name__ == '__main__':
    main()
