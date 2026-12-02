"""
ranker.py — Digest selection: fair-share viral ranking (ranked mode) and the
no-ranking creator-grouped order (all mode).
"""

from __future__ import annotations

import json
import logging
import statistics
from datetime import datetime, timezone
from typing import Any

import atomic_io
import config

logger = logging.getLogger("InstagramDigest.Ranker")
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")


def _num(v: Any) -> float:
    """Coerce a metric to a finite float (None/'12K'/NaN -> 0.0) so a partial
    extractor payload can never raise inside ranking or poison the sort."""
    try:
        f = float(v or 0)
    except (TypeError, ValueError):
        return 0.0
    return f if f == f and f not in (float("inf"), float("-inf")) else 0.0


def calculate_creator_baseline(reels: list[dict[str, Any]]) -> float:
    """Calculate median view count baseline for a creator's recent reels."""
    views = [max(1.0, _num(r.get("view_count"))) for r in reels]
    if not views:
        return 1000.0
    return float(statistics.median(views))


def compute_viral_score(reel: dict[str, Any], baseline_views: float) -> float:
    """
    Compute Bayesian-damped creator-normalized viral score:
    1. Reach Ratio: views relative to creator's median baseline.
    2. Sublinear Damping: (reach_ratio ** 0.75) * log10(views) dampens tiny micro-creator spikes
       while rewarding authentic community-wide breakout hits.
    3. Bayesian-smoothed Engagement: (likes + 2*comments + 5) / (views + 100) with 2x comment weight.
    4. Recency decay within the 7-day window.
    """
    import math

    views = max(1.0, _num(reel.get("view_count")))
    likes = _num(reel.get("like_count"))
    comments = _num(reel.get("comment_count"))

    # 1. Reach ratio relative to creator's median baseline
    reach_ratio = views / max(200.0, baseline_views)

    # 2. Damped reach with logarithmic view scaling
    log_scale = math.log10(max(10.0, float(views)))
    damped_reach = math.pow(reach_ratio, 0.75) * log_scale

    # 3. Bayesian-smoothed engagement rate (weights comments 2x, Laplace smoothing prior)
    if reel.get("metrics_estimated"):
        smooth_engagement = 0.0
    else:
        smooth_engagement = (likes + (comments * 2.0) + 5.0) / (views + 100.0)

    # 4. Composite viral score
    score = damped_reach * (1.0 + (smooth_engagement * 4.0))

    # 5. Mild recency bonus within 7-day window if timestamp is present
    ts = _num(reel.get("timestamp"))
    if ts:
        age_hours = max(0.0, (datetime.now(timezone.utc).timestamp() - ts) / 3600.0)
        recency_factor = 1.0 / math.pow((age_hours + 12.0) / 24.0, 0.15)
        score *= recency_factor

    return round(score, 3)


def _coerce_timestamp(value: Any) -> int | float:
    """Coerce a timestamp to a numeric epoch (garbage/None -> 0).

    A non-numeric timestamp would otherwise flow into feed.html
    data-timestamp and break chrono-sort comparisons downstream.
    """
    try:
        num = float(value or 0)
    except (TypeError, ValueError):
        return 0
    return num if num == num and abs(num) != float("inf") else 0


def get_blacklisted_creators() -> set[str]:
    """Retrieve set of blacklisted creator handles (lowercase)."""
    if hasattr(config, "BLACKLIST_FILE") and config.BLACKLIST_FILE.exists():
        try:
            data = json.loads(config.BLACKLIST_FILE.read_text(encoding="utf-8"))
            return set(h.lower().replace("@", "") for h in data.get("creators", []))
        except Exception as exc:
            # Quarantine for forensics; fail open rather than silently
            # discarding bytes. B22: rename, not copy.
            try:
                from datetime import datetime as _dt, timezone as _tz
                ts = _dt.now(_tz.utc).strftime("%Y%m%dT%H%M%SZ")
                backup = config.BLACKLIST_FILE.with_name(
                    f"{config.BLACKLIST_FILE.name}.corrupt-{ts}")
                config.BLACKLIST_FILE.rename(backup)
            except Exception:
                pass
    return set()


def get_favorite_handles(sources: list[dict[str, Any]] | None) -> set[str]:
    """Handles explicitly marked "favorite": true in sources (lowercase).

    Strict `is True`: a manual edit of `"favorite": "false"` (truthy string)
    must never promote a creator.
    """
    favs: set[str] = set()
    for s in sources or []:
        if isinstance(s, dict) and s.get("favorite") is True and s.get("handle"):
            favs.add(str(s["handle"]).lower().replace("@", ""))
    return favs


CATEGORY_ALIASES = {
    "tech": "ai_tech",
    "explainer": "niche",
    "culture": "entertainment",
}


def get_category_ceiling(top_n: int) -> int:
    """Maximum reels any single category may occupy in a digest of top_n."""
    share = float(getattr(config, "MAX_CATEGORY_SHARE", 0.50))
    return max(1, int(top_n * share))


def rank_top_reels(
    candidates: list[dict[str, Any]],
    sources: list[dict[str, Any]],
    top_n: int = config.TOP_DIGEST_COUNT,
    max_per_creator: int | dict[str, int] = config.MAX_PER_CREATOR,
    seed: str | int | None = None,
    shuffle: bool = True,
) -> list[dict[str, Any]]:
    """
    Execute Fair-Share Ranking with Category Ceiling & Deterministic Interleaving:
    1. Calculate baseline per creator and viral scores (favorites get a
       score boost so non-viral taste-aligned reels still compete).
    2. Normalize category assignments across the thematic buckets.
    3. Guarantee representation (1 top reel per creator, FAVORITE_GUARANTEED_PICKS
       for favorites).
    4. Fill remaining slots by pure viral score, respecting the per-creator
       cap (favorites get FAVORITE_MAX_PER_CREATOR) and the per-category
       ceiling (no fixed percentage targets).
    5. Pseudo-randomly interleave/shuffle the final selected pool (using seed) so categories blend smoothly.
    6. Assign sequential ranks #01 to #N.
    """
    import random

    favorites = get_favorite_handles(sources)
    try:
        fav_picks = max(1, int(getattr(config, "FAVORITE_GUARANTEED_PICKS", 2) or 2))
    except (TypeError, ValueError):
        fav_picks = 2
    try:
        fav_cap = max(1, int(getattr(config, "FAVORITE_MAX_PER_CREATOR", 8) or 8))
    except (TypeError, ValueError):
        fav_cap = 8
    try:
        fav_boost = float(getattr(config, "FAVORITE_SCORE_BOOST", 1.5) or 1.5)
    except (TypeError, ValueError):
        fav_boost = 1.5
    if fav_boost <= 0:
        fav_boost = 1.0

    if isinstance(max_per_creator, dict) and favorites:
        max_per_creator = {**max_per_creator,
                           **{h: fav_cap for h in favorites if h not in max_per_creator}}

    def _creator_cap(h: str) -> int:
        if isinstance(max_per_creator, dict):
            base = max_per_creator.get(h, config.MAX_PER_CREATOR)
        else:
            base = max_per_creator
        if h in favorites:
            return fav_cap
        try:
            return int(base)
        except (TypeError, ValueError):
            return config.MAX_PER_CREATOR

    blacklist = get_blacklisted_creators()
    sources = [s for s in (sources or []) if isinstance(s, dict)]
    candidates = [c for c in (candidates or []) if isinstance(c, dict)]
    if blacklist:
        candidates = [c for c in candidates if str(c.get("creator_handle", "")).lower().replace("@", "") not in blacklist]
        sources = [s for s in sources if str(s.get("handle", "")).lower().replace("@", "") not in blacklist]

    if not candidates:
        logger.warning("No candidate reels provided to ranker.")
        return []

    # Map sources by handle for category and display name lookup
    sources_by_handle = {s["handle"].lower().replace("@", ""): s for s in sources if "handle" in s}

    # Group candidate reels by creator
    by_creator: dict[str, list[dict[str, Any]]] = {}
    for r in candidates:
        if not isinstance(r, dict) or not r.get("creator_handle") or not r.get("id"):
            logger.warning("Skipping malformed candidate: %r", r)
            continue
        h = r["creator_handle"].lower().replace("@", "")
        by_creator.setdefault(h, []).append(r)

    # Calculate baselines and assign scores
    scored_pool: list[dict[str, Any]] = []
    for handle, creator_reels in by_creator.items():
        baseline = calculate_creator_baseline(creator_reels)
        src = sources_by_handle.get(handle, {})
        creator_name = src.get("name") or handle
        raw_category = src.get("category") or "entertainment"
        category = CATEGORY_ALIASES.get(raw_category, raw_category)

        for reel in creator_reels:
            base_score = compute_viral_score(reel, baseline)
            item = dict(reel)
            item["creator_name"] = creator_name
            item["category"] = category
            item["archetype"] = src.get("archetype") or ("lifestyle" if category == "entertainment" else "educational")
            item["timestamp"] = _coerce_timestamp(reel.get("timestamp"))
            if isinstance(reel.get("taken_at"), (int, float)) and reel.get("taken_at"):
                item["taken_at"] = _coerce_timestamp(reel.get("taken_at"))
            item["base_viral_score"] = base_score
            if handle in favorites:
                item["viral_score"] = round(base_score * fav_boost, 3)
            else:
                item["viral_score"] = base_score
            item["is_favorite"] = handle in favorites
            scored_pool.append(item)

    # Sort each creator's reels descending by viral_score
    creator_queues: dict[str, list[dict[str, Any]]] = {}
    for item in sorted(scored_pool, key=lambda x: x["viral_score"], reverse=True):
        creator_queues.setdefault(item["creator_handle"].lower().replace("@", ""), []).append(item)

    selected: list[dict[str, Any]] = []
    creator_counts: dict[str, int] = {h: 0 for h in creator_queues}
    used_ids: set[str] = set()

    # Step 1: Guaranteed Representation — 1 top reel per creator, fav_picks
    # for favorites so taste-aligned creators always have a base presence.
    _first_picks: list[tuple[str, dict[str, Any]]] = []
    for handle, q in creator_queues.items():
        picks = fav_picks if handle in favorites else 1
        for _ in range(min(picks, len(q))):
            _first_picks.append((handle, q.pop(0)))
    # More creators than slots: keep the highest-score first-picks so the
    # digest never exceeds top_n (guarantee is best-effort past capacity).
    _first_picks.sort(key=lambda t: t[1]["viral_score"], reverse=True)
    for handle, top_pick in _first_picks[:top_n]:
        # B24: a reel attributed to two creators must not become two cards.
        if top_pick["id"] in used_ids:
            creator_queues[handle].insert(0, top_pick)
            continue
        selected.append(top_pick)
        creator_counts[handle] += 1
        used_ids.add(top_pick["id"])
    # Return unselected first-picks to their queues for the fill phase,
    # preserving intra-creator score order (insert front in reverse).
    for handle, top_pick in reversed(_first_picks[top_n:]):
        creator_queues[handle].insert(0, top_pick)

    logger.info("Guaranteed representation selected %d reels (1 per creator, %d for favorites).",
                len(selected), fav_picks)

    # Step 2: Count guaranteed picks per category so the ceiling accounts for them
    ceiling = get_category_ceiling(top_n)
    category_counts: dict[str, int] = {}
    for s in selected:
        cat = s.get("category", "entertainment")
        category_counts[cat] = category_counts.get(cat, 0) + 1

    # Step 3: Fill remaining capacity by pure viral score, skipping reels whose
    # creator is at cap or whose category is at the ceiling.
    fill_pool: list[dict[str, Any]] = []
    for q in creator_queues.values():
        for item in q:
            if item["id"] not in used_ids:
                fill_pool.append(item)
    fill_pool.sort(key=lambda x: x["viral_score"], reverse=True)

    for item in fill_pool:
        if len(selected) >= top_n:
            break
        cat = item.get("category", "entertainment")
        if category_counts.get(cat, 0) >= ceiling:
            continue
        h = item["creator_handle"].lower().replace("@", "")
        if creator_counts[h] < _creator_cap(h) and item["id"] not in used_ids:
            selected.append(item)
            creator_counts[h] += 1
            category_counts[cat] = category_counts.get(cat, 0) + 1
            used_ids.add(item["id"])

    # Step 4: Deterministic Interleaving / Shuffling
    # Mixes categories evenly across the feed so it's not clumped category-by-category
    if shuffle:
        rng_seed = str(seed if seed is not None else "instagram_digest_weekly")
        rng = random.Random(rng_seed)
        rng.shuffle(selected)
    else:
        selected.sort(key=lambda x: x["viral_score"], reverse=True)

    # Step 5: Assign sequential ranks #01 to #N based on feed order
    for idx, item in enumerate(selected, 1):
        item["rank"] = idx
        item["rank_display"] = f"#{idx:02d}"

    logger.info("Fair-share ranking complete: selected %d reels across %d creators.",
                len(selected), len([c for c, count in creator_counts.items() if count > 0]))

    return selected


def _norm_handle(h: Any) -> str:
    return str(h or "").strip().lower().replace("@", "")


def order_all_reels(
    candidates: list[dict[str, Any]],
    sources: list[dict[str, Any]],
    recommended_sources: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """All-reels digest order (DIGEST_MODE=all): no scoring, no caps.

    Followed creators first, one block per creator in ``sources`` list order
    (enabled, not blacklisted); then suggested creators in
    ``recommended_sources`` order (minus followed/blacklisted). Inside a block
    reels run oldest → newest (unknown timestamps last, discovery order as the
    tie-break). Reels whose creator is in neither list are dropped. Items are
    annotated like ``rank_top_reels`` and ranked #01..#N in feed order.
    """
    blacklist = get_blacklisted_creators()
    favorites = get_favorite_handles(sources)

    def _ordered(srcs: list[dict[str, Any]] | None, exclude: set[str]) -> list[tuple[str, dict[str, Any]]]:
        out: list[tuple[str, dict[str, Any]]] = []
        seen: set[str] = set(exclude)
        for s in srcs or []:
            if not isinstance(s, dict) or s.get("enabled") is False:
                continue
            h = _norm_handle(s.get("handle"))
            if not h or h in seen or h in blacklist:
                continue
            seen.add(h)
            out.append((h, s))
        return out

    followed = _ordered(sources, set())
    followed_handles = {h for h, _ in followed}
    suggested = _ordered(recommended_sources, followed_handles)
    suggested_handles = {h for h, _ in suggested}

    by_creator: dict[str, list[tuple[int, dict[str, Any]]]] = {}
    for idx, r in enumerate(candidates or []):
        if not isinstance(r, dict) or not r.get("id"):
            continue
        h = _norm_handle(r.get("source_handle") or r.get("creator_handle"))
        if h in followed_handles or h in suggested_handles:
            by_creator.setdefault(h, []).append((idx, r))

    selected: list[dict[str, Any]] = []
    used_ids: set[str] = set()
    for handle, src in followed + suggested:
        reels = by_creator.get(handle)
        if not reels:
            continue
        raw_category = src.get("category") or "entertainment"
        category = CATEGORY_ALIASES.get(raw_category, raw_category)

        def _key(pair: tuple[int, dict[str, Any]]) -> tuple[bool, float, int]:
            ts = _coerce_timestamp(pair[1].get("timestamp"))
            return (ts <= 0, ts, pair[0])

        for _, reel in sorted(reels, key=_key):
            if reel["id"] in used_ids:
                continue
            used_ids.add(reel["id"])
            item = dict(reel)
            item.pop("source_handle", None)
            item.pop("grid_index", None)
            item["creator_name"] = src.get("name") or handle
            item["category"] = category
            item["archetype"] = src.get("archetype") or ("lifestyle" if category == "entertainment" else "educational")
            item["timestamp"] = _coerce_timestamp(reel.get("timestamp"))
            if isinstance(reel.get("taken_at"), (int, float)) and reel.get("taken_at"):
                item["taken_at"] = _coerce_timestamp(reel.get("taken_at"))
            item["is_favorite"] = handle in favorites
            item["is_recommended"] = handle in suggested_handles
            selected.append(item)

    for idx, item in enumerate(selected, 1):
        item["rank"] = idx
        item["rank_display"] = f"#{idx:02d}"

    logger.info(
        "All-reels order: %d reels from %d followed + %d suggested creators (no ranking, no caps).",
        len(selected),
        len({_norm_handle(i.get("creator_handle")) for i in selected if not i["is_recommended"]}),
        len({_norm_handle(i.get("creator_handle")) for i in selected if i["is_recommended"]}),
    )
    return selected


def save_digest_batch(
    ranked_items: list[dict[str, Any]],
    run_date: str | None = None,
    extra_manifest: dict[str, Any] | None = None,
) -> Path:
    """Save ranked Top 100/250 digest batch to disk."""
    if not run_date:
        run_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    now_iso = datetime.now(timezone.utc).isoformat()
    payload = {
        "run_date": run_date,
        "created_at": now_iso,
        "generated_at": now_iso,
        "count": len(ranked_items),
        "items": ranked_items,
    }
    if extra_manifest:
        payload.update(extra_manifest)
    # Archive first, then the live batch pointer (PY-P2-8): a crash between
    # the two writes must leave the archive ahead, never the live batch
    # ahead of the archive (that confuses the orphan-purge week resolution).
    if hasattr(config, "DIGESTS_DIR"):
        config.DIGESTS_DIR.mkdir(parents=True, exist_ok=True)
        archive_path = config.DIGESTS_DIR / f"{run_date}.json"
        atomic_io.durable_write_json(archive_path, payload)

    atomic_io.durable_write_json(config.DIGEST_BATCH_FILE, payload)

    logger.info("Saved Top %d digest batch to %s", len(ranked_items), config.DIGEST_BATCH_FILE)
    return config.DIGEST_BATCH_FILE
