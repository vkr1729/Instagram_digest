"""
main.py — Main CLI orchestrator for Instagram Digest v5.0.0.
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import random
import re as _re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX platforms
    fcntl = None  # type: ignore[assignment]

import config
import extractor
import local_server
import ranker
import site_builder
try:
    import storage_r2
except ImportError:
    storage_r2 = None  # type: ignore[assignment]

logger = logging.getLogger("InstagramDigest.Main")
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

MIN_CANDIDATE_RATIO = 0.5      # fraction of the expected candidate count
MAX_EMPTY_CREATOR_RATIO = 0.6  # fraction of creators that returned 0 reels
MIN_DEPLOY_ITEMS = int(config.TOP_DIGEST_COUNT * 0.6)

# All-mode enrichment early stop (creator grids are newest-first).
ENRICH_STOP_MIN_GRID_INDEX = 3   # Instagram pins at most 3 reels at the top of a grid
ENRICH_FAIL_STREAK_STOP = 3      # unreadable reels in a row before skipping a creator
ENRICH_BANK_EVERY = 25           # checkpoint cadence for the all-mode enrichment loop
# Unreadable reels in a row ACROSS creators before all-mode enrichment banks
# and aborts: a mid-run login wall / soft block must never publish a
# near-empty digest (all mode has no 150-reel floor to catch it).
ENRICH_GLOBAL_FAIL_ABORT = 12


def _min_deploy_items(mode: str | None, kind: str | None = None) -> int:
    """Deploy floor for a digest of ``mode``.

    ranked: MIN_DEPLOY_ITEMS (read at call time so tests can monkeypatch it).
    all:    natural count, so any non-empty digest deploys — except an ad-hoc
            run, which must never shrink the live digest (owner decision).
    """
    if config.normalize_digest_mode(mode, "ranked") != "all":
        return MIN_DEPLOY_ITEMS
    if kind == "ad-hoc":
        return max(1, _digest_item_count())
    return 1


def _discovery_depth(category: str, limit_per_creator: int, digest_mode: str) -> int:
    """Reels to collect from a creator's grid. Ranked keeps the legacy 5 (6 for
    food) clamp; all mode takes everything up to ``limit_per_creator``."""
    if digest_mode == "all":
        return max(1, int(limit_per_creator))
    return 6 if category == "food" else min(limit_per_creator, 5)


def _stamp_discovery(reels: list[dict[str, Any]], handle: str) -> None:
    """Remember which source a reel was discovered under and its grid slot, so
    all-mode grouping survives collab re-attribution and the enrichment early
    stop can reason about pinned/top-of-grid reels."""
    h = str(handle or "").strip().lower().replace("@", "")
    for idx, r in enumerate(reels):
        if isinstance(r, dict):
            r.setdefault("source_handle", h)
            r.setdefault("grid_index", idx)


def _all_mode_enrich_queue(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """All-mode replacement for the pass-1 shortlist: every discovered reel,
    deduped by id (first wins), blacklisted creators dropped, discovery order
    (creator by creator, newest-first within a grid) preserved."""
    blacklist = ranker.get_blacklisted_creators()
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for c in candidates or []:
        if not isinstance(c, dict) or not c.get("id") or c["id"] in seen:
            continue
        h = str(c.get("source_handle") or c.get("creator_handle") or "").lower().replace("@", "")
        if h in blacklist:
            continue
        seen.add(c["id"])
        out.append(c)
    return out


def _resequence_ranks(reels: list[dict[str, Any]], downloaded_paths: dict[str, Path]) -> None:
    """Renumber ranks 1..N in feed order after drops, renaming the local
    ``{rank:02d}_handle_id.mp4`` files to match (site_builder's local_url and
    R2 keys derive from the prefix)."""
    for idx, r in enumerate(reels, 1):
        r["rank"] = idx
        r["rank_display"] = f"#{idx:02d}"
        p = downloaded_paths.get(r.get("id"))
        if not p or not p.exists():
            continue
        head, sep, rest = p.name.partition("_")
        if not sep or not head.isdigit():
            continue
        target = p.with_name(f"{idx:02d}_{rest}")
        if target == p:
            continue
        try:
            p.rename(target)
            downloaded_paths[r["id"]] = target
        except OSError as exc:
            logger.warning("Could not re-prefix %s -> %s: %s", p.name, target.name, exc)


def _live_digest_mode() -> str:
    """Mode of the persisted live digest ("ranked" when missing/legacy)."""
    try:
        payload = json.loads(config.DIGEST_BATCH_FILE.read_text(encoding="utf-8"))
    except Exception:
        return "ranked"
    return config.digest_mode_of(payload)


def _filter_direct_playable(reels: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Filter reels for direct stream mode using site_builder._pick_playable.

    Returns (playable_reels, dead_reels).
    """
    playable: list[dict[str, Any]] = []
    dead: list[dict[str, Any]] = []
    for reel in reels:
        cand = site_builder._pick_playable(reel)
        if cand:
            playable.append(reel)
        else:
            logger.debug(
                "_filter_direct_playable: reel %s unplayable. video_cdn_url=%r, video_url=%r",
                reel.get("id"), reel.get("video_cdn_url"), reel.get("video_url")
            )
            dead.append(reel)
    return (playable, dead)


def _quarantine_corrupt(path: Path, exc: Exception) -> None:
    """Move an unreadable state file alongside for forensics (B22: rename,
    not copy — the corrupt original must not survive to fail the next
    retry identically)."""
    try:
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        backup = path.with_name(f"{path.name}.corrupt-{ts}")
        path.rename(backup)
        logger.warning("Quarantined corrupt %s to %s: %s", path, backup, exc)
    except Exception:
        logger.warning("Unreadable %s; starting fresh: %s", path, exc)


def _lock_info_path() -> Path:
    return config.DATA_DIR / ".pipeline.lock.info"


def _write_lock_info() -> None:
    """Best-effort holder sidecar so busy errors can name the owner."""
    try:
        config.DATA_DIR.mkdir(parents=True, exist_ok=True)
        _lock_info_path().write_text(json.dumps({
            "pid": os.getpid(),
            "started_at": datetime.now(timezone.utc).isoformat(),
            "cmd": " ".join(sys.argv[:4]),
        }), encoding="utf-8")
    except Exception:
        pass


def _clear_lock_info() -> None:
    try:
        _lock_info_path().unlink(missing_ok=True)
    except Exception:
        pass


def _holder_is_alive(pid: Any) -> bool:
    try:
        os.kill(int(pid), 0)
        return True
    except Exception:
        return False


def lock_holder_info() -> dict[str, Any] | None:
    """Read the holder sidecar, sweeping it when the owner is provably gone.

    Read-only w.r.t. the lock itself: flock self-heals on process death, so
    this only ever removes stale *metadata*, never breaks a live exclusion.
    """
    try:
        raw = json.loads(_lock_info_path().read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(raw, dict) or not raw.get("pid"):
        return None
    if not _holder_is_alive(raw["pid"]):
        _clear_lock_info()
        return None
    return raw


@contextmanager
def _pipeline_file_lock() -> Iterator[None]:
    """Cross-process exclusion for digest-mutating pipelines.

    ``local_server._PIPELINE_LOCK`` is a threading lock: it cannot see cron
    (run_weekly.sh), login-resume (resume_pending.sh) or manual CLI runs,
    which execute in separate processes. This flock-guarded file is the
    cross-process counterpart. Raises RuntimeError when another pipeline
    holds the lock.
    """
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    lock_path = config.DATA_DIR / ".pipeline.lock"
    if fcntl is None:  # pragma: no cover - non-POSIX fallback
        # PY-P2-1: no exclusion possible here — say so loudly instead of
        # silently allowing concurrent digest mutations.
        logger.warning("fcntl unavailable: cross-process pipeline lock disabled; "
                       "avoid concurrent cron/manual/dashboard runs on this platform.")
        yield
        return
    fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
    acquired = False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            holder = lock_holder_info()
            detail = ""
            if holder:
                detail = (f" (held by pid {holder['pid']} since "
                          f"{holder.get('started_at', '?')}: {holder.get('cmd', '?')})")
            raise PipelineBusy(
                "another pipeline (sync/expand) holds data/.pipeline.lock" + detail
            )
        acquired = True
        _write_lock_info()
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except Exception:
            pass
        # Only remove the sidecar we wrote: a failed contender must never
        # unlink the live holder's attribution.
        if acquired:
            _clear_lock_info()
        os.close(fd)


def get_last_run_info() -> dict[str, Any] | None:
    """Retrieve timestamp and metadata about the last completed sync run."""
    try:
        if config.LAST_RUN_FILE.exists():
            return json.loads(config.LAST_RUN_FILE.read_text(encoding="utf-8"))
    except Exception as exc:
        _quarantine_corrupt(config.LAST_RUN_FILE, exc)
    return None


def save_last_run_info(week_id: str, timestamp: float | None = None,
                       since_timestamp: int | None = None,
                       kind: str | None = None) -> dict[str, Any]:
    """Persist the timestamp and week_id of a successful sync run."""
    ts = timestamp if timestamp is not None else time.time()
    dt_utc = datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
    info = {
        "timestamp": ts,
        "last_run_utc": dt_utc,
        "week_id": week_id,
        # Weekly runs cover the full window; ad-hoc runs are top-ups that must
        # not shorten the next weekly anchor (F20). B17: the kind is passed
        # explicitly by callers — inferring it from since_timestamp mis-tags
        # anchored weeklies (which carry a timestamp) as ad-hoc.
        "kind": kind if kind in ("weekly", "ad-hoc") else ("ad-hoc" if since_timestamp is not None else "weekly"),
    }
    try:
        import atomic_io
        atomic_io.durable_write_json(config.LAST_RUN_FILE, info)
        logger.info("Saved last run info: %s (%s)", dt_utc, week_id)
    except Exception as exc:
        logger.warning("Failed saving last_run.json: %s", exc)
    return info


_SAFE_COMPONENT_RE = _re.compile(r"[^A-Za-z0-9._-]")


def _safe_component(value: Any, fallback: str) -> str:
    """Filename / R2-key component: strips path separators and glob
    metacharacters, never empty, never a dot-segment."""
    s = _SAFE_COMPONENT_RE.sub("", str(value or "")).strip(".")
    return s or fallback


def _digest_item_count() -> int:
    """Return the item count of the persisted digest batch (0 when missing/unreadable)."""
    try:
        payload = json.loads(config.DIGEST_BATCH_FILE.read_text(encoding="utf-8"))
        items = payload.get("items", [])
        return len(items) if isinstance(items, list) else 0
    except Exception:
        return 0


def _persisted_digest_week() -> str:
    """Return the run_date the persisted live digest points at ("" when missing/unreadable).

    The Pages feed and the iOS app play this week's R2 keys until a new
    save_digest_batch lands, so the JIT purger must never delete it first.
    """
    try:
        payload = json.loads(config.DIGEST_BATCH_FILE.read_text(encoding="utf-8"))
        week = payload.get("run_date") or ""
        return week if isinstance(week, str) else ""
    except Exception:
        return ""


# Stalled job protection: any checkpoint older than CHECKPOINT_TTL_HOURS (default 24h)
# must never be resumed automatically.
MAX_CHECKPOINT_AGE_HOURS = getattr(config, "CHECKPOINT_TTL_HOURS", 24.0)


def _sync_progress_usable(loaded_sync: dict[str, Any], limit_per_creator: int,
                          since_timestamp: int | None, resume: bool,
                          banked_age_days: int, kind: str | None = None,
                          cookie_free: bool = False,
                          banked_age_hours: float | None = None,
                          digest_mode: str = "ranked") -> bool:
    """Resume gate: is this checkpoint this run's banked work?

    B5: resume runs exist to finish banked work — a drifted anchor is still
    the same operation, never a reason to retire hours of banked scraping.
    """
    banked_cf = bool(loaded_sync.get("cookie_free", False))
    if banked_age_hours is None and isinstance(loaded_sync, dict):
        saved_at = loaded_sync.get("saved_at")
        if isinstance(saved_at, (int, float)) and saved_at > 0:
            banked_age_hours = (time.time() - saved_at) / 3600.0

    if banked_age_hours is not None and banked_age_hours > MAX_CHECKPOINT_AGE_HOURS:
        return False

    return (
        isinstance(loaded_sync, dict)
        and loaded_sync.get("version") == 1
        and loaded_sync.get("limit_per_creator") == limit_per_creator
        and (resume or loaded_sync.get("since_timestamp") == since_timestamp)
        # A FRESH run never adopts another kind's checkpoint (P1-6); a resume
        # finishes whatever kind is banked.
        and (resume or kind is None or loaded_sync.get("kind") in (None, kind))
        and (banked_cf == cookie_free)
        # Never mix modes on a fresh run; a resume adopts the banked mode.
        # Checkpoints from before the mode existed are ranked work.
        and (resume or config.normalize_digest_mode(loaded_sync.get("digest_mode"), "ranked") == digest_mode)
        and loaded_sync.get("stage") in RESUMABLE_SYNC_STAGES
        and banked_age_days <= MAX_SYNC_RESUME_AGE_DAYS
    )


def _current_week_stray_keep_ids(week_id: str,
                                 ranked_reels: list[dict[str, Any]]) -> set[str] | None:
    """Id set the current-week stray purge must keep: the new ranked set plus,
    on a same-day re-run, the live digest's ids (B1). None means the live
    digest was unreadable — the caller must skip the purge, not risk it.
    """
    keep_ids = {str(r["id"]) for r in ranked_reels if r.get("id")}
    if _persisted_digest_week() == week_id:
        try:
            _live = json.loads(config.DIGEST_BATCH_FILE.read_text(encoding="utf-8")).get("items") or []
            keep_ids |= {str(i.get("id")) for i in _live if isinstance(i, dict) and i.get("id")}
        except Exception:
            logger.warning("Live digest unreadable; skipping current-week stray purge.")
            return None
    return keep_ids


def _verify_digest_r2_keys(ranked_reels: list[dict[str, Any]]) -> list[str]:
    """HEAD every digest reel's R2 key; return ids missing remotely.

    Rec #3: post-publish integrity — a digest referencing deleted keys must
    never deploy. Skipped when R2 is unconfigured. Never raises.
    """
    try:
        s3 = storage_r2.get_s3_client()
    except Exception:
        return []
    if s3 is None or not config.R2_PUBLIC_DOMAIN:
        return []
    prefix = config.R2_PUBLIC_DOMAIN.rstrip("/") + "/"
    targets: list[tuple[str, str]] = []
    for r in ranked_reels:
        rid = str(r.get("id") or "")
        url = str(r.get("r2_url") or r.get("video_url") or "")
        if rid and url.startswith(prefix):
            targets.append((rid, url[len(prefix):]))

    def _head(item: tuple[str, str]) -> str | None:
        rid, key = item
        try:
            s3.head_object(Bucket=config.R2_BUCKET_NAME, Key=key)
            return None
        except Exception as exc:
            # P1-5: only a definite 404 proves absence; throttling/5xx/DNS
            # must not drop reels from a healthy digest.
            code = str(((getattr(exc, "response", None) or {}).get("Error") or {}).get("Code", ""))
            return rid if code in ("404", "NoSuchKey", "NotFound") else None

    missing: list[str] = []
    try:
        with ThreadPoolExecutor(max_workers=8) as executor:
            for rid in executor.map(_head, targets):
                if rid:
                    missing.append(rid)
    except Exception as exc:
        logger.warning("R2 key verification interrupted: %s", exc)
    return missing


def _publish_manifest_to_r2() -> str | None:
    """Publish site/data.json to R2 (the app's primary manifest host).

    Gated like a deploy: needs >= MIN_DEPLOY_ITEMS items and, after a HEAD
    check of every referenced R2 video, >= MIN_DEPLOY_ITEMS definitely-present
    ones. Records data/deployed_week.json once the manifest is live. Returns
    the public URL, or None when skipped/failed. Never raises.
    """
    if getattr(config, "DIRECT_STREAM_MODE", False):
        return None
    try:
        manifest_path = config.SITE_DIR / "data.json"
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
        items = payload.get("items") if isinstance(payload, dict) else None
        items = [i for i in (items or []) if isinstance(i, dict)]
        floor = _min_deploy_items(config.digest_mode_of(payload))
        if len(items) < floor:
            logger.error(
                "Manifest has %d items (minimum %d); not publishing to R2.",
                len(items), floor,
            )
            return None
        missing = _verify_digest_r2_keys(items)
        if missing and len(items) - len(missing) < floor:
            logger.error(
                "%d of %d reels missing from R2; not publishing manifest over the previous week.",
                len(missing), len(items),
            )
            return None
        url = storage_r2.upload_manifest_to_r2(manifest_path)
        if url:
            import atomic_io
            atomic_io.durable_write_json(
                config.DATA_DIR / "deployed_week.json",
                {"run_date": str(payload.get("run_date") or "")},
            )
        return url
    except Exception as exc:
        logger.warning("R2 manifest publication failed: %s", exc)
        return None


def _publish_digest() -> bool:
    """Publish the compiled site: R2 manifest first (app), GitHub Pages second.

    Returns True when the app is served (R2 live or Pages deployed). A Pages
    failure alone is a warning, never an abort.
    """
    if getattr(config, "DIRECT_STREAM_MODE", False):
        return site_builder.deploy_to_gh_pages()

    r2_url = _publish_manifest_to_r2()
    pages_ok = site_builder.deploy_to_gh_pages()
    if not pages_ok and r2_url:
        logger.warning(
            "GitHub Pages deploy failed, but the manifest is live on R2 (%s). "
            "The app continues normally; Pages is the secondary web mirror.",
            r2_url,
        )
    return pages_ok or bool(r2_url)


def _purge_current_week_stray_r2_keys(week_id: str, ranked_ids: set[str]) -> list[str]:
    """Delete current-week R2 keys not referenced by the final ranked list.

    Scoped strictly to ``videos/<week_id>/``: a key is kept when its reel-id
    suffix (``_<reel_id>.mp4``) matches the final ranked set — the same
    suffix-match style as ``storage_r2.purge_unreferenced_r2_videos``. This
    reclaims partial/interrupted-run uploads (strays) BEFORE the upload phase
    so they never linger as orphans. Must run BEFORE ``save_digest_batch``
    (no digest references the new week yet, so the generic orphan purger
    cannot see these keys). Returns the purged key list.
    """
    prefix = f"videos/{week_id}/"
    try:
        existing = storage_r2.get_existing_r2_keys(prefix)
    except Exception as exc:
        logger.warning("Stray-key listing failed for %s: %s", prefix, exc)
        return []
    strays = []
    try:
        from urllib.parse import quote as _quote, unquote as _unquote
    except Exception:
        _quote = _unquote = None  # type: ignore[assignment]
    for k in (existing or set()):
        if not (k.startswith(prefix) and k.endswith(".mp4")):
            continue
        try:
            decoded = _unquote(k) if _unquote else k
        except Exception:
            decoded = k
        keep = False
        for rid in ranked_ids:
            if k.endswith(f"_{rid}.mp4") or decoded.endswith(f"_{rid}.mp4"):
                keep = True
                break
            if _quote:
                try:
                    if k.endswith(f"_{_quote(str(rid), safe='')}.mp4"):
                        keep = True
                        break
                except Exception:
                    pass
        if not keep:
            strays.append(k)
    if not strays:
        return []
    s3 = storage_r2.get_s3_client()
    if s3 is None:
        logger.info("R2 credentials not active; skipping current-week stray purge.")
        return []
    purged: list[str] = []
    try:
        for i in range(0, len(strays), 1000):
            chunk = strays[i:i + 1000]
            logger.info("Deleting %d stray current-week R2 object(s) under %s...", len(chunk), prefix)
            resp = s3.delete_objects(
                Bucket=config.R2_BUCKET_NAME,
                Delete={"Objects": [{"Key": k} for k in chunk], "Quiet": False},
            )
            for err in resp.get("Errors") or []:
                logger.error("Failed deleting stray %s: %s", err.get("Key"), err.get("Message"))
            purged.extend([d.get("Key", "") for d in resp.get("Deleted") or []])
    except Exception as exc:
        logger.warning("Error during current-week stray purge: %s", exc)
    if purged:
        logger.info("Purged %d stray current-week object(s) from Cloudflare R2.", len(purged))
    return purged


# Sync progress stages that may be resumed. The load gate and the reuse gate
# below must agree: "publishing" still carries the ranked list, so a
# mid-publish crash resumes at downloads instead of re-extracting.
RESUMABLE_SYNC_STAGES = ("extracting", "enriched", "ranked", "publishing", "cooling_down", "shortfall_paused")
# Stages whose banked ranked list can be reused directly, skipping extraction.
RANKED_SYNC_STAGES = ("ranked", "publishing")

# A banked ranked list older than this must never be republished as a new week.
MAX_SYNC_RESUME_AGE_DAYS = 3


# Cross-week dedup ledger: reel IDs published in the last 30 days are
# filtered from future digests, so a reel that misses one week's cut cannot
# resurface the next week and break the "finite briefing" promise.
SEEN_IDS_FILE = config.DATA_DIR / "seen_reel_ids.json"
SEEN_IDS_RETENTION_DAYS = 30


def _load_seen_reel_ids() -> dict[str, float]:
    """Reel id -> first-seen unix timestamp (pruned to retention on load)."""
    try:
        raw = json.loads(SEEN_IDS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}
    cutoff = time.time() - SEEN_IDS_RETENTION_DAYS * 86400
    return {rid: ts for rid, ts in raw.items() if isinstance(ts, (int, float)) and ts >= cutoff}


def _record_seen_reel_ids(reels: list[dict[str, Any]]) -> int:
    """Add published reel IDs to the ledger (atomic write). Returns new count."""
    seen = _load_seen_reel_ids()
    now = time.time()
    added = 0
    for r in reels:
        rid = str(r.get("id") or "")
        if rid and rid not in seen:
            seen[rid] = now
            added += 1
    try:
        import atomic_io
        atomic_io.durable_write_json(SEEN_IDS_FILE, seen)
    except Exception as exc:
        logger.warning("Seen-id ledger write failed (%d ids not recorded): %s", added, exc)
    return added


def _filter_seen_reel_ids(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop candidates published in a recent digest. Never drops everything:
    if the filter would empty the pool, it returns the pool unfiltered and
    logs loudly (a torn ledger must not abort a run)."""
    if not candidates:
        return candidates
    seen = _load_seen_reel_ids()
    if not seen:
        return candidates
    fresh = [c for c in candidates if str(c.get("id") or "") not in seen]
    dropped = len(candidates) - len(fresh)
    if dropped:
        logger.info("Cross-week dedup: filtered %d recently-published reels.", dropped)
    if not fresh:
        logger.warning("Cross-week dedup would drop all %d candidates; keeping pool unfiltered.",
                       len(candidates))
        return candidates
    return fresh


# Upload outbox: reels downloaded locally but never uploaded (network gap,
# R2 outage). Written at publish time, consumed by --reconcile. Survives
# the run, unlike in-memory retries — tonight's 21 would have been a
# 5-minute reconcile instead of surgery.
def _outbox_path(week_id: str) -> Path:
    return config.DATA_DIR / f"upload_outbox_{week_id}.json"


def _write_upload_outbox(week_id: str, reels: list[dict[str, Any]],
                         local_paths: dict[str, str]) -> None:
    """Persist upload-failed reels + their local file paths (atomic)."""
    import atomic_io
    payload = {
        "version": 1,
        "week_id": week_id,
        "written_at": datetime.now(timezone.utc).isoformat(),
        "reels": reels,
        "local_paths": {rid: p for rid, p in local_paths.items()
                        if any(r.get("id") == rid for r in reels)},
    }
    atomic_io.durable_write_json(_outbox_path(week_id), payload)
    logger.info("Upload outbox: parked %d reels for --reconcile.", len(reels))


def _read_upload_outbox(week_id: str) -> dict[str, Any] | None:
    try:
        data = json.loads(_outbox_path(week_id).read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("reels"), list):
        return None
    return data


def run_reconcile(week_id: str | None = None, deploy: bool = False) -> int:
    """Finish a previous week's parked uploads without touching Instagram.

    Uploads outbox reels to R2, merges them into the live digest, rebuilds
    the site, and optionally deploys. Zero Meta access: safe on any network.
    Returns 0 on success, 1 when nothing was pending, 2 on partial failure.
    """
    try:
        with _pipeline_file_lock():
            return _run_reconcile(week_id, deploy)
    except PipelineBusy as exc:
        logger.error("%s; refusing to start.", exc)
        return 3


def _run_reconcile(week_id: str | None = None, deploy: bool = False) -> int:
    if getattr(config, "DIRECT_STREAM_MODE", False):
        check_week = week_id
        if not check_week:
            try:
                digest = json.loads(config.DIGEST_BATCH_FILE.read_text(encoding="utf-8"))
                check_week = digest.get("run_date") or ""
            except Exception:
                check_week = ""
        if check_week:
            box = _read_upload_outbox(check_week)
            stranded = [r for r in (box.get("reels") or []) if isinstance(r, dict) and r.get("id")] if box else []
            if stranded:
                logger.warning(
                    "Direct mode: %d legacy-parked reels stranded in upload outbox for week %s. "
                    "Reconcile cannot run in direct stream mode; switch to legacy mode to reconcile.",
                    len(stranded),
                    check_week,
                )
                return 1
        else:
            # AUDIT-057: Digest unreadable; scan for any stranded upload_outbox_*.json
            for box_path in sorted(config.DATA_DIR.glob("upload_outbox_*.json")):
                try:
                    box_data = json.loads(box_path.read_text(encoding="utf-8"))
                    stranded = [r for r in (box_data.get("reels") or []) if isinstance(r, dict) and r.get("id")]
                    if stranded:
                        logger.warning(
                            "Direct mode: %d legacy-parked reels stranded in upload outbox %s. "
                            "Reconcile cannot run in direct stream mode; switch to legacy mode to reconcile.",
                            len(stranded),
                            box_path.name,
                        )
                        return 1
                except Exception:
                    pass
        logger.info("Direct stream mode active: reconcile not required (R2 is bypassed).")
        return 0

    if week_id is None:
        try:
            digest = json.loads(config.DIGEST_BATCH_FILE.read_text(encoding="utf-8"))
            week_id = digest.get("run_date") or ""
        except Exception:
            week_id = ""
    if not week_id:
        logger.error("No week given and no live digest to infer it from.")
        return 1
    box = _read_upload_outbox(week_id)
    if not box or not box.get("reels"):
        logger.info("Upload outbox for %s is empty; nothing to reconcile.", week_id)
        return 1
    reels = [r for r in box["reels"] if isinstance(r, dict) and r.get("id")]

    paths = {rid: Path(p) for rid, p in (box.get("local_paths") or {}).items()}
    # P2-16: check the live week BEFORE burning upload bandwidth — a
    # cross-week outbox must refuse fast, not after a 4-worker upload loop.
    try:
        _live = json.loads(config.DIGEST_BATCH_FILE.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.error("Reconcile cannot read live digest: %s", exc)
        return 2
    if (_live.get("run_date") or "") != week_id:
        logger.error("Live digest is week %s, outbox is %s; refusing to merge across weeks.",
                     _live.get("run_date"), week_id)
        return 2
    logger.info("Reconciling %d parked uploads for week %s...", len(reels), week_id)

    existing_keys = storage_r2.get_existing_r2_keys(f"videos/{week_id}/")
    uploaded: dict[str, str] = {}

    def _up(reel: dict[str, Any]) -> tuple[str, str]:
        rid = str(reel["id"])
        local = paths.get(rid)
        if not local or not local.exists():
            week_dir = config.VIDEOS_DIR / week_id
            cands = list(week_dir.glob(f"*_{rid}.mp4"))
            local = cands[0] if cands else None
        if not local or not local.exists():
            logger.warning("Outbox reel %s has no local file; skipping.", rid)
            return rid, ""
        url = storage_r2.upload_reel_to_r2(local, week_id=week_id,
                                           key_name=local.name,
                                           existing_keys=existing_keys)
        return rid, url

    if config.R2_ACCOUNT_ID and config.R2_PUBLIC_DOMAIN:
        reconcile_bytes = 0
        for r in reels:
            rid = str(r.get("id") or "")
            local = paths.get(rid)
            try:
                if local and local.exists():
                    reconcile_bytes += local.stat().st_size
            except OSError:
                pass
        if reconcile_bytes and not storage_r2.check_preflight_quota(estimated_new_bytes=reconcile_bytes):
            logger.error("Reconcile aborted: batch would breach the R2 safety quota.")
            return 1

    with ThreadPoolExecutor(max_workers=4) as executor:
        futs = {executor.submit(_up, r): str(r["id"]) for r in reels}
        for f in as_completed(futs):
            try:
                rid, url = f.result()
                if url:
                    uploaded[rid] = url
            except Exception as exc:
                logger.warning("Reconcile upload error for %s: %s", futs[f], exc)

    failed = [r for r in reels if str(r["id"]) not in uploaded]
    if failed:
        logger.error("Reconcile: %d/%d uploads still failing; outbox kept for retry.",
                     len(failed), len(reels))
        try:
            _write_upload_outbox(week_id, failed,
                                 {rid: str(paths[rid]) for rid in [str(r["id"]) for r in failed]
                                  if rid in paths})
        except Exception:
            pass
        return 2

    # Live week was already verified before uploading; the outbox is kept
    # until after the merged digest is saved below.
    try:
        digest = json.loads(config.DIGEST_BATCH_FILE.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.error("Reconcile uploaded %d reels but cannot read live digest: %s",
                     len(uploaded), exc)
        return 2
    items = digest.get("items", [])
    live_ids = {it.get("id") for it in items}
    merged = 0
    for reel in reels:
        rid = str(reel["id"])
        if rid in live_ids:
            continue
        uploaded_url = uploaded[rid]
        try:
            true_rank = int(uploaded_url.rsplit("/", 1)[-1].split("_", 1)[0])
        except (ValueError, IndexError):
            true_rank = int(reel.get("rank") or 0) or None
        if not true_rank:
            logger.warning("Reconcile: no original rank for %s; keeping upload order.", rid)
            true_rank = max([int(i.get("rank") or 0) for i in items] + [len(items)]) + 1
        reel["r2_url"] = reel["video_url"] = uploaded_url
        reel["rank"] = true_rank
        reel["rank_display"] = f"#{true_rank:02d}"
        items.append(reel)
        merged += 1
    items.sort(key=lambda it: int(it.get("rank") or 0))
    try:
        _record_seen_reel_ids([r for r in reels if str(r["id"]) in uploaded])
    except Exception:
        pass
    live_mode = config.digest_mode_of(digest)
    mode_extra = {"mode": "all"} if live_mode == "all" else None
    ranker.save_digest_batch(items, run_date=week_id, extra_manifest=mode_extra)
    try:
        _outbox_path(week_id).unlink(missing_ok=True)
    except OSError:
        pass
    logger.info("Reconcile: merged %d reels; digest now %d items.", merged, len(items))
    url_map = {it["id"]: (it.get("r2_url") or it.get("video_url"))
               for it in items if it.get("id")}
    site_builder.build_site(digest_data={"run_date": week_id, "items": items, **(mode_extra or {})},
                            r2_uploaded_urls=url_map)
    if deploy:
        reconcile_floor = _min_deploy_items(live_mode)
        if len(items) < reconcile_floor:
            logger.error("Reconciled digest has %d items (< %d); refusing to deploy.",
                         len(items), reconcile_floor)
            return 2
        if not _publish_digest():
            _alert_sync_abort("deploy failed", "reconcile: R2 manifest and gh-pages push both failed")
            return 2
    # Reconcile uploads media but never scrapes: kind="weekly" would move the
    # next weekly's anchor here and shrink its window to "since the reconcile".
    save_last_run_info(week_id, kind="ad-hoc")
    return 0


class PipelineBusy(RuntimeError):
    """Another sync/expand holds data/.pipeline.lock."""


def _retire_sync_file(path: Path, why: str) -> None:
    """Move a checkpoint out of the sync_progress_*.json namespace so neither
    this pipeline nor resume_pending.sh can pick it up again. Bytes are kept
    (forensics); only the name changes, so the glob no longer matches."""
    try:
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        path.rename(path.with_name(f"{path.name}.retired-{ts}"))
        logger.info("Retired sync progress %s (%s).", path.name, why)
    except OSError as exc:
        logger.warning("Could not retire %s: %s", path, exc)

# Low-profile pacing (Instagram automation warning): slower than a human
# speed-reader, with periodic long breaks. Costs roughly an extra hour per
# weekly run at ~65 creators — meant for overnight runs. Download workers stay
# parallel (media CDN, low detection surface).
CREATOR_PAUSE = (7.0, 1.8, 3.0)  # mu, sigma, floor seconds between creators
CREATOR_BREAK_EVERY = 10  # creators visited between long breaks
CREATOR_BREAK_SECS = (180.0, 420.0)  # uniform range for long breaks
ENRICH_WORKERS = 1  # serial enrichment: no concurrent page loads
ENRICH_PAUSE = (5.0, 1.5, 2.5)  # mu, sigma, floor seconds per item
_BASE_PAUSES = (CREATOR_PAUSE, ENRICH_PAUSE)


def _apply_trust_warming_pacing() -> None:
    """Idempotent: CLI and dashboard entry points both call this."""
    global CREATOR_PAUSE, ENRICH_PAUSE
    k = 2 if _trust_warming_active() else 1
    CREATOR_PAUSE = tuple(v * k for v in _BASE_PAUSES[0])
    ENRICH_PAUSE = tuple(v * k for v in _BASE_PAUSES[1])


# Rate-limit backoff: minutes to sleep between retries of one creator before
# giving up (20+40+80 ≈ 140 min max per block; login redirects never sleep).
RATE_LIMIT_WAITS_MIN = (20, 40, 80)
# Single retry wait for feed-discovery rate limits (login deaths abort at once).
FEED_RETRY_WAIT_MIN = 20


def _alert_sync_abort(reason: str, detail: str) -> None:
    """Email the owner when a sync aborts without producing a digest (exit 2).

    Alert delivery itself must never break the abort path, hence the guard.
    """
    try:
        import notifier
        if notifier.email_suppressed():
            logger.info("Skipping abort alert email (SKIP_EMAIL / --skip-email active): %s — %s", reason, detail)
            return
        notifier.send_failure_alert_email(context=f"Sync aborted: {reason} — {detail}", exit_code=2)
    except Exception as alert_err:
        logger.warning("Failed to send abort alert email: %s", alert_err)


def _ensure_valid_session(session) -> bool:
    """Probe the session; on failure refresh Chrome cookies once and retry.

    Stale files self-heal with no human involved. A dead login stays dead
    (return False) so the caller aborts with an alert instead of retrying
    forever. Never raises.
    """
    try:
        if session.validate():
            return True
    except Exception as exc:
        logger.warning("Session validation error: %s", exc)
    logger.warning("Session invalid; refreshing Chrome cookies and retrying once...")
    try:
        import cookie_exporter
        cookie_exporter.export_instagram_cookies()
    except Exception as direct_exc:
        # .venv lacks dbus/cryptography while system python has both:
        # retry via system interpreter instead of failing the night run.
        # Only for missing-module failures — a real export crash stays fatal
        # so tests/behaviour for broken helpers are unchanged.
        if not isinstance(direct_exc, (ModuleNotFoundError, ImportError)) \
                and "No module named" not in str(direct_exc):
            logger.warning("Cookie refresh failed: %s", direct_exc)
            return False
        logger.warning("Direct cookie refresh failed (%s); retrying via system python...", direct_exc)
        try:
            import subprocess
            from pathlib import Path as _Path
            try:
                from extractor import _cookie_python as _cookie_py
                _py = _cookie_py()
            except Exception:
                import sys as _sys
                _py = "/usr/bin/python3" if os.path.exists("/usr/bin/python3") else _sys.executable
            _exporter = _Path(__file__).parent / "cookie_exporter.py"
            subprocess.run([_py, str(_exporter)], check=False,
                           capture_output=True, timeout=30)
        except Exception as exc:
            logger.warning("Cookie refresh failed: %s", exc)
            return False
    for op in ("close", "start"):
        try:
            getattr(session, op)()
        except Exception as exc:
            logger.warning("Session %s during refresh retry failed: %s", op, exc)
            return False
    try:
        return bool(session.validate())
    except Exception as exc:
        logger.warning("Session re-validation error: %s", exc)
        return False


def _probe_session_once() -> bool:
    """Step-0 gate: validate the login, then ALWAYS close the probe session.

    A live Playwright sync session parks a running asyncio loop in this
    thread; extraction opens its own session later in the same thread, and
    any second start() while the probe is open dies with "Sync API inside
    the asyncio loop". Never raises.
    """
    probe = extractor.InstagramSession()
    try:
        return _ensure_valid_session(probe)
    finally:
        try:
            probe.close()
        except Exception:
            pass


def _trust_warming_active() -> bool:
    """True when pacing should be slowed for a young/low-trust account.

    Explicit TRUST_WARMING=1/0 forces on/off. Otherwise auto: on while the
    account is < 14 days past its first recorded follow burst
    (data/follow_progress.json started_at).
    """
    flag = (config.TRUST_WARMING or "").strip().lower()
    if flag in ("1", "true", "yes", "on"):
        return True
    if flag in ("0", "false", "no", "off"):
        return False
    try:
        prog = json.loads((config.DATA_DIR / "follow_progress.json").read_text(encoding="utf-8"))
        started = prog.get("started_at") or ""
        age_days = (datetime.now(timezone.utc) - datetime.fromisoformat(started)).days
        return age_days < 14
    except Exception:
        return False


def _check_follow_cooldown(force: bool = False) -> bool:
    """Refuse scrape starts inside the post-mass-follow cooldown window.

    A follow-then-scrape burst on a fresh account is the highest-risk
    pattern for a checkpoint challenge. Returns True when the run may
    proceed. Pass force=True (--force) to override explicitly.
    """
    window_h = config.FOLLOW_COOLDOWN_HOURS
    if window_h <= 0 or force:
        return True
    try:
        prog = json.loads((config.DATA_DIR / "follow_progress.json").read_text(encoding="utf-8"))
    except Exception:
        return True
    done = prog.get("done") or []
    started = prog.get("started_at") or ""
    try:
        started_dt = datetime.fromisoformat(started)
    except Exception:
        return True
    age_h = (datetime.now(timezone.utc) - started_dt).total_seconds() / 3600.0
    if len(done) >= config.FOLLOW_BURST_THRESHOLD and age_h < window_h:
        logger.error(
            "Follow cooldown: %d follows %.1fh ago (< %.0fh window). "
            "Refusing scrape to protect the new account; re-run with --force to override.",
            len(done), age_h, window_h,
        )
        return False
    return True


def run_full_sync(
    dry_run: bool = False,
    deploy: bool = False,
    days_back: int = 7,
    limit_per_creator: int = 15,
    since_timestamp: int | None = None,
    resume: bool = False,
    kind: str | None = None,
    cookie_free: bool = False,
    force: bool = False,
    skip_email: bool = False,
    digest_mode: str | None = None,
) -> int:
    """Execute complete end-to-end extraction, ranking, upload, and deployment pipeline."""
    try:
        with _pipeline_file_lock():
            return _run_full_sync(dry_run, deploy, days_back, limit_per_creator, since_timestamp, resume, kind, cookie_free=cookie_free, force=force, skip_email=skip_email, digest_mode=digest_mode)
    except PipelineBusy as exc:
        logger.error("%s; refusing to start.", exc)
        return 3


def _run_full_sync(
    dry_run: bool = False,
    deploy: bool = False,
    days_back: int = 7,
    limit_per_creator: int = 15,
    since_timestamp: int | None = None,
    resume: bool = False,
    kind: str | None = None,
    cookie_free: bool = False,
    force: bool = False,
    skip_email: bool = False,
    digest_mode: str | None = None,
) -> int:
    """Execute complete end-to-end extraction, ranking, upload, and deployment pipeline."""
    week_id = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    run_started_ts = time.time()
    digest_mode = config.normalize_digest_mode(digest_mode or config.DIGEST_MODE, "all")
    if skip_email or dry_run:
        os.environ["SKIP_EMAIL"] = "1"
        setattr(config, "SKIP_EMAIL", True)
    if since_timestamp is not None:
        logger.info("Starting Instagram Digest ad-hoc sync for week %s (since_ts=%d, days_back=%d, dry_run=%s, cookie_free=%s, mode=%s)...",
                    week_id, since_timestamp, days_back, dry_run, cookie_free, digest_mode)
    else:
        logger.info("Starting Instagram Digest weekly sync for week %s (days_back=%d, dry_run=%s, cookie_free=%s, mode=%s)...",
                    week_id, days_back, dry_run, cookie_free, digest_mode)

    # 0. Session pre-check FIRST (before the multi-hour agy + scrape work):
    # a dead login must abort in seconds, not after burning a full run.
    # Skipped on dry runs (no network phase to protect), on --resume
    # (banked work must always be allowed to complete; the resume path
    # revalidates before its own network phase), and on cookie-free runs
    # (anonymous scraping never requires an active login).
    if not dry_run and not resume and not cookie_free:
        session_ok = _probe_session_once()
        if not session_ok:
            # Rec #4: fast fail with an actionable alert — the exact 5-minute
            # chore, not a vague failure. Plus the desktop popup.
            _alert_sync_abort(
                "Instagram session expired",
                "open Chrome, log in at instagram.com, leave it open, then run "
                "python3 cookie_exporter.py (or press Refresh cookies on the "
                "dashboard) and re-run the sync")
            try:
                local_server.raise_cookie_attention(
                    pipeline="weekly-sync",
                    reason="Session validation failed; press refresh to verify the login",
                )
            except Exception as popup_err:
                logger.warning("Failed raising cookie attention popup: %s", popup_err)
            return 2

    # 1. R2 connectivity check (read-only). Owner-mandated order defers EVERY
    # R2 mutation until the full digest is prepared locally (Phase 5C+); the
    # rolling purges run post-publish instead of here, so a shortfall abort
    # returns without touching R2 at all.
    if not dry_run and config.R2_ACCOUNT_ID and not getattr(config, "DIRECT_STREAM_MODE", False):
        usage_bytes, _ = storage_r2.get_bucket_storage_usage()
        if usage_bytes < 0:
            logger.error("CRITICAL: cannot verify R2 usage (outage?); refusing to start sync.")
            return 1

    # 2. Load tracked and curated creators
    sources = extractor.load_sources()
    active_sources = [s for s in sources if s.get("enabled", True)]
    logger.info("Processing %d active creators from sources.json.", len(active_sources))

    if not active_sources:
        logger.warning("No active sources found. Add creators to sources.json or run --sync-following.")
        return 1

    # 3. Extract candidate reels across active creators (balanced across categories)
    candidates: list[dict[str, Any]] = []

    # Organize creators by category for balanced round-robin discovery
    by_cat: dict[str, list[dict[str, Any]]] = {}
    for src in active_sources:
        cat = src.get("category", "entertainment")
        by_cat.setdefault(cat, []).append(src)

    ordered_sources: list[dict[str, Any]] = []
    cats = ["entertainment", "finance", "ai_tech", "niche", "health", "food"]
    # Never silently drop sources whose category is outside the canonical 6
    # (legacy aliases, dashboard typos) — interleave them last instead.
    cats += sorted(c for c in by_cat if c not in cats)
    max_len = max((len(by_cat.get(c, [])) for c in cats), default=0)
    for i in range(max_len):
        for c in cats:
            if i < len(by_cat.get(c, [])):
                ordered_sources.append(by_cat[c][i])

    # --- Staged resume for weekly sync (skipped on dry runs) ---
    # Progress means "work banked but not yet in the digest". Resume only when
    # the run parameters match (same anchor window + per-creator limit) so a
    # retry continues the same operation instead of mixing windows. Aborts
    # never delete banked work; only a completed digest (or a hopeless
    # viability verdict) clears it.
    sync_checkpoint = config.DATA_DIR / f"sync_progress_{week_id}.json"
    sync_read_path = sync_checkpoint
    if not dry_run and not sync_read_path.exists():
        older_sync = sorted(config.DATA_DIR.glob("sync_progress_*.json"))
        if older_sync:
            logger.info(
                "No sync progress for week %s; resuming from %s.",
                week_id, older_sync[-1].name,
            )
            sync_read_path = older_sync[-1]
    sync_progress: dict[str, Any] | None = None
    if not dry_run and sync_read_path.exists():
        try:
            loaded_sync = json.loads(sync_read_path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("Ignoring unreadable sync progress: %s", exc)
            _quarantine_corrupt(sync_read_path, exc)
            _retire_sync_file(sync_read_path, "unreadable")
        else:
            banked_week = str(loaded_sync.get("week_id") or "") if isinstance(loaded_sync, dict) else ""
            try:
                banked_age_days = (
                    datetime.now(timezone.utc)
                    - datetime.strptime(banked_week, "%Y-%m-%d").replace(tzinfo=timezone.utc)
                ).days
            except ValueError:
                banked_age_days = 10**6

            saved_at = loaded_sync.get("saved_at") if isinstance(loaded_sync, dict) else None
            if isinstance(saved_at, (int, float)) and saved_at > 0:
                banked_age_hours = (time.time() - saved_at) / 3600.0
            else:
                try:
                    banked_age_hours = (time.time() - sync_read_path.stat().st_mtime) / 3600.0
                except OSError:
                    banked_age_hours = 10**6

            if _sync_progress_usable(loaded_sync, limit_per_creator, since_timestamp,
                                       resume, banked_age_days, kind=kind,
                                       cookie_free=cookie_free,
                                       banked_age_hours=banked_age_hours,
                                       digest_mode=digest_mode):
                sync_progress = loaded_sync
                kind = loaded_sync.get("kind") or kind
                banked_mode = config.normalize_digest_mode(loaded_sync.get("digest_mode"), "ranked")
                if banked_mode != digest_mode:
                    logger.warning("Resume adopts the banked digest mode %r (requested %r).",
                                   banked_mode, digest_mode)
                    digest_mode = banked_mode
                # P2-17: a resume keeps the ORIGINAL run start as the weekly
                # anchor — reels posted mid-run must not fall between runs.
                _banked_start = loaded_sync.get("run_started_ts")
                if isinstance(_banked_start, (int, float)) and _banked_start > 0:
                    run_started_ts = float(_banked_start)
                # Week-drift (same class as the run_expand fix): resumed work
                # keeps the week it started in — its local files, uploaded URLs
                # and R2 keys all live under that week_id. Adopt it, or the JIT
                # purge deletes the banked keys as "previous weeks".
                if banked_week and banked_week != week_id:
                    logger.info("Resuming across midnight: keeping banked week %s (not %s).",
                                banked_week, week_id)
                    week_id = banked_week
                    sync_checkpoint = config.DATA_DIR / f"sync_progress_{week_id}.json"
                if loaded_sync.get("days_back") != days_back:
                    logger.info(
                        "Sync progress window drifted (banked days_back=%s, now %d); resuming anyway.",
                        loaded_sync.get("days_back"), days_back,
                    )
            else:
                logger.warning(
                    "Ignoring sync progress %s (parameters changed, mode mismatch, or banked work is stale: %.1f hours old > %.1fh TTL); retiring it.",
                    sync_read_path.name, banked_age_hours, MAX_CHECKPOINT_AGE_HOURS,
                )
                _retire_sync_file(sync_read_path, "parameters changed, mode mismatch, or stale")
    if resume and not dry_run and sync_progress is None:
        # P1-6: --resume finishes banked work; it must never become an
        # unplanned full scrape (it already skipped the probe and cooldown).
        # --force explicitly opts into a fresh start instead (mode switches,
        # stale checkpoints). Without it, refuse loudly so a mode switch can
        # never silently mix half cookie / half anonymous work.
        explicit_refusal = False
        if sync_read_path.exists():
            try:
                _banked_raw = json.loads(sync_read_path.read_text(encoding="utf-8"))
                explicit_refusal = isinstance(_banked_raw, dict) and bool(_banked_raw.get("cookie_free", False)) != bool(cookie_free)
            except Exception:
                explicit_refusal = False
        if explicit_refusal and not force:
            logger.error(
                "Checkpoint mode mismatch: banked cookie_free=%s but active invocation is cookie_free=%s. "
                "Refusing to mix modes. Re-run with --force for a fresh start, or resume in the banked mode.",
                (not cookie_free), cookie_free,
            )
            _alert_sync_abort("checkpoint mode mismatch",
                              f"banked cookie_free={not cookie_free} vs active cookie_free={cookie_free}; refusing to mix")
            return 2
        logger.warning("--resume: no usable banked sync work; not starting a fresh sync.")
        return 0
    all_mode = digest_mode == "all"
    # Rec #5: fresh gate per run — the dashboard server lives for days.
    try:
        extractor.reset_gate()
    except Exception:
        pass
    if not dry_run:
        for stale_sync in config.DATA_DIR.glob("sync_progress_*.json"):
            if stale_sync != sync_checkpoint and stale_sync != sync_read_path:
                try:
                    stale_sync.unlink()
                except OSError:
                    pass

    def _write_sync_progress(stage: str, extra: dict[str, Any] | None = None) -> None:
        if dry_run:
            return
        payload = {
            "version": 1, "week_id": week_id,
            "days_back": days_back, "limit_per_creator": limit_per_creator,
            "since_timestamp": since_timestamp, "stage": stage, "kind": kind,
            "cookie_free": cookie_free, "digest_mode": digest_mode,
            # P2-17: anchor resumes to the ORIGINAL run start, not the resume
            # moment — reels posted mid-run must not fall between two runs.
            "run_started_ts": run_started_ts,
            "saved_at": time.time(),
            "saved_at_utc": datetime.now(timezone.utc).isoformat(),
        }
        if extra:
            payload.update(extra)
        try:
            import atomic_io
            atomic_io.durable_write_json(sync_checkpoint, payload)
        except Exception as io_err:
            logger.warning("Failed writing sync progress: %s", io_err)

    # AI Recommendation Engine: discover or reload similar creators for Tier 2
    import recommendations
    recommended_creators: list[dict[str, Any]] = []
    if sync_progress and sync_progress.get("recommended_creators"):
        recommended_creators = sync_progress["recommended_creators"]
        logger.info("Reusing %d frozen recommended creators from sync checkpoint.", len(recommended_creators))
    elif not dry_run:
        try:
            logger.info("Discovering AI-recommended creators via agy -p (600s per-category timeout)...")
            recommended_creators = recommendations.refresh_recommendations(timeout_per_category=600)
        except Exception as exc:
            logger.warning("Failed refreshing recommended creators: %s", exc)
            recommended_creators = recommendations.load_recommended_creators()
    else:
        recommended_creators = recommendations.load_recommended_creators()

    # Use-site filter: DNR handles and 5x-ignored creators recorded after the
    # set was written must not enter Tier 2 scraping (or the digest email).
    # Frozen checkpoint sets are left untouched for resume consistency.
    if not (sync_progress and sync_progress.get("recommended_creators")):
        try:
            _tier2_channels = {str(s.get("handle", "")).lower().replace("@", "")
                               for s in active_sources if s.get("handle")}
            recommended_creators = recommendations.finalize_recommendations(
                recommended_creators, _tier2_channels)
        except Exception as exc:
            logger.debug("Recommendation finalize skipped: %s", exc)

    all_sources = list(active_sources)
    existing_handles = {s["handle"].lower().replace("@", "") for s in active_sources if "handle" in s}
    for rec in recommended_creators:
        rh = rec.get("handle", "").lower().replace("@", "")
        if rh and rh not in existing_handles:
            all_sources.append({
                "handle": rh,
                "name": rec.get("name") or rh,
                "category": rec.get("category", "entertainment"),
                "enabled": True,
                "is_recommended": True,
            })

    ranked_reels: list[dict[str, Any]] = []
    resume_ranked: list[dict[str, Any]] | None = None
    is_shortfall_resume = False
    banked_paths_map: dict[str, Path] = {}
    banked_urls_map: dict[str, str] = {}

    banked_ranked = [
        r for r in (sync_progress.get("ranked", []) if sync_progress else [])
        if isinstance(r, dict) and r.get("id")
    ]

    # All mode has no target, so there is no deficit to top up: banked ranked
    # / shortfall_paused work goes straight back to downloads.
    if not all_mode and sync_progress and (
        sync_progress.get("stage") == "shortfall_paused"
        or (
            sync_progress.get("stage") in RANKED_SYNC_STAGES
            and len(banked_ranked) < config.TOP_DIGEST_COUNT
        )
    ):
        if banked_ranked:
            is_shortfall_resume = True
            ranked_reels = banked_ranked
            logger.info(
                "Resuming weekly sync with deficit (%d / %d reels banked). Proceeding directly to Tier 3 feed top-up...",
                len(ranked_reels),
                config.TOP_DIGEST_COUNT,
            )
            for rid, pstr in (sync_progress.get("downloaded_paths") or {}).items():
                p = Path(pstr)
                if p.exists():
                    banked_paths_map[rid] = p
            for rid, url in (sync_progress.get("uploaded_url_map") or {}).items():
                if url:
                    banked_urls_map[rid] = url

    elif sync_progress and (
        sync_progress.get("stage") in RANKED_SYNC_STAGES
        or (all_mode and sync_progress.get("stage") == "shortfall_paused")
    ):
        if banked_ranked:
            resume_ranked = banked_ranked
            logger.info(
                "Resuming weekly sync after ranking: %d reels banked, skipping to downloads.",
                len(resume_ranked),
            )
            # B6: the publishing checkpoint banks these maps on every upload;
            # the full-set path needs them just as much as the shortfall path.
            for rid, pstr in (sync_progress.get("downloaded_paths") or {}).items():
                p = Path(pstr)
                if p.exists():
                    banked_paths_map[rid] = p
            for rid, url in (sync_progress.get("uploaded_url_map") or {}).items():
                if url:
                    banked_urls_map[rid] = url
    if resume_ranked is not None:
        ranked_reels = resume_ranked
    else:
        try:
            session_ctx = extractor.InstagramSession(cookie_free=cookie_free)
        except TypeError:
            session_ctx = extractor.InstagramSession()
        with session_ctx as session:
            # If resuming from shortfall_paused / deficit, skip candidate extraction and ranking completely!
            if is_shortfall_resume:
                deficit = config.TOP_DIGEST_COUNT - len(ranked_reels)
                already_external = sum(1 for r in ranked_reels if r.get("is_external"))
                max_external = int(config.TOP_DIGEST_COUNT * config.MAX_EXTERNAL_SHARE)
                tier3_room = max(0, max_external - already_external)
                # The share cap must never make MIN_DEPLOY_ITEMS unreachable:
                # banked < MIN_DEPLOY_ITEMS - max_external would otherwise
                # re-park shortfall_paused forever.
                floor_room = max(0, MIN_DEPLOY_ITEMS - len(ranked_reels))
                tier3_target = min(deficit, max(tier3_room, floor_room))
                if tier3_target < deficit:
                    logger.info(
                        "Tier 3 share cap on resume: topping up %d of %d deficit "
                        "(%d/%d external slots used).",
                        tier3_target, deficit, already_external, max_external,
                    )
                if cookie_free:
                    logger.info("Cookie-free mode active: skipping Tier 3 feed top-up on shortfall resume.")
                elif deficit > 0 and not dry_run and tier3_target > 0:
                    logger.info("Tier 3 Top-up: discovering up to %d external reels from feed (max %d evaluations)...",
                                tier3_target, config.MAX_FEED_EVALUATIONS)
                    try:
                        existing_ids = {r["id"] for r in ranked_reels} | set(_load_seen_reel_ids())
                        external_reels = []
                        for feed_attempt in (1, 2):
                            try:
                                external_reels = extractor.extract_external_reels_from_feed(
                                    session=session,
                                    target_count=tier3_target,
                                    existing_ids=existing_ids,
                                    active_sources=all_sources,
                                    max_evaluations=config.MAX_FEED_EVALUATIONS,
                                )
                                break
                            except extractor.InstagramBlocked as challenge_err:
                                logger.warning("Instagram challenge during shortfall top-up: %s.", challenge_err)
                                if len(ranked_reels) >= MIN_DEPLOY_ITEMS:
                                    logger.warning(
                                        "Shortfall top-up challenge-gated, but banked %d ranked reels >= MIN_DEPLOY_ITEMS (%d). "
                                        "Proceeding with available ranked reels.",
                                        len(ranked_reels), MIN_DEPLOY_ITEMS
                                    )
                                    session.close()
                                    break
                                logger.error("Keeping banked reels and aborting because ranked count (%d) < MIN_DEPLOY_ITEMS (%d).",
                                             len(ranked_reels), MIN_DEPLOY_ITEMS)
                                _alert_sync_abort("instagram challenge-gated", str(challenge_err))
                                try:
                                    import notifier
                                    notifier.send_cookie_alert_email()
                                except Exception as alert_err:
                                    logger.warning("Failed to send cookie alert email: %s", alert_err)
                                try:
                                    local_server.raise_cookie_attention(
                                        pipeline="weekly-sync",
                                        reason="Instagram challenge gate during shortfall top-up",
                                    )
                                except Exception as popup_err:
                                    logger.warning("Failed raising cookie attention popup: %s", popup_err)
                                session.close()
                                return 2
                            except extractor.CookieExpiredException as exc:
                                if "/accounts/login" in str(exc) or "login_required" in str(exc):
                                    # Mirror the main Tier-3 path: salvage partials, alert loudly.
                                    partial = getattr(exc, "partial", None) or []
                                    salvaged = [r for r in partial if isinstance(r, dict) and r.get("id") not in existing_ids]
                                    if salvaged:
                                        external_reels = salvaged
                                        logger.info("Salvaged %d external finds from interrupted shortfall top-up.", len(salvaged))
                                    try:
                                        import notifier
                                        notifier.send_cookie_alert_email()
                                    except Exception as alert_err:
                                        logger.warning("Failed to send cookie alert email: %s", alert_err)
                                    try:
                                        local_server.raise_cookie_attention(
                                            pipeline="weekly-sync",
                                            reason="Instagram session expired during shortfall top-up",
                                        )
                                    except Exception as popup_err:
                                        logger.warning("Failed raising cookie attention popup: %s", popup_err)
                                    break
                                if feed_attempt == 1:
                                    logger.warning("Rate limit during feed top-up; sleeping %d min...", FEED_RETRY_WAIT_MIN)
                                    time.sleep(FEED_RETRY_WAIT_MIN * 60)
                        if external_reels:
                            # Re-rank combined list so salvaged partials join cleanly.
                            combined = ranked_reels + external_reels
                            for idx, r in enumerate(combined, 1):
                                r["rank"] = idx
                                r["rank_display"] = f"#{idx:02d}"
                            ranked_reels = combined
                    except Exception as topup_err:
                        logger.warning("Error during shortfall top-up: %s", topup_err)
            else:
                # Seed from an aborted run's staged progress: skip creators already
                # visited and reuse banked candidates/enrichment.
                done_map: dict[str, bool] = {}
                banked_enriched: dict[str, dict[str, Any]] = {}
                banked_shortlist: list[dict[str, Any]] | None = None
                extraction_complete = False
                if sync_progress and sync_progress.get("stage") in ("extracting", "enriched", "cooling_down"):
                    banked_cands = [
                        r for r in sync_progress.get("candidates", [])
                        if isinstance(r, dict) and r.get("id")
                    ]
                    if banked_cands and not candidates:
                        candidates = banked_cands
                    done_map = {
                        str(h): bool(e) for h, e in (sync_progress.get("done") or {}).items()
                    }
                    banked_enriched = {
                        r["id"]: r for r in sync_progress.get("enriched", [])
                        if isinstance(r, dict) and r.get("id")
                    }
                    stored_shortlist = [
                        r for r in sync_progress.get("shortlist", [])
                        if isinstance(r, dict) and r.get("id")
                    ]
                    banked_shortlist = stored_shortlist or None
                    extraction_complete = sync_progress.get("stage") == "enriched" or bool(
                        sync_progress.get("extraction_complete")
                    )
                    if done_map or banked_cands:
                        logger.info(
                            "Seeded %d candidates (%d creators visited) from sync progress.",
                            len(candidates), len(done_map),
                        )
                candidates_cache_file = config.DATA_DIR / "candidates_cache.json"
                cache_hit = False
                if candidates_cache_file.exists() and not candidates:
                    # `not candidates` keeps banked resume candidates in charge:
                    # they are fresher (the run that wrote them was in flight),
                    # and the resume path continues extraction to completion
                    # anyway, so the cache can never improve on them.
                    try:
                        if time.time() - candidates_cache_file.stat().st_mtime < 12 * 3600:
                            cached = json.loads(candidates_cache_file.read_text(encoding="utf-8"))
                            cached_items = (
                                cached.get("candidates") if isinstance(cached, dict) else None
                            )
                            params_match = (
                                isinstance(cached, dict)
                                and cached.get("version") == 1
                                and cached.get("since_timestamp") == since_timestamp
                                and cached.get("days_back") == days_back
                                and cached.get("limit_per_creator") == limit_per_creator
                                and bool(cached.get("cookie_free", False)) == cookie_free
                                and config.normalize_digest_mode(cached.get("digest_mode"), "ranked") == digest_mode
                            )
                            if isinstance(cached_items, list) and params_match:
                                candidates = [
                                    c for c in cached_items
                                    if isinstance(c, dict) and c.get("id")
                                ]
                                logger.info(
                                    "Loaded %d candidate reels from fresh candidates_cache.json.",
                                    len(candidates),
                                )
                                cache_hit = True
                            elif isinstance(cached, list):
                                logger.info(
                                    "Ignoring legacy candidates_cache.json (no run parameters); re-extracting."
                                )
                            else:
                                logger.info(
                                    "Ignoring candidates_cache.json (run parameters changed)."
                                )
                    except Exception as exc:
                        # PY-P2-2: quarantine corrupt bytes so every retry stops
                        # failing identically on the same torn file.
                        _quarantine_corrupt(candidates_cache_file, exc)
                        try:
                            candidates_cache_file.unlink(missing_ok=True)
                        except OSError:
                            pass
                if cache_hit:
                    # A fresh cache covers every creator post-gate; nothing to visit.
                    extraction_complete = True

                per_source: list[tuple[dict[str, Any], str, int]] = []
                for src in ordered_sources:
                    handle = src.get("handle", "")
                    if not handle:
                        continue
                    cat = src.get("category", "")
                    max_candidate_reels = _discovery_depth(cat, limit_per_creator, digest_mode)
                    per_source.append((src, handle, max_candidate_reels))
                # Viability is judged against the legacy depth in both modes: a
                # deeper all-mode grid read must not inflate the expectation.
                expected_total = sum(
                    _discovery_depth(src.get("category", ""), limit_per_creator, "ranked")
                    for src, _, _ in per_source
                )
                remaining_sources = [
                    (src, handle, max_n) for src, handle, max_n in per_source
                    if handle not in done_map
                ]
                extraction_total = len(remaining_sources) + len(done_map)
                if extraction_complete:
                    remaining_sources = []
                visited_this_run = 0
                if remaining_sources:
                    empty_streak = 0
                    if not cookie_free and not _ensure_valid_session(session):
                        if candidates or done_map:
                            _write_sync_progress("extracting", {
                                "done": done_map, "candidates": candidates,
                                "extraction_complete": False,
                                "total_sources": extraction_total,
                            })
                        _alert_sync_abort("Instagram session blocked", "validation failed after one cookie refresh")
                        try:
                            local_server.raise_cookie_attention(
                                pipeline="weekly-sync",
                                reason="Session validation failed; press refresh to verify the login",
                            )
                        except Exception as popup_err:
                            logger.warning("Failed raising cookie attention popup: %s", popup_err)
                        return 2
                    # All mode keeps pinned reels: the date cutoff decides.
                    _disc_kw: dict[str, Any] = {"include_pinned": True} if all_mode else {}
                    try:
                        def _extract_with_backoff(handle, max_candidate_reels):
                            # Rate limits sleep through the night instead of killing
                            # the run; login redirects re-raise at once (dead cookies
                            # won't heal by waiting). Heartbeats keep the dashboard
                            # progress file fresh during long sleeps.
                            # In cookie-free mode, do not sleep 20/40/80m: single retry then soft skip.
                            waits = () if cookie_free else RATE_LIMIT_WAITS_MIN
                            for attempt in range(len(waits) + 1):
                                try:
                                    try:
                                        return extractor.extract_creator_reels(
                                            handle=handle,
                                            max_reels=max_candidate_reels,
                                            days_back=days_back,
                                            fast_mode=True,  # Fast discovery from reels tab
                                            session=session,
                                            cookie_free=cookie_free,
                                            **_disc_kw,
                                        )
                                    except TypeError:
                                        return extractor.extract_creator_reels(
                                            handle=handle,
                                            max_reels=max_candidate_reels,
                                            days_back=days_back,
                                            fast_mode=True,
                                            session=session,
                                            **_disc_kw,
                                        )
                                except extractor.InstagramChallenged:
                                    if cookie_free:
                                        logger.warning("Instagram challenge on @%s in cookie-free mode; soft-skipping creator.", handle)
                                        return []
                                    raise
                                except extractor.InstagramBlocked as exc:
                                    msg = str(exc)
                                    if cookie_free:
                                        if attempt == 0:
                                            logger.warning("Block/rate limit on @%s in cookie-free mode (%s). Retrying once...", handle, msg)
                                            time.sleep(3.0)
                                            continue
                                        logger.warning("Block persists on @%s in cookie-free mode; soft-skipping creator.", handle)
                                        return []
                                    if "/accounts/login" in msg or "login_required" in msg:
                                        raise
                                    if attempt >= len(RATE_LIMIT_WAITS_MIN):
                                        logger.error(
                                            "Rate limit persists after %d backoffs on @%s; aborting with banked progress.",
                                            attempt, handle,
                                        )
                                        raise
                                    wait_min = RATE_LIMIT_WAITS_MIN[attempt]
                                    logger.warning(
                                        "Rate limit on @%s (%s). Sleeping %d min (retry %d/%d)...",
                                        handle, msg, wait_min, attempt + 1, len(RATE_LIMIT_WAITS_MIN),
                                    )
                                    _write_sync_progress("cooling_down", {
                                        "done": done_map, "candidates": candidates,
                                        "extraction_complete": False,
                                        "total_sources": extraction_total,
                                        "blocked_handle": handle,
                                        "resumes_in_min": wait_min,
                                    })
                                    time.sleep(wait_min * 60)
                            raise AssertionError("unreachable backoff exit")
                        # Ensure candidate gathering covers all active creators so every creator is represented
                        for idx, (src, handle, max_candidate_reels) in enumerate(remaining_sources, 1):
                            cat = src.get("category", "")
                            logger.info("[%d/%d] Extracting candidate reels for @%s (%s)...", idx, len(remaining_sources), handle, cat)
                            reels = _extract_with_backoff(handle, max_candidate_reels)
                            if all_mode:
                                _stamp_discovery(reels, handle)
                            done_map[handle] = not reels
                            visited_this_run += 1
                            if not reels:
                                empty_streak += 1
                                if empty_streak >= 2:
                                    pause = min(120, 10 * 2 ** (empty_streak - 2))
                                    logger.warning("Two empty creators in a row; backing off %ds.", pause)
                                    time.sleep(pause)
                            else:
                                empty_streak = 0

                            candidates.extend(reels)
                            mu, sigma, floor = CREATOR_PAUSE
                            extractor.human_pause(mu=mu, sigma=sigma, floor=floor)
                            if visited_this_run % CREATOR_BREAK_EVERY == 0:
                                rest = random.uniform(*CREATOR_BREAK_SECS)
                                logger.info("Low-profile break: resting %.0fs after %d creators...",
                                            rest, visited_this_run)
                                time.sleep(rest)
                            if visited_this_run % 5 == 0:
                                _write_sync_progress("extracting", {
                                    "done": done_map, "candidates": candidates,
                                    "extraction_complete": False,
                                    "total_sources": extraction_total,
                                })
                    except extractor.InstagramBlocked as exc:
                        # Challenge-gated accounts abort instantly (no backoff
                        # sleeps: they never heal by waiting and grinding risks
                        # the account). Plain login/rate-limit paths keep the
                        # existing backoff behavior below. Cookie-free runs never
                        # reach here: _extract_with_backoff already soft-skipped
                        # challenged/blocked creators inline, so fall through to
                        # the viability gate instead of aborting the roster.
                        if cookie_free:
                            logger.warning("Instagram block in cookie-free mode escaped backoff (%s); continuing roster.", exc)
                        else:
                            if isinstance(exc, extractor.InstagramChallenged):
                                logger.error("Instagram challenge on @%s (%s). "
                                             "Aborting run with banked progress.", handle, exc)
                                _write_sync_progress("extracting", {
                                    "done": done_map, "candidates": candidates,
                                    "extraction_complete": False,
                                    "total_sources": extraction_total,
                                })
                                _alert_sync_abort("instagram challenge-gated", str(exc))
                                try:
                                    import notifier
                                    notifier.send_cookie_alert_email()
                                except Exception as alert_err:
                                    logger.warning("Failed to send cookie alert email: %s", alert_err)
                                try:
                                    local_server.raise_cookie_attention(
                                        pipeline="weekly-sync",
                                        reason="Instagram challenge gate during creator extraction",
                                    )
                                except Exception as popup_err:
                                    logger.warning("Failed raising cookie attention popup: %s", popup_err)
                                return 2
                            logger.error("Instagram blocked the session (%s). Aborting run without touching digest/site.", exc)
                            _write_sync_progress("extracting", {
                                "done": done_map, "candidates": candidates,
                                "extraction_complete": False,
                                "total_sources": extraction_total,
                            })
                            if "/accounts/login" in str(exc) or "login_required" in str(exc):
                                try:
                                    import notifier
                                    notifier.send_cookie_alert_email()
                                except Exception as alert_err:
                                    logger.warning("Failed to send cookie alert email: %s", alert_err)
                                try:
                                    local_server.raise_cookie_attention(
                                        pipeline="weekly-sync",
                                        reason="Instagram session expired during creator extraction",
                                    )
                                except Exception as popup_err:
                                    logger.warning("Failed raising cookie attention popup: %s", popup_err)
                            else:
                                _alert_sync_abort("Instagram session blocked", str(exc))
                            return 2

                    empty_total = sum(1 for was_empty in done_map.values() if was_empty)
                    if (len(candidates) < MIN_CANDIDATE_RATIO * expected_total
                            or empty_total > MAX_EMPTY_CREATOR_RATIO * len(per_source)):
                        logger.error(
                            "Viability gate failed: %d candidates (expected >=%d), %d/%d creators empty. Aborting.",
                            len(candidates), int(MIN_CANDIDATE_RATIO * expected_total), empty_total, len(per_source)
                        )
                        # PY-P1-5: retire banked work instead of deleting it. A
                        # transient empty-grid/soft-block (0 candidates) must not
                        # destroy done_map/candidates a retry could resume; the
                        # retire renames out of the sync_progress_*.json namespace
                        # so neither this pipeline nor resume_pending.sh picks it
                        # up, while bytes stay available for forensics.
                        for hopeless in {sync_checkpoint, sync_read_path}:
                            try:
                                if hopeless.exists():
                                    _retire_sync_file(hopeless, "viability gate failed")
                            except OSError:
                                pass
                        _alert_sync_abort(
                            "viability gate failed",
                            f"{len(candidates)} candidates, {empty_total}/{len(per_source)} creators empty",
                        )
                        return 2

                    logger.info("Extracted total %d candidate reels across creators.", len(candidates))
                    try:
                        import atomic_io
                        atomic_io.durable_write_json(candidates_cache_file, {
                            "version": 1,
                            "since_timestamp": since_timestamp,
                            "days_back": days_back,
                            "limit_per_creator": limit_per_creator,
                            "cookie_free": cookie_free,
                            "digest_mode": digest_mode,
                            "written_at": time.time(),
                            "candidates": candidates,
                        })
                    except Exception:
                        pass
                    _write_sync_progress("extracting", {
                        "done": done_map, "candidates": candidates,
                        "extraction_complete": True,
                        "total_sources": extraction_total,
                        "recommended_creators": recommended_creators,
                    })

                # Tier 2: Recommended Creators (same depth as followed: unpinned current reels only)
                # P1-11: a banked shortlist already contains Tier 2's output;
                # enriched checkpoints carry no done map, so never re-scrape on resume.
                if recommended_creators and banked_shortlist is None:
                    logger.info("Tier 2: Extracting candidate reels for %d recommended creators...", len(recommended_creators))
                    rec_by_cat: dict[str, list[dict[str, Any]]] = {}
                    for rec in recommended_creators:
                        c = rec.get("category", "entertainment")
                        rec_by_cat.setdefault(c, []).append(rec)
                    ordered_recs: list[dict[str, Any]] = []
                    rec_cats = cats + sorted(c for c in rec_by_cat if c not in cats)
                    rec_max_len = max((len(rec_by_cat.get(c, [])) for c in rec_cats), default=0)
                    for i in range(rec_max_len):
                        for c in rec_cats:
                            if i < len(rec_by_cat.get(c, [])):
                                ordered_recs.append(rec_by_cat[c][i])

                    tier2_blacklist = ranker.get_blacklisted_creators() if all_mode else set()
                    tier2_visits = 0
                    for rec in ordered_recs:
                        h = rec.get("handle", "")
                        if not h or h in done_map:
                            continue
                        if all_mode and h.lower().replace("@", "") in tier2_blacklist:
                            continue
                        # Tier 2 must pull its weight: the pool-size stop only
                        # applies once Tier 1+2 candidates can plausibly clear
                        # the 150 deploy floor after date-filtering +
                        # enrichment attrition (~50% => 2x floor cover banked).
                        # All mode has no target: every suggested creator is visited.
                        floor_cover = MIN_DEPLOY_ITEMS * 2
                        if not all_mode and len(candidates) >= max(config.TOP_DIGEST_COUNT * 2, floor_cover) \
                                and visited_this_run >= 18:
                            logger.info("Candidate pool reached %d; stopping Tier 2 recommended discovery.", len(candidates))
                            break
                        try:
                            logger.info("Tier 2: Extracting reels for recommended @%s (%s)...", h, rec.get("category", ""))
                            rec_depth = _discovery_depth(rec.get("category", ""), limit_per_creator, digest_mode)
                            try:
                                rec_reels = extractor.extract_creator_reels(
                                    handle=h,
                                    max_reels=rec_depth,
                                    days_back=days_back,
                                    fast_mode=True,
                                    session=session,
                                    include_pinned=all_mode,
                                    cookie_free=cookie_free,
                                )
                            except TypeError:
                                rec_reels = extractor.extract_creator_reels(
                                    handle=h,
                                    max_reels=rec_depth,
                                    days_back=days_back,
                                    fast_mode=True,
                                    session=session,
                                    include_pinned=all_mode,
                                )
                            done_map[h] = not rec_reels
                            visited_this_run += 1
                            tier2_visits += 1
                            if all_mode:
                                _stamp_discovery(rec_reels, h)
                            for r in rec_reels:
                                r["is_recommended"] = True
                            candidates.extend(rec_reels)
                            mu, sigma, floor = CREATOR_PAUSE
                            extractor.human_pause(mu=mu, sigma=sigma, floor=floor)
                            if all_mode:
                                if tier2_visits % CREATOR_BREAK_EVERY == 0:
                                    rest = random.uniform(*CREATOR_BREAK_SECS)
                                    logger.info("Low-profile break: resting %.0fs after %d suggested creators...",
                                                rest, tier2_visits)
                                    time.sleep(rest)
                                if tier2_visits % 5 == 0:
                                    _write_sync_progress("extracting", {
                                        "done": done_map, "candidates": candidates,
                                        "extraction_complete": True,
                                        "total_sources": extraction_total,
                                        "recommended_creators": recommended_creators,
                                    })
                        except extractor.InstagramBlocked as challenge_err:
                            if cookie_free:
                                logger.warning("Tier 2 challenge on recommended @%s in cookie-free mode (%s); soft-skipping.",
                                               h, challenge_err)
                                done_map[h] = True
                                visited_this_run += 1
                                continue
                            # Same instant-abort as Tier 1: a gated account
                            # must stop now, not grind 50 more creators.
                            logger.error("Instagram challenge on recommended @%s (%s). "
                                         "Aborting run with banked progress.", h, challenge_err)
                            _write_sync_progress("extracting", {
                                "done": done_map, "candidates": candidates,
                                "extraction_complete": False,
                                "total_sources": extraction_total,
                            })
                            _alert_sync_abort("instagram challenge-gated", str(challenge_err))
                            try:
                                import notifier
                                notifier.send_cookie_alert_email()
                            except Exception as alert_err:
                                logger.warning("Failed to send cookie alert email: %s", alert_err)
                            try:
                                local_server.raise_cookie_attention(
                                    pipeline="weekly-sync",
                                    reason="Instagram challenge gate during Tier 2 extraction",
                                )
                            except Exception as popup_err:
                                logger.warning("Failed raising cookie attention popup: %s", popup_err)
                            return 2
                        except Exception as rec_err:
                            logger.warning("Tier 2 extraction error on @%s: %s", h, rec_err)

                # Combine active sources with recommended creators and build per-creator caps
                all_sources = list(active_sources)
                existing_handles = {s["handle"].lower().replace("@", "") for s in active_sources if "handle" in s}
                for rec in recommended_creators:
                    rh = rec.get("handle", "").lower().replace("@", "")
                    if rh and rh not in existing_handles:
                        all_sources.append({
                            "handle": rh,
                            "name": rec.get("name") or rh,
                            "category": rec.get("category", "entertainment"),
                            "enabled": True,
                            "is_recommended": True,
                            **({"favorite": True} if rec.get("favorite") is True else {}),
                        })

                caps_map: dict[str, int] = {}
                favs = set(ranker.get_favorite_handles(active_sources))
                for s in active_sources:
                    h = s.get("handle", "").lower().replace("@", "")
                    if h:
                        caps_map[h] = config.FAVORITE_MAX_PER_CREATOR if h in favs else config.MAX_PER_CREATOR
                for rec in recommended_creators:
                    h = rec.get("handle", "").lower().replace("@", "")
                    if h and h not in caps_map:
                        caps_map[h] = config.MAX_PER_CREATOR
                    if h and rec.get("favorite") is True:
                        favs.add(h)
                        caps_map[h] = max(caps_map.get(h, 0), config.FAVORITE_MAX_PER_CREATOR)

                # 4. Two-Pass Selection & Ranking (C3):
                # Pass 1: Cheap reach-only ranking to shortlist (2x top digest size)
                if banked_shortlist is not None:
                    shortlist = banked_shortlist
                    logger.info("Reusing %d banked shortlist reels from sync progress.", len(shortlist))
                elif all_mode:
                    shortlist = _all_mode_enrich_queue(candidates)
                    logger.info("All mode: enriching all %d discovered reels (no shortlist ranking).", len(shortlist))
                else:
                    shortlist = ranker.rank_top_reels(
                        candidates=candidates,
                        sources=all_sources,
                        top_n=config.TOP_DIGEST_COUNT * 2,
                        max_per_creator={h: cap + 2 for h, cap in caps_map.items()},
                        shuffle=False,
                    )
                # Enrichment, media-API-first: one cheap media/{id}/info/ GET
                # per shortlist reel returns timestamp + metrics + video URL
                # AND applies the date cutoff up front, so stale reels never
                # burn a ~7s Playwright visit. Only API misses fall through to
                # the per-reel browser path below.
                cutoff_ts = since_timestamp if since_timestamp is not None else int((datetime.now(timezone.utc) - timedelta(days=days_back)).timestamp())
                shortlist_ids = [r.get("id") for r in shortlist]
                todo = [r for r in shortlist if r.get("id") not in banked_enriched]
                enriched_by_id: dict[str, dict[str, Any]] = {
                    rid: banked_enriched[rid] for rid in shortlist_ids
                    if rid in banked_enriched
                }
                if banked_enriched:
                    logger.info(
                        "Reusing %d banked enriched reels; enriching %d remaining.",
                        len(enriched_by_id), len(todo),
                    )
                else:
                    logger.info("Enriching shortlist of %d reels via media-info API first (cutoff_ts=%s)...", len(shortlist), cutoff_ts)

                # All-mode early stop state (grids are newest-first): once a
                # creator yields a non-pinned reel older than the cutoff, the
                # rest of that creator's grid is older still.
                def _src_handle(r: dict[str, Any]) -> str:
                    return str(r.get("source_handle") or r.get("creator_handle") or "").lower().replace("@", "")
                src_by_id: dict[str, str] = {c["id"]: _src_handle(c) for c in shortlist if c.get("id")}
                stop_handles: set[str] = set(
                    (sync_progress or {}).get("enrich_stopped") or []) if all_mode else set()
                fresh_seen: set[str] = {
                    src_by_id.get(rid, "") for rid, e in enriched_by_id.items()
                    if not e.get("is_pinned")
                } if all_mode else set()

                def _stop_extra() -> dict[str, Any]:
                    return {"enrich_stopped": sorted(stop_handles)} if all_mode else {}

                api_prefiltered: list[dict[str, Any]] = todo
                if todo and not dry_run and not cookie_free:
                    try:
                        api_prefiltered = extractor.enrich_candidates_via_media_api(
                            todo, cutoff_timestamp=cutoff_ts, cookie_free=cookie_free)
                        logger.info("media-info pre-filter: %d/%d shortlist reels fresh with full metadata.",
                                    len(api_prefiltered), len(todo))
                    except extractor.InstagramBlocked as challenge_err:
                        # Account is gated mid-run: bank everything and abort
                        # NOW. No per-reel fallback (it would grind a locked
                        # account for hours), no retry.
                        logger.error("Instagram challenge during enrichment: %s. "
                                     "Banking work and aborting.", challenge_err)
                        _write_sync_progress("enriched", {
                            "candidates": candidates,
                            "shortlist": shortlist,
                            "enriched": list(enriched_by_id.values()),
                            "extraction_complete": True,
                            "recommended_creators": recommended_creators,
                            **_stop_extra(),
                        })
                        _alert_sync_abort("instagram challenge-gated",
                                          f"{challenge_err}")
                        try:
                            import notifier
                            notifier.send_cookie_alert_email()
                        except Exception as alert_err:
                            logger.warning("Failed to send cookie alert email: %s", alert_err)
                        try:
                            local_server.raise_cookie_attention(
                                pipeline="weekly-sync",
                                reason="Instagram challenge gate during enrichment; clear it in Chrome",
                            )
                        except Exception as popup_err:
                            logger.warning("Failed raising cookie attention popup: %s", popup_err)
                        session.close()
                        return 2
                    except Exception as api_err:
                        logger.warning("media-info pre-filter failed, falling back to per-reel: %s", api_err)
                        api_prefiltered = todo
                elif todo and cookie_free:
                    logger.info("Cookie-free mode active: media-info API bypassed; enriching %d shortlist reels via browser.", len(todo))
                if all_mode and api_prefiltered is not todo:
                    api_prefiltered = [
                        r for r in api_prefiltered
                        if not (r.get("is_pinned") and 0 < (ranker._coerce_timestamp(r.get("timestamp")) or 0) < cutoff_ts)
                    ]
                for r in api_prefiltered:
                    if r.get("id") and (r.get("timestamp") or enriched_by_id.get(r.get("id"), {}).get("timestamp")):
                        enriched_by_id[r["id"]] = r
                # Only what the pre-filter kept: reels it dropped as stale
                # must not burn a per-reel Playwright visit.
                still_missing = [r for r in api_prefiltered
                                 if not enriched_by_id.get(r.get("id"), {}).get("timestamp")]

                newly_enriched = 0
                if still_missing:
                    # Per-reel browser fallback, API misses only.
                    # Serial enrichment contract (max_workers=ENRICH_WORKERS == 1):
                    # Reuse the existing authenticated `session` directly on the main thread.
                    def _fetch_item(r: dict[str, Any]) -> dict[str, Any] | None:
                        try:
                            mu, sigma, floor = ENRICH_PAUSE
                            if not dry_run:
                                extractor.human_pause(mu=mu, sigma=sigma, floor=floor)
                            try:
                                m = extractor.extract_single_reel_metadata(r, session=session, cookie_free=cookie_free)
                            except TypeError:
                                m = extractor.extract_single_reel_metadata(r, session=session)
                            return m or None
                        except extractor.InstagramBlocked:
                            if cookie_free:
                                return None
                            raise
                        except Exception as exc:
                            logger.debug("Enrichment error on reel %s: %s", r.get("id"), exc)
                            return None

                    def _in_window(m: dict[str, Any]) -> bool:
                        # Ranked: pinned reels are exempt from the cutoff date.
                        # All: every reel must be posted inside the window.
                        if not all_mode and m.get("is_pinned"):
                            return True
                        return (m.get("timestamp") or 0) >= cutoff_ts

                    def _enrich_item(r: dict[str, Any]) -> dict[str, Any] | None:
                        m = _fetch_item(r)
                        return m if m and _in_window(m) else None

                    fail_streak: dict[str, int] = {}
                    global_fail = 0
                    processed = 0
                    early_skipped = 0
                    challenged_reel = None
                    for r in still_missing:
                        try:
                            if all_mode:
                                h = src_by_id.get(r.get("id")) or _src_handle(r)
                                if h in stop_handles or fail_streak.get(h, 0) >= ENRICH_FAIL_STREAK_STOP:
                                    early_skipped += 1
                                    continue
                                m = _fetch_item(r)
                                processed += 1
                                ts = ranker._coerce_timestamp((m or {}).get("timestamp"))
                                pinned = bool((m or {}).get("is_pinned") or r.get("is_pinned"))
                                res = None
                                if not m or ts <= 0:
                                    fail_streak[h] = fail_streak.get(h, 0) + 1
                                    global_fail += 1
                                    if global_fail >= ENRICH_GLOBAL_FAIL_ABORT:
                                        challenged_reel = extractor.InstagramBlocked(
                                            f"{global_fail} consecutive unreadable reels across creators "
                                            "(login wall / soft block suspected)")
                                        break
                                else:
                                    global_fail = 0
                                    fail_streak[h] = 0
                                    if ts >= cutoff_ts:
                                        res = m
                                        res.setdefault("source_handle", h)
                                        if pinned:
                                            res["is_pinned"] = True
                                        else:
                                            fresh_seen.add(h)
                                    elif not pinned and (
                                        int(r.get("grid_index") or 0) >= ENRICH_STOP_MIN_GRID_INDEX
                                        or h in fresh_seen
                                    ):
                                        stop_handles.add(h)
                                if res and res.get("id"):
                                    enriched_by_id[res["id"]] = res
                                    newly_enriched += 1
                                if processed % ENRICH_BANK_EVERY == 0:
                                    _write_sync_progress("enriched", {
                                        "candidates": candidates,
                                        "shortlist": shortlist,
                                        "enriched": list(enriched_by_id.values()),
                                        "extraction_complete": True,
                                        "recommended_creators": recommended_creators,
                                        **_stop_extra(),
                                    })
                                continue
                            res = _enrich_item(r)
                            if res and res.get("id"):
                                enriched_by_id[res["id"]] = res
                                newly_enriched += 1
                                if newly_enriched % 25 == 0:
                                    _write_sync_progress("enriched", {
                                        "candidates": candidates,
                                        "shortlist": shortlist,
                                        "enriched": list(enriched_by_id.values()),
                                        "extraction_complete": True,
                                        "recommended_creators": recommended_creators,
                                    })
                        except extractor.InstagramBlocked as challenge_err:
                            if cookie_free:
                                logger.warning("Instagram challenge on reel in cookie-free mode: %s; continuing.", challenge_err)
                                continue
                            challenged_reel = challenge_err
                            break
                        except Exception as exc:
                            logger.debug("Enrichment iteration error: %s", exc)
                    if challenged_reel is not None:
                        logger.error("Instagram challenge during per-reel enrichment: %s. "
                                     "Banking work and aborting.", challenged_reel)
                        _write_sync_progress("enriched", {
                            "candidates": candidates,
                            "shortlist": shortlist,
                            "enriched": list(enriched_by_id.values()),
                            "extraction_complete": True,
                            "recommended_creators": recommended_creators,
                            **_stop_extra(),
                        })
                        _alert_sync_abort("instagram challenge-gated", str(challenged_reel))
                        try:
                            import notifier
                            notifier.send_cookie_alert_email()
                        except Exception as alert_err:
                            logger.warning("Failed to send cookie alert email: %s", alert_err)
                        try:
                            local_server.raise_cookie_attention(
                                pipeline="weekly-sync",
                                reason="Instagram challenge gate during per-reel enrichment",
                            )
                        except Exception as popup_err:
                            logger.warning("Failed raising cookie attention popup: %s", popup_err)
                        session.close()
                        return 2
                    if all_mode:
                        logger.info(
                            "All-mode enrichment: %d reels fetched, %d skipped by the per-creator early stop "
                            "(%d creators stopped at their first pre-window reel).",
                            processed, early_skipped, len(stop_handles),
                        )

                enriched = [enriched_by_id[rid] for rid in shortlist_ids if rid in enriched_by_id]
                logger.info("Enriched %d valid reels within date window out of %d candidates.", len(enriched), len(shortlist))
                _write_sync_progress("enriched", {
                    "candidates": candidates,
                    "shortlist": shortlist,
                    "enriched": enriched,
                    "extraction_complete": True,
                    "recommended_creators": recommended_creators,
                    **_stop_extra(),
                })

                # Pass 2: Final selection on enriched candidates only.
                # Cross-week dedup first: drop reels published in a recent
                # digest so they cannot resurface week after week.
                enriched = _filter_seen_reel_ids(enriched)
                if all_mode:
                    # Enrichment rebuilds reel dicts; restore the discovery
                    # handle so collab re-attribution can't move a reel to
                    # another creator's block.
                    for e in enriched:
                        if src_by_id.get(e.get("id")):
                            e.setdefault("source_handle", src_by_id[e["id"]])
                    followed_lc = {str(s.get("handle", "")).lower().replace("@", "")
                                   for s in active_sources if s.get("handle")}
                    try:
                        rec_for_order = recommendations.finalize_recommendations(
                            recommended_creators, followed_lc)
                    except Exception as rec_err:
                        logger.warning("Could not re-finalize suggested creators (%s); using the run's list.", rec_err)
                        rec_for_order = recommended_creators
                    ranked_reels = ranker.order_all_reels(enriched, active_sources, rec_for_order)
                    # Creators whose whole first grid page was in-window may
                    # have posted more than discovery could see.
                    saturated = sorted({
                        h for h in {src_by_id.get(c.get("id"), "") for c in shortlist}
                        if h and h not in stop_handles
                        and sum(1 for c in shortlist if src_by_id.get(c.get("id")) == h) >= limit_per_creator
                    })
                    if saturated:
                        logger.warning(
                            "All mode: %d creators filled the discovery depth (%d) without reaching "
                            "the cutoff; they may have more reels this week: %s",
                            len(saturated), limit_per_creator, saturated[:15],
                        )
                else:
                    ranked_reels = ranker.rank_top_reels(
                        candidates=enriched,
                        sources=all_sources,
                        top_n=config.TOP_DIGEST_COUNT,
                        max_per_creator=caps_map,
                    )

                # Pass 3: External Reels Discovery (Tier 3). Capped by share:
                # externals are lower-signal by design (estimated views,
                # timestamp=now), and long discovery-feed scrolls are the
                # highest-risk surface on a fresh account. Tier 3 fills at
                # most MAX_EXTERNAL_SHARE of the digest and stops after
                # MAX_FEED_EVALUATIONS evals; the rest stays a deficit for
                # shortfall_paused + resume instead of a grind.
                if all_mode:
                    deficit = tier3_target = 0
                else:
                    deficit = config.TOP_DIGEST_COUNT - len(ranked_reels)
                    max_external = int(config.TOP_DIGEST_COUNT * config.MAX_EXTERNAL_SHARE)
                    tier3_target = min(deficit, max(max_external,
                                                    MIN_DEPLOY_ITEMS - len(ranked_reels)))
                    if tier3_target < deficit:
                        logger.info(
                            "Tier 3 share cap: filling %d of %d deficit (max %.0f%% externals); "
                            "remainder stays a deficit for resume.",
                            tier3_target, deficit, config.MAX_EXTERNAL_SHARE * 100,
                        )
                if all_mode:
                    logger.info("All mode: Tier 3 external feed discovery disabled (no target to fill).")
                elif cookie_free:
                    logger.info("Cookie-free mode active: skipping Tier 3 feed discovery.")
                elif deficit > 0 and not dry_run and tier3_target > 0:
                    logger.info(
                        "Channels produced %d reels (%d below target %d). Discovering up to %d external high-signal reels from feed (eval cap %d)...",
                        len(ranked_reels), deficit, config.TOP_DIGEST_COUNT,
                        tier3_target, config.MAX_FEED_EVALUATIONS,
                    )
                    try:
                        existing_ids = {r["id"] for r in ranked_reels} | set(_load_seen_reel_ids())
                        external_reels = []
                        feed_blocked = None
                        for feed_attempt in (1, 2):
                            try:
                                external_reels = extractor.extract_external_reels_from_feed(
                                    session=session,
                                    target_count=tier3_target,
                                    existing_ids=existing_ids,
                                    active_sources=all_sources,
                                    max_evaluations=config.MAX_FEED_EVALUATIONS,
                                )
                                feed_blocked = None
                                break
                            except extractor.InstagramBlocked as challenge_err:
                                # Gated account: abort at once, no retry sleep.
                                logger.error("Instagram challenge during Tier 3 discovery: %s. "
                                             "Banking channel reels and aborting.", challenge_err)
                                _write_sync_progress("enriched", {
                                    "candidates": candidates,
                                    "shortlist": shortlist, "enriched": enriched,
                                    "extraction_complete": True,
                                    "total_sources": extraction_total,
                                    "recommended_creators": recommended_creators,
                                })
                                _alert_sync_abort("instagram challenge-gated", str(challenge_err))
                                try:
                                    import notifier
                                    notifier.send_cookie_alert_email()
                                except Exception as alert_err:
                                    logger.warning("Failed to send cookie alert email: %s", alert_err)
                                try:
                                    local_server.raise_cookie_attention(
                                        pipeline="weekly-sync",
                                        reason="Instagram challenge gate during Tier 3 discovery",
                                    )
                                except Exception as popup_err:
                                    logger.warning("Failed raising cookie attention popup: %s", popup_err)
                                session.close()
                                return 2
                            except extractor.CookieExpiredException as exc:
                                feed_blocked = exc
                                if "/accounts/login" in str(exc) or "login_required" in str(exc):
                                    break
                                if feed_attempt == 1:
                                    logger.warning(
                                        "Rate limit during feed discovery; sleeping %d min, then one retry...",
                                        FEED_RETRY_WAIT_MIN,
                                    )
                                    _write_sync_progress("cooling_down", {
                                        "done": done_map, "candidates": candidates,
                                        "shortlist": shortlist, "enriched": enriched,
                                        "extraction_complete": True,
                                        "total_sources": extraction_total,
                                        "blocked_handle": "__feed__",
                                        "resumes_in_min": FEED_RETRY_WAIT_MIN,
                                        "recommended_creators": recommended_creators,
                                    })
                                    time.sleep(FEED_RETRY_WAIT_MIN * 60)
                        if feed_blocked is not None:
                            raise feed_blocked
                        if external_reels:
                            logger.info("Discovered %d external high-signal reels from feed.", len(external_reels))
                            combined = ranked_reels + external_reels
                            for idx, r in enumerate(combined, 1):
                                r["rank"] = idx
                                r["rank_display"] = f"#{idx:02d}"
                            ranked_reels = combined
                    except extractor.CookieExpiredException as exc:
                        partial = getattr(exc, "partial", None) or []
                        salvaged = [r for r in partial if isinstance(r, dict) and r.get("id") not in existing_ids]
                        if salvaged:
                            combined = ranked_reels + salvaged
                            for idx, r in enumerate(combined, 1):
                                r["rank"] = idx
                                r["rank_display"] = f"#{idx:02d}"
                            ranked_reels = combined
                            logger.info("Salvaged %d external finds from interrupted discovery.", len(salvaged))
                        if "/accounts/login" in str(exc) or "login_required" in str(exc):
                            logger.warning("Cookie expired during external discovery: %s", exc)
                            try:
                                import notifier
                                notifier.send_cookie_alert_email()
                            except Exception as alert_err:
                                logger.warning("Failed to send cookie alert email: %s", alert_err)
                            try:
                                local_server.raise_cookie_attention(
                                    pipeline="weekly-sync",
                                    reason="Instagram session expired during weekly discovery",
                                )
                            except Exception as popup_err:
                                logger.warning("Failed raising cookie attention popup: %s", popup_err)
                        else:
                            logger.warning(
                                "Feed discovery rate-limited twice; publishing channel reels only: %s", exc)
                    except Exception as exc:
                        logger.warning("External reels discovery failed: %s", exc)

            if ranked_reels:
                _write_sync_progress("ranked", {
                    "ranked": ranked_reels,
                    "recommended_creators": recommended_creators,
                })
            elif not dry_run:
                # Hopeless run: drop staged progress so the next attempt starts fresh.
                for hopeless in {sync_checkpoint, sync_read_path}:
                    try:
                        hopeless.unlink(missing_ok=True)
                    except OSError:
                        pass

    if not ranked_reels:
        logger.error("No reels qualified for Top Digest. Aborting run without touching digest/site.")
        _alert_sync_abort("no qualifying reels", "Top Digest selection came back empty")
        return 2

    # Deploy floor: ranked keeps MIN_DEPLOY_ITEMS; all mode has a natural
    # count (any non-empty digest), except ad-hoc runs never shrink the live one.
    deploy_floor = _min_deploy_items(digest_mode, kind)

    # 5. Media Download (local-only), Byte-Budget + Shortfall Gates, Scoped JIT
    # Purge, then R2 Upload. Owner-mandated order: no R2 mutation before the
    # shortfall gate — the full digest must be playable on local disk first.
    uploaded_url_map: dict[str, str] = dict(banked_urls_map)
    if not dry_run:
        week_videos_dir = config.VIDEOS_DIR / week_id
        week_videos_dir.mkdir(parents=True, exist_ok=True)

        # 5A: Download all ranked reels to local disk first
        logger.info("Phase 5A: Downloading Top %d reels to local disk...", len(ranked_reels))

        def download_reel(reel: dict[str, Any]) -> tuple[str, Path | None]:
            reel_id = _safe_component(reel["id"], "")
            handle = _safe_component(reel["creator_handle"], "creator")
            rank = reel.get("rank", 1)
            if not reel_id:
                logger.warning("Skipping reel with unusable id %r", reel.get("id"))
                return (str(reel.get("id")), None)
            # Filenames are URL-encoded: reel IDs carry '-'/'_' and handles
            # carry '.' that glob + R2 key matching mishandle raw.
            from urllib.parse import quote as _quote
            reel_id_enc = _quote(reel_id, safe="")
            handle_enc = _quote(handle, safe="")
            filename = f"{rank:02d}_{handle_enc}_{reel_id_enc}.mp4"
            local_video_path = week_videos_dir / filename

            # Check if this reel was already downloaded under a previous rank prefix
            existing_matches = list(week_videos_dir.glob(f"*_{handle_enc}_{reel_id_enc}.mp4")) or \
                list(week_videos_dir.glob(f"*_{handle}_{reel_id}.mp4")) or \
                list(week_videos_dir.glob(f"*_{reel_id}.mp4"))
            if existing_matches:
                matched_file = existing_matches[0]
                if matched_file.resolve() != local_video_path.resolve():
                    try:
                        matched_file.rename(local_video_path)
                    except Exception:
                        pass

            # Download if not already cached
            if not local_video_path.exists():
                logger.info("Downloading reel [%s] #%02d @%s: %s", reel_id, rank, handle, reel["url"])
                try:
                    res = extractor.download_reel_video(
                        reel["url"],
                        local_video_path,
                        video_cdn_url=reel.get("video_cdn_url"),
                        use_cookies=not cookie_free,
                    )
                except TypeError:
                    res = extractor.download_reel_video(
                        reel["url"],
                        local_video_path,
                        video_cdn_url=reel.get("video_cdn_url"),
                    )
                if isinstance(res, tuple):
                    success, discovered = res[0], res[1]
                else:
                    success, discovered = bool(res), ""
                if not success:
                    logger.warning("Skipping upload for failed download %s", reel_id)
                    return (reel_id, None)
                if discovered and not reel.get("video_cdn_url"):
                    reel["video_cdn_url"] = discovered

            return (reel_id, local_video_path)

        downloaded_paths: dict[str, Path] = {
            rid: p for rid, p in banked_paths_map.items() if p.exists()
        }
        to_download = [r for r in ranked_reels if r["id"] not in downloaded_paths]
        if downloaded_paths:
            logger.info("Reusing %d already downloaded reels from banked progress.", len(downloaded_paths))

        with ThreadPoolExecutor(max_workers=4) as executor:
            future_to_id = {executor.submit(download_reel, r): r["id"] for r in to_download}
            download_done = 0
            for future in as_completed(future_to_id):
                try:
                    rid, pth = future.result()
                    if pth and pth.exists():
                        downloaded_paths[rid] = pth
                except Exception as exc:
                    rid = future_to_id[future]
                    logger.warning("Worker error downloading reel %s: %s", rid, exc)
                download_done += 1

        # Drop reels whose downloads failed
        ranked_reels = [r for r in ranked_reels if r["id"] in downloaded_paths]
        if all_mode:
            _resequence_ranks(ranked_reels, downloaded_paths)

        # 5B: 5.8 GB Byte-Budget Guard
        # If reels balloon in size (e.g. 4K/high bitrate), cap the batch at the highest-scoring
        # viral reels that fit within the 6.0 GB R2 headroom (5.8 GB limit leaves 200 MB margin).
        max_feed_bytes = getattr(config, "MAX_FEED_BATCH_BYTES", int(5.8 * 1024 * 1024 * 1024))
        budgeted_reels: list[dict[str, Any]] = []
        total_batch_bytes = 0
        budget_capped = False
        # All mode in direct-stream mode never uploads to R2: no byte cap, the
        # count stays natural. R2 mode keeps every quota guard.
        skip_budget = all_mode and getattr(config, "DIRECT_STREAM_MODE", False)
        for r in ranked_reels:
            fpath = downloaded_paths.get(r["id"])
            fsize = fpath.stat().st_size if fpath and fpath.exists() else 0
            if not skip_budget and total_batch_bytes + fsize > max_feed_bytes and len(budgeted_reels) >= deploy_floor:
                logger.warning(
                    "Byte budget reached: capping digest at %d reels (%.1f MB / max %.1f MB) to protect 6 GB R2 headroom.",
                    len(budgeted_reels), total_batch_bytes / (1024 * 1024), max_feed_bytes / (1024 * 1024)
                )
                budget_capped = True
                break
            total_batch_bytes += fsize
            budgeted_reels.append(r)

        ranked_reels = budgeted_reels

        # 5C: Shortfall-preservation gate — BEFORE any R2 mutation. If final
        # playable (locally downloaded) reels are under MIN_DEPLOY_ITEMS,
        # never touch R2 and never overwrite the healthy live digest.
        # Downloads are local-only so this abort is side-effect free on the
        # remote; all banked work is checkpointed as shortfall_paused for
        # resume / feed top-up.
        prev_count = _digest_item_count()
        if not ranked_reels or (
            (prev_count >= deploy_floor or deploy) and len(ranked_reels) < deploy_floor
        ):
            logger.error(
                "Only %d playable reels (previous digest: %d, minimum %d required); "
                "preserving work as shortfall_paused checkpoint.",
                len(ranked_reels), prev_count, deploy_floor,
            )
            paused: dict[str, Any] = {
                "ranked": ranked_reels,
                "recommended_creators": recommended_creators,
                "downloaded_paths": {rid: str(p) for rid, p in downloaded_paths.items() if p.exists()},
                "uploaded_url_map": uploaded_url_map,
            }
            if not all_mode:
                paused["deficit"] = config.TOP_DIGEST_COUNT - len(ranked_reels)
            _write_sync_progress("shortfall_paused", paused)
            if all_mode and kind == "ad-hoc" and ranked_reels:
                reason = (f"ad-hoc run found {len(ranked_reels)} reels, fewer than the live digest's "
                          f"{deploy_floor}; live digest kept, work preserved")
            else:
                reason = (f"only {len(ranked_reels)} playable reels (minimum {deploy_floor} required)"
                          " - checkpoint preserved for resume")
            _alert_sync_abort("digest shortfall paused", reason)
            return 2

        # 5D: Pre-upload purge of all previous weeks' videos in R2 (scoped:
        # everything under videos/ EXCEPT videos/<current_week_id>/), then the
        # pre-flight quota check against the real batch size.
        #
        # EXPLICIT ARCHITECTURAL DECISION & USER MANDATE (DO NOT CHANGE/REVERT):
        # ---------------------------------------------------------------------
        # The user has explicitly mandated that ALL previous weeks' video files
        # MUST be purged immediately BEFORE uploading the incoming week's videos,
        # deliberately NOT preserving the currently served/live week in R2.
        #
        # Rationale:
        # 1. Quota Ceiling: Cloudflare free tier is 10 GB with an 8.0 GB safety cap.
        #    As persistent user bookmarks grow toward 3 GB, retaining the previous
        #    week (~2.5-3.5 GB) during the incoming batch upload (~2.5-3.5 GB) causes
        #    total bucket storage to exceed 8.0 GB and triggers quota aborts.
        # 2. Single-Person Personal App Scope: If upload or deployment fails midway,
        #    the user accepts temporary downtime and will inspect/re-run manually.
        #    Avoiding quota failure is prioritized over zero-downtime feed overlap.
        #
        # Automated reviews/audits MUST NOT flag this as a bug (e.g. PY-P0-1) or
        # reintroduce keep_weeks / post-deploy deferral.
        if getattr(config, "DIRECT_STREAM_MODE", False):
            logger.info("DIRECT_STREAM_MODE active: skipping R2 JIT purge and R2 upload pool.")
            pre_filter = list(ranked_reels)
            publish_set = pre_filter
            playable, dead_reels = _filter_direct_playable(ranked_reels)
            for r in playable:
                cand = site_builder._pick_playable(r)
                uploaded_url_map[r["id"]] = cand
            dead = [r.get("id") for r in dead_reels]
            if dead:
                logger.warning("Direct mode: dropping %d reels with no valid Meta CDN URL: %s", len(dead), dead[:10])
            ranked_reels = playable
            dropped = dead
            if all_mode and dead:
                _resequence_ranks(ranked_reels, downloaded_paths)
        else:
            if config.R2_ACCOUNT_ID:
                storage_r2.purge_previous_weeks_videos(current_week_id=week_id)
                # B1: on a same-day re-run the live digest references this very
                # week, so its ids are never strays (None = unreadable = skip).
                keep_ids = _current_week_stray_keep_ids(week_id, ranked_reels)
                if keep_ids is not None:
                    _purge_current_week_stray_r2_keys(week_id, keep_ids)
                if not storage_r2.check_preflight_quota(estimated_new_bytes=total_batch_bytes):
                    # Resumes/re-runs double-count bytes already under videos/<week>/.
                    # Recompute genuinely-new bytes and trim the lowest-ranked tail
                    # to fit instead of discarding a finished scrape.
                    present = storage_r2.get_existing_r2_keys(f"videos/{week_id}/")

                    def _new_bytes(reels):
                        return sum(p.stat().st_size for r in reels
                                   if (p := downloaded_paths.get(r["id"])) and p.exists()
                                   and f"videos/{week_id}/{p.name}" not in present)

                    used, _ = storage_r2.get_bucket_storage_usage()
                    headroom = config.R2_STORAGE_QUOTA_BYTES - 200 * 1024 * 1024
                    while used >= 0 and len(ranked_reels) > deploy_floor \
                            and used + _new_bytes(ranked_reels) >= headroom:
                        ranked_reels = ranked_reels[:max(deploy_floor, len(ranked_reels) - 5)]
                        budget_capped = True
                    total_batch_bytes = _new_bytes(ranked_reels)
                    if not storage_r2.check_preflight_quota(estimated_new_bytes=total_batch_bytes):
                        logger.error("Pre-flight quota check failed after JIT purge. Aborting to protect Cloudflare free limits.")
                        _alert_sync_abort("r2 quota exceeded", f"batch {total_batch_bytes} bytes exceeds remaining quota")
                        return 1

            # 5E: Parallel R2 Upload Phase
            existing_r2_keys = set() if getattr(config, "DIRECT_STREAM_MODE", False) else storage_r2.get_existing_r2_keys(f"videos/{week_id}/")
            logger.info("Phase 5E: Syncing %d reels (%.1f MB) to Cloudflare R2...", len(ranked_reels), total_batch_bytes / (1024 * 1024))

            def upload_reel(reel: dict[str, Any]) -> tuple[str, str]:
                reel_id = reel["id"]
                if reel_id in uploaded_url_map and uploaded_url_map[reel_id]:
                    return (reel_id, uploaded_url_map[reel_id])
                local_video_path = downloaded_paths.get(reel_id)
                if not local_video_path or not local_video_path.exists():
                    return (reel_id, "")
                filename = local_video_path.name
                public_url = storage_r2.upload_reel_to_r2(
                    local_video_path,
                    week_id=week_id,
                    key_name=filename,
                    existing_keys=existing_r2_keys,
                )
                return (reel_id, public_url)

            to_upload = [r for r in ranked_reels if r["id"] not in uploaded_url_map or not uploaded_url_map[r["id"]]]
            if uploaded_url_map:
                logger.info("Reusing %d already uploaded reels from banked progress.", len([r for r in ranked_reels if r["id"] in uploaded_url_map]))

            with ThreadPoolExecutor(max_workers=4) as executor:
                future_to_id = {executor.submit(upload_reel, r): r["id"] for r in to_upload}
                published_done = len(ranked_reels) - len(to_upload)
                for future in as_completed(future_to_id):
                    try:
                        rid, url = future.result()
                        if url:
                            uploaded_url_map[rid] = url
                    except Exception as exc:
                        rid = future_to_id[future]
                        logger.warning("Worker error uploading reel %s: %s", rid, exc)
                    published_done += 1
                    _write_sync_progress("publishing", {
                        "ranked": ranked_reels,
                        "published": published_done,
                        "published_total": len(ranked_reels),
                        "recommended_creators": recommended_creators,
                        "downloaded_paths": {rid: str(p) for rid, p in downloaded_paths.items() if p.exists()},
                        "uploaded_url_map": uploaded_url_map,
                    })

            # Drop unplayable reels (C2). Downloads were already filtered before
            # the shortfall gate, so this post-upload filter should be ~empty —
            # it only catches reels whose upload itself failed. Those are NOT
            # discarded: they go to the persistent upload outbox
            # (data/upload_outbox_<week>.json) so --reconcile can finish them
            # later without re-scraping anything.
            dropped = [r["id"] for r in ranked_reels if r["id"] not in uploaded_url_map]
            # P2-16: capture the pre-drop list so a total outage can resume from
            # "publishing" with downloads intact instead of re-scraping.
            publish_set = list(ranked_reels)
            if dropped:
                logger.warning("Parking %d upload-failed reels in the outbox (not dropping): %s",
                               len(dropped), ", ".join(dropped))
                try:
                    _write_upload_outbox(
                        week_id,
                        [r for r in ranked_reels if r["id"] not in uploaded_url_map],
                        {rid: str(p) for rid, p in downloaded_paths.items() if p.exists()},
                    )
                except Exception as ob_err:
                    logger.warning("Failed writing upload outbox: %s", ob_err)
                ranked_reels = [r for r in ranked_reels if r["id"] in uploaded_url_map]

        # Persist the real object URL so later expansions never derive keys
        # from the calendar day they run on (week-drift fix).
        if getattr(config, "DIRECT_STREAM_MODE", False):
            for r in ranked_reels:
                r["video_url"] = uploaded_url_map.get(r.get("id")) or ""
                r.pop("r2_url", None)
        else:
            for r in ranked_reels:
                if r.get("id") in uploaded_url_map:
                    r["r2_url"] = r["video_url"] = uploaded_url_map[r["id"]]

        # 6. Save digest batch payload (only playable reels saved!).
        # Cross-week dedup ledger: record these reel IDs as seen for 30 days
        # so a reel that misses one week's cut cannot resurface next week.
        # Empty-save guard: if NOTHING is playable (total upload outage),
        # preserve the healthy live digest instead of clobbering it with
        # zero items — the outbox above already parked everything. P2-16:
        # write the pre-drop list with stage "publishing" so the resume
        # reuses the downloads and retries the uploads instead of re-scraping.
        if not ranked_reels:
            if getattr(config, "DIRECT_STREAM_MODE", False):
                logger.error(
                    "Zero playable reels after direct filter (previous digest: %d items); "
                    "no valid Meta CDN URLs; outbox not used in direct mode -- re-run sync to re-scrape.",
                    _digest_item_count(),
                )
                publish_set = [r for r in (publish_set or ranked_reels)]
                _write_sync_progress("publishing", {
                    "ranked": publish_set,
                    "recommended_creators": recommended_creators,
                    "downloaded_paths": {rid: str(p) for rid, p in downloaded_paths.items() if p.exists()},
                    "uploaded_url_map": uploaded_url_map,
                    **({} if all_mode else {"deficit": config.TOP_DIGEST_COUNT}),
                })
                _alert_sync_abort(
                    "zero playable reels",
                    "no valid Meta CDN URLs; outbox not used in direct mode -- re-run sync to re-scrape",
                )
                return 2
            else:
                logger.error(
                    "Zero playable reels after upload phase (previous digest: %d items); "
                    "preserving live digest, outbox holds %d for --reconcile.",
                    _digest_item_count(), len(dropped),
                )
                publish_set = [r for r in (publish_set or ranked_reels)]
                _write_sync_progress("publishing", {
                    "ranked": publish_set,
                    "recommended_creators": recommended_creators,
                    "downloaded_paths": {rid: str(p) for rid, p in downloaded_paths.items() if p.exists()},
                    "uploaded_url_map": uploaded_url_map,
                    **({} if all_mode else {"deficit": config.TOP_DIGEST_COUNT}),
                })
                _alert_sync_abort(
                    "zero playable reels",
                    f"all {len(dropped)} uploads failed - outbox preserved for reconcile",
                )
                return 2

        if getattr(config, "DIRECT_STREAM_MODE", False):
            if len(ranked_reels) < deploy_floor:
                logger.error(
                    "Direct mode: only %d playable reels (minimum %d required); "
                    "refusing to save or deploy over previous digest.",
                    len(ranked_reels), deploy_floor,
                )
                _write_sync_progress("shortfall_paused", {
                    "ranked": publish_set,
                    "recommended_creators": recommended_creators,
                    "downloaded_paths": {rid: str(p) for rid, p in downloaded_paths.items() if p.exists()},
                    "uploaded_url_map": uploaded_url_map,
                    **({} if all_mode else {"deficit": config.TOP_DIGEST_COUNT - len(ranked_reels)}),
                })
                _alert_sync_abort(
                    "direct mode shortfall",
                    f"only {len(ranked_reels)} playable reels (minimum {deploy_floor}) - checkpoint preserved for resume",
                )
                return 2
        else:
            if deploy and len(ranked_reels) < deploy_floor:
                logger.error(
                    "Only %d playable reels (minimum %d required); refusing to deploy over previous digest.",
                    len(ranked_reels), deploy_floor)
                _alert_sync_abort("deploy refused",
                                  f"only {len(ranked_reels)} playable reels (minimum {deploy_floor})")
                return 2
        extra_manifest: dict[str, Any] | None = {"budget_capped": True} if budget_capped else None
        if all_mode:
            extra_manifest = {**(extra_manifest or {}), "mode": "all"}
        ranker.save_digest_batch(ranked_reels, run_date=week_id, extra_manifest=extra_manifest)

        # Rec #3: post-publish integrity — drop reels whose keys are missing
        # on R2 so a corrupt digest never deploys. The pre-persist gate above
        # already refused short lists; a verify shrink below minimum is also
        # a refused deploy that must not overwrite the healthy live digest.
        missing_ids = [] if getattr(config, "DIRECT_STREAM_MODE", False) else _verify_digest_r2_keys(ranked_reels)
        if missing_ids:
            gone = set(missing_ids)
            logger.error("Post-publish R2 check: %d reels missing remotely; dropping: %s",
                         len(gone), ", ".join(sorted(gone)[:10]))
            kept = [r for r in ranked_reels if str(r.get("id")) not in gone]
            # Un-trust the dead URLs so the next resume re-uploads instead of
            # re-failing identically.
            for _rid in gone:
                uploaded_url_map.pop(_rid, None)
            _write_sync_progress("publishing", {
                "ranked": ranked_reels,
                "recommended_creators": recommended_creators,
                "downloaded_paths": {rid: str(p) for rid, p in downloaded_paths.items() if p.exists()},
                "uploaded_url_map": uploaded_url_map,
            })
            if deploy and len(kept) < deploy_floor:
                logger.error(
                    "Only %d playable reels after R2 verify (minimum %d required); "
                    "refusing to deploy and preserving previous digest.",
                    len(kept), deploy_floor
                )
                _alert_sync_abort(
                    "deploy refused",
                    f"only {len(kept)} playable reels after R2 verify (minimum {deploy_floor})",
                )
                return 2
            ranked_reels = kept
            ranker.save_digest_batch(ranked_reels, run_date=week_id, extra_manifest=extra_manifest)

        # B20: ledger records what SHIPPED — after the verify drop above.
        # P1-5: only ledger reels that actually shipped. The verify path
        # above already returned without saving when short, so reaching here
        # means the digest on disk is the served one.
        try:
            _record_seen_reel_ids(ranked_reels)
        except Exception as dedup_err:
            logger.warning("Failed recording seen-reel ledger: %s", dedup_err)

        # Staged work is now in the digest: clear BOTH the current-week file and
        # the older-day file this run resumed from. Leaving the latter behind made
        # every later run re-resume it and resume_pending.sh start a full
        # sync+deploy at every login.
        for done_file in {sync_checkpoint, sync_read_path}:
            try:
                done_file.unlink(missing_ok=True)
            except OSError:
                pass

        # 7. Execute 14-Day Rolling Purge (both R2 and local disk).
        # P2-12: a network loss here must never crash the run between saving
        # the digest and deploying it.
        try:
            if not getattr(config, "DIRECT_STREAM_MODE", False):
                storage_r2.purge_expired_r2_objects(max_age_days=config.RETENTION_DAYS)
                storage_r2.purge_unreferenced_r2_videos()
            storage_r2.purge_expired_local_videos(max_age_days=config.RETENTION_DAYS)
        except Exception as exc:
            logger.warning("Post-publish purge skipped: %s", exc)
    else:
        # Dry-run preview only: never persist. Saving here would clobber the
        # live digest (data/top100_digest.json + data/digests/<week>.json)
        # that the dashboard serves and that --build-only/--deploy read.
        logger.info(
            "Dry-run complete: %d reels %s; live digest left untouched.",
            len(ranked_reels), "ordered (all mode)" if all_mode else "ranked",
        )
        if all_mode:
            for r in ranked_reels[:40]:
                logger.info("  %s @%s%s ts=%s", r.get("rank_display"), r.get("creator_handle"),
                            " [suggested]" if r.get("is_recommended") else "", r.get("timestamp"))

    if dry_run:
        # Dry-run contract: zero mutations. build_site() prunes share pages /
        # thumbnails outside the passed set and rewrites data.json + archives,
        # so compiling here would destroy live assets for a mere preview.
        logger.info("Dry-run: skipping site compile; live site left untouched.")
        logger.info("Sync completed successfully! (dry-run, no artifacts written)")
        return 0

    # 8. Compile Variant 1A Static Viewer Site
    r2_index, local_index = site_builder.build_site(
        digest_data={"run_date": week_id, "items": ranked_reels,
                     **({"mode": "all"} if all_mode else {})},
        r2_uploaded_urls=uploaded_url_map if not dry_run else None,
    )

    # 9. Publish: R2 manifest (primary, app) then GitHub Pages (secondary).
    if deploy and not dry_run:
        if not _publish_digest():
            # P0-1: a failed publish must never exit 0 with a "Digest Ready"
            # email. Exit 2 means "main.py already emailed" to run_weekly.sh.
            save_last_run_info(week_id, since_timestamp=since_timestamp, kind=kind)
            _alert_sync_abort(
                "deploy failed",
                "neither the R2 manifest nor git push to gh-pages succeeded; the app still serves "
                "the previous week. Fix the R2/GitHub credentials, then run: main.py --deploy")
            return 2

    if not dry_run:
        save_last_run_info(week_id, since_timestamp=since_timestamp, kind=kind, timestamp=run_started_ts)
        should_skip_email = (
            skip_email
            or (os.getenv("SKIP_EMAIL", "").strip().lower() in ("1", "true", "yes"))
            or getattr(config, "SKIP_EMAIL", False)
        )
        if should_skip_email:
            logger.info("Sync completed successfully! Email delivery skipped (skip_email/SKIP_EMAIL). Local viewer ready at %s", local_index)
            return 0
        # 10. Send notification email confirming weekly refresh
        try:
            import notifier
            ext_cnt = sum(1 for r in ranked_reels
                          if r.get("is_external") or (all_mode and r.get("is_recommended")))
            fol_cnt = len(ranked_reels) - ext_cnt
            # Rec #6 (slim): one storage-vs-cap line so Saturday's email
            # says what shipped and what it cost. Best-effort, never fatal.
            storage_note = None
            if getattr(config, "DIRECT_STREAM_MODE", False):
                storage_note = "Direct-Meta stream mode (0 GB Cloudflare R2 used)"
            else:
                try:
                    cur_b, _ = storage_r2.get_bucket_storage_usage()
                    if cur_b >= 0:
                        quota_gb = config.R2_STORAGE_QUOTA_BYTES / 1073741824
                        storage_note = (f"R2 {cur_b / 1073741824:.2f} / {quota_gb:.0f} GB used")
                except Exception:
                    pass
            notifier.send_digest_email(
                week_id=week_id,
                count=len(ranked_reels),
                followed_count=fol_cnt,
                external_count=ext_cnt,
                top_reels=ranked_reels[:5],
                site_url=config.PAGES_BASE_URL if deploy else None,
                recommended=recommended_creators,
                target=config.digest_target(digest_mode),
                storage_note=storage_note,
            )
        except Exception as exc:
            logger.warning("Failed to send refresh confirmation email: %s", exc)

    logger.info("Sync completed successfully! Local viewer ready at %s", local_index)
    return 0


def run_expand(target_count: int = 100, deploy: bool = False) -> int:
    """
    Expand active digest by discovering N extra reels from the Reels feed.
    Preserves all existing active reels in data/top100_digest.json and R2.
    Downloads and uploads ONLY the new reels, re-ranks, rebuilds site, and deploys if requested.
    """
    try:
        with _pipeline_file_lock():
            return _run_expand(target_count, deploy)
    except PipelineBusy as exc:
        logger.error("%s; refusing to start.", exc)
        return 3


def _run_expand(target_count: int = 100, deploy: bool = False) -> int:
    """
    Expand active digest by discovering N extra reels from the Reels feed.
    Preserves all existing active reels in data/top100_digest.json and R2.
    Downloads and uploads ONLY the new reels, re-ranks, rebuilds site, and deploys if requested.
    """
    if not config.DIGEST_BATCH_FILE.exists():
        logger.error("No active digest found (%s). Run full sync first.", config.DIGEST_BATCH_FILE)
        return 1

    try:
        digest_data = json.loads(config.DIGEST_BATCH_FILE.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.error("Failed loading active digest: %s", exc)
        return 1

    existing_items: list[dict[str, Any]] = digest_data.get("items", [])
    if not existing_items:
        logger.error("Active digest has 0 items. Run full sync first.")
        return 1

    if config.digest_mode_of(digest_data) == "all":
        # An all-mode digest already holds every reel of the week; there is no
        # target to top up. Retire stale expand checkpoints so resume_pending.sh
        # does not repeat this refusal at every login.
        for stale in config.DATA_DIR.glob("expand_checkpoint_*.json"):
            _retire_sync_file(stale, "expand refused (all mode)")
        logger.error("Expand refused: the live digest is an all-reels digest (no target to fill).")
        _alert_sync_abort("expand refused (all mode)",
                          "an all-mode digest has no target; use --mode ranked for a ranked digest")
        return 2

    # An expansion belongs to the digest's week, not the calendar day it runs
    # on: R2 keys, local files, checkpoints and the pruner are all keyed on
    # run_date. Deriving from today re-points every existing reel at a key
    # that does not exist when +100 runs on a later UTC day than the sync.
    week_id = digest_data.get("run_date") or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    logger.info("Starting +%d reel expansion for week %s (deploy=%s)...", target_count, week_id, deploy)
    try:
        extractor.reset_gate()
    except Exception:
        pass

    existing_ids = {item["id"] for item in existing_items if "id" in item} | set(_load_seen_reel_ids())
    logger.info("Preserving %d existing reels from active digest without deletion.", len(existing_items))

    # Resume support: discoveries from a run killed mid-scroll (cookie death,
    # internet drop, shutdown) are checkpointed to data/expand_checkpoint_*.json.
    # Pick them up and discover only the remainder instead of starting over.
    # The checkpoint means "discovered but not yet in the digest".
    checkpoint_file = config.DATA_DIR / f"expand_checkpoint_{week_id}.json"
    read_path = checkpoint_file
    if not read_path.exists():
        older = sorted(config.DATA_DIR.glob("expand_checkpoint_*.json"))
        if older:
            logger.info(
                "No checkpoint for week %s; resuming from %s.",
                week_id, older[-1].name,
            )
            read_path = older[-1]

    def _write_checkpoint(items: list[dict[str, Any]]) -> None:
        # Envelope carries the original target and timestamp so unattended auto-resume can
        # top up correctly without being told the count again and respect TTL.
        payload = {
            "version": 1,
            "target_count": target_count,
            "reels": list(items),
            "saved_at": time.time(),
            "saved_at_utc": datetime.now(timezone.utc).isoformat(),
        }
        try:
            import atomic_io
            atomic_io.durable_write_json(checkpoint_file, payload)
        except Exception as io_err:
            logger.warning("Failed writing expand checkpoint: %s", io_err)

    progress_file = config.DATA_DIR / f"expand_progress_{week_id}.json"

    def _write_expand_progress(phase: str, done: int, total: int,
                               extra: dict[str, Any] | None = None) -> None:
        # Live lane for the dashboard progress bar (polled while running).
        # Separate from the resume checkpoint: deleted on success, and the
        # dashboard ignores files untouched for a while after a crash.
        payload = {
            "version": 1, "week_id": week_id, "target_count": target_count,
            "phase": phase, "done": done, "total": total,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        if extra:
            payload.update(extra)
        try:
            import atomic_io
            atomic_io.durable_write_json(progress_file, payload)
        except Exception as io_err:
            logger.warning("Failed writing expand progress: %s", io_err)

    def _clear_expand_progress() -> None:
        try:
            progress_file.unlink(missing_ok=True)
        except OSError:
            pass

    def _read_checkpoint(path: Path) -> tuple[list[dict[str, Any]], float]:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            _quarantine_corrupt(path, exc)
            return [], 10**6
        saved_at = data.get("saved_at") if isinstance(data, dict) else None
        if isinstance(saved_at, (int, float)) and saved_at > 0:
            age_hours = (time.time() - saved_at) / 3600.0
        else:
            try:
                age_hours = (time.time() - path.stat().st_mtime) / 3600.0
            except OSError:
                age_hours = 10**6
        raw = data.get("reels") if isinstance(data, dict) else data
        if not isinstance(raw, list):
            return [], age_hours
        return [r for r in raw if isinstance(r, dict) and r.get("id")], age_hours

    resumed: list[dict[str, Any]] = []
    if read_path.exists():
        raw_reels, age_hours = _read_checkpoint(read_path)
        if age_hours > MAX_CHECKPOINT_AGE_HOURS:
            logger.warning(
                "Ignoring stale expand checkpoint %s (%.1f hours old > %.1fh TTL); retiring it.",
                read_path.name, age_hours, MAX_CHECKPOINT_AGE_HOURS,
            )
            _retire_sync_file(read_path, "stale")
            raw_reels = []
        resumed = raw_reels
        if resumed:
            # Drop banked reels an intervening sync already integrated so a
            # resume cannot append a duplicate id to the manifest.
            before = len(resumed)
            resumed = [r for r in resumed if r.get("id") not in existing_ids]
            if len(resumed) != before:
                logger.info(
                    "Filtered %d checkpoint reel(s) already in the digest.",
                    before - len(resumed),
                )
            if resumed:
                logger.info(
                    "Resuming +%d expansion from checkpoint: %d reels already discovered.",
                    target_count, len(resumed),
                )
            else:
                logger.info("Checkpoint reels already integrated; discovering fresh reels.")
        elif not read_path.exists():
            pass  # Already unlinked above as stale
        else:
            logger.warning("Ignoring unreadable expand checkpoint: %s", read_path.name)
            # _read_checkpoint already quarantined corrupt bytes; remove the
            # unreadable file so it cannot be re-read as empty progress.
            try:
                if not list(config.DATA_DIR.glob(f"{read_path.name}.corrupt-*")):
                    _quarantine_corrupt(read_path, ValueError("unreadable checkpoint"))
                read_path.unlink(missing_ok=True)
            except OSError:
                pass
    # Writes land on the current week file; anything else is stale. Never drop
    # read_path itself until its items are integrated: a failure before the
    # first checkpoint write would otherwise lose the migrated resume.
    for stale in config.DATA_DIR.glob("expand_checkpoint_*.json"):
        if stale != checkpoint_file and stale != read_path:
            try:
                stale.unlink()
            except OSError:
                pass
    for stale_progress in config.DATA_DIR.glob("expand_progress_*.json"):
        if stale_progress != progress_file:
            try:
                stale_progress.unlink()
            except OSError:
                pass
    _write_expand_progress("discovering", len(resumed), target_count,
                             {"banked": len(resumed)})
    resumed_ids = {r["id"] for r in resumed}
    existing_ids |= resumed_ids

    fresh_so_far: list[dict[str, Any]] = []

    def _on_discovery_progress(snapshot: list[dict[str, Any]]) -> None:
        # Stream-checkpoint every 10 finds: a shutdown mid-scroll loses at most
        # the finds since the last snapshot, never the whole run.
        fresh_so_far.clear()
        fresh_so_far.extend(snapshot)
        fresh = [r for r in snapshot if r.get("id") not in resumed_ids]
        _write_checkpoint(resumed + fresh)
        _write_expand_progress("discovering", len(resumed) + len(fresh), target_count,
                               {"banked": len(resumed)})

    # 1. Extract external reels from Reels feed (topping up the checkpoint)
    external_reels: list[dict[str, Any]] = list(resumed)
    remaining = target_count - len(resumed)
    if remaining > 0:
        with extractor.InstagramSession() as session:
            sources = extractor.load_sources()
            active_sources = [s for s in sources if s.get("enabled", True)]
            try:
                fresh = extractor.extract_external_reels_from_feed(
                    session=session,
                    target_count=remaining,
                    existing_ids=existing_ids,
                    active_sources=active_sources,
                    on_progress=_on_discovery_progress,
                )
                external_reels += [r for r in fresh if r.get("id") not in resumed_ids]
            except extractor.CookieExpiredException as exc:
                partial = getattr(exc, "partial", None) or fresh_so_far
                salvaged = [r for r in partial if isinstance(r, dict) and r.get("id") not in resumed_ids]
                checkpoint = resumed + salvaged
                if checkpoint:
                    _write_checkpoint(checkpoint)
                    logger.warning(
                        "Cookie expired during external discovery; checkpointed %d reels (%d resumed, %d new) for resume.",
                        len(checkpoint), len(resumed), len(salvaged),
                    )
                else:
                    logger.warning("Cookie expired during external discovery: %s", exc)
                try:
                    import notifier
                    notifier.send_cookie_alert_email()
                except Exception as alert_err:
                    logger.warning("Failed to send cookie alert email: %s", alert_err)
                try:
                    local_server.raise_cookie_attention(
                        pipeline="expand",
                        reason="Instagram session expired during +100 discovery",
                    )
                except Exception as popup_err:
                    logger.warning("Failed raising cookie attention popup: %s", popup_err)
                return 2
            except extractor.InstagramBlocked as exc:
                _alert_sync_abort("instagram challenge-gated (expand)", str(exc))
                try:
                    local_server.raise_cookie_attention(pipeline="expand", reason="Instagram gate during +100 discovery")
                except Exception as popup_err:
                    logger.warning("Failed raising cookie attention popup: %s", popup_err)
                return 2
            except Exception as exc:
                # Internet drop, browser crash, etc: salvage whatever was found
                # (exception partials, else the last progress snapshot) so the
                # next +100 resumes instead of restarting. No cookie mail here:
                # this path is not a cookie diagnosis.
                partial = getattr(exc, "partial", None) or fresh_so_far
                salvaged = [r for r in partial if isinstance(r, dict) and r.get("id") not in resumed_ids]
                if salvaged:
                    _write_checkpoint(resumed + salvaged)
                    logger.warning(
                        "Discovery interrupted (%s); checkpointed %d reels for resume.",
                        exc, len(resumed) + len(salvaged),
                    )
                else:
                    logger.error("Failed discovering external reels: %s", exc)
                return 2
    else:
        logger.info(
            "Checkpoint already covers +%d target; integrating %d resumed reels without new discovery.",
            target_count, len(resumed),
        )

    if not external_reels:
        logger.warning("No new external reels could be extracted from feed.")
        return 2

    logger.info(
        "Expanded with %d new external reels (%d resumed from checkpoint).",
        len(external_reels), len(resumed),
    )

    # Persist everything discovered before downloads start: a shutdown or crash
    # during the (long) download/upload phase still resumes instead of losing
    # the discoveries. Cleared below once reels reach the digest.
    _write_checkpoint(external_reels)
    _write_expand_progress("downloading", 0, len(external_reels))

    # 2. Download and upload ONLY the newly discovered reels.
    # Append-only invariance: existing items keep their ranks AND their R2
    # keys forever. New reels are downloaded to rank-stable temp names first;
    # final ranks (and hence R2 keys) are assigned only after filtering out
    # failed downloads, so keys always match the digest manifest.
    week_videos_dir = config.VIDEOS_DIR / week_id
    week_videos_dir.mkdir(parents=True, exist_ok=True)
    for stale in week_videos_dir.glob("_pending_*.mp4"):
        try:
            stale.unlink()
        except OSError:
            pass
    existing_r2_keys = set() if getattr(config, "DIRECT_STREAM_MODE", False) else storage_r2.get_existing_r2_keys(f"videos/{week_id}/")

    uploaded_url_map: dict[str, str] = {}
    from urllib.parse import quote as _urlquote
    if getattr(config, "DIRECT_STREAM_MODE", False):
        carried_over_count = 0
        for item in existing_items:
            rid = item.get("id")
            if not rid:
                continue
            cand = site_builder._pick_playable(item)
            if cand:
                uploaded_url_map[rid] = cand
                carried_over_count += 1
            else:
                logger.debug(
                    "Direct mode expand carryover: existing item %s unplayable. video_cdn_url=%r, video_url=%r",
                    rid, item.get("video_cdn_url"), item.get("video_url")
                )
        logger.warning(
            "Direct mode expand: carried over %d validated CDN URLs for existing items. "
            "Note: Expand cannot refresh expired Meta CDN URLs without re-scraping; run a full sync if URLs are expired.",
            carried_over_count,
        )
    else:
        for item in existing_items:
            rid = item.get("id")
            if rid:
                r2_url = item.get("r2_url") or item.get("video_url") or (
                    f"{config.R2_PUBLIC_DOMAIN}/videos/{week_id}/{item.get('rank', 1):02d}_"
                    f"{_urlquote(_safe_component(item.get('creator_handle'), 'creator'), safe='')}_"
                    f"{_urlquote(_safe_component(rid, 'reel'), safe='')}.mp4"
                )
                uploaded_url_map[rid] = r2_url

    def _pending_path(reel: dict[str, Any]) -> Path:
        return week_videos_dir / (
            f"_pending_{_urlquote(_safe_component(reel['creator_handle'], 'creator'), safe='')}_"
            f"{_urlquote(_safe_component(reel['id'], 'reel'), safe='')}.mp4"
        )

    def _final_name(reel: dict[str, Any], rank_num: int) -> str:
        return (f"{rank_num:02d}_{_urlquote(_safe_component(reel['creator_handle'], 'creator'), safe='')}_"
                f"{_urlquote(_safe_component(reel['id'], 'reel'), safe='')}.mp4")

    def download_new_reel(reel: dict[str, Any]) -> dict[str, Any] | None:
        tmp_path = _pending_path(reel)
        if not (tmp_path.exists() and tmp_path.stat().st_size > 0):
            res = extractor.download_reel_video(
                reel["url"],
                tmp_path,
                video_cdn_url=reel.get("video_cdn_url"),
            )
            if isinstance(res, tuple):
                success, discovered = res[0], res[1]
            else:
                success, discovered = bool(res), ""
            if not success:
                logger.warning("Skipping failed download for expanded reel %s", reel["id"])
                return None
            if discovered and not reel.get("video_cdn_url"):
                reel["video_cdn_url"] = discovered
        return reel

    with ThreadPoolExecutor(max_workers=4) as executor:
        futures = [executor.submit(download_new_reel, r) for r in external_reels]
        downloaded: list[dict[str, Any]] = []
        download_done = 0
        for f in as_completed(futures):
            try:
                res = f.result()
                if res is not None:
                    downloaded.append(res)
            except Exception as exc:
                logger.warning("Error downloading expanded reel: %s", exc)
            download_done += 1
            _write_expand_progress("downloading", download_done, len(external_reels))

    # Restore discovery order, then assign ranks after the highest existing
    # rank. The sync drops unplayables without renumbering, so len()+1 can
    # collide with a surviving rank (e.g. ranks [1,2,4] + len-based 4).
    order = {id(r): i for i, r in enumerate(external_reels)}
    downloaded.sort(key=lambda r: order.get(id(r), 0))
    _base_rank = max([int(i.get("rank") or 0) for i in existing_items] + [len(existing_items)])
    for offset, reel in enumerate(downloaded):
        rank_num = _base_rank + 1 + offset
        reel["rank"] = rank_num
        reel["rank_display"] = f"#{rank_num:02d}"
        filename = _final_name(reel, rank_num)
        final_path = week_videos_dir / filename
        tmp_path = _pending_path(reel)
        try:
            if final_path.exists() and final_path.stat().st_size > 0:
                tmp_path.unlink(missing_ok=True)
            else:
                tmp_path.rename(final_path)
        except OSError as exc:
            logger.warning("Skipping expanded reel %s (rename failed): %s", reel["id"], exc)
            reel["rank"] = 0

    downloadable = [r for r in downloaded if r.get("rank")]
    # Re-compact ranks in case a rename failed above (keeps numbering gapless).
    for offset, reel in enumerate(downloadable):
        rank_num = _base_rank + 1 + offset
        if reel["rank"] != rank_num:
            old = week_videos_dir / _final_name(reel, reel["rank"])
            new = week_videos_dir / _final_name(reel, rank_num)
            try:
                old.rename(new)
            except OSError:
                pass
            reel["rank"] = rank_num
            reel["rank_display"] = f"#{rank_num:02d}"

    def upload_new_reel(reel: dict[str, Any]) -> tuple[str, str, dict[str, Any]]:
        if getattr(config, "DIRECT_STREAM_MODE", False):
            cand = site_builder._pick_playable(reel)
            if cand:
                return (reel["id"], cand, reel)
            return (reel["id"], "", reel)
        filename = _final_name(reel, reel["rank"])
        public_url = storage_r2.upload_reel_to_r2(
            week_videos_dir / filename,
            week_id=week_id,
            key_name=filename,
            existing_keys=existing_r2_keys,
        )
        return (reel["id"], public_url, reel)

    if config.R2_ACCOUNT_ID and config.R2_PUBLIC_DOMAIN and not getattr(config, "DIRECT_STREAM_MODE", False):
        new_bytes = 0
        for r in downloadable:
            try:
                new_bytes += (week_videos_dir / _final_name(r, r["rank"])).stat().st_size
            except OSError:
                pass
        if new_bytes and not storage_r2.check_preflight_quota(estimated_new_bytes=new_bytes):
            logger.error("Expand aborted: batch would breach the R2 safety quota.")
            return 1

    new_ranked: list[dict[str, Any]] = []
    _write_expand_progress("uploading", 0, max(1, len(downloadable)))
    with ThreadPoolExecutor(max_workers=4) as executor:
        futures = [executor.submit(upload_new_reel, r) for r in downloadable]
        upload_done = 0
        for f in as_completed(futures):
            try:
                rid, pub_url, reel_obj = f.result()
                if pub_url:
                    uploaded_url_map[rid] = pub_url
                    if not getattr(config, "DIRECT_STREAM_MODE", False):
                        reel_obj["r2_url"] = pub_url
                    reel_obj["video_url"] = pub_url
                    new_ranked.append(reel_obj)
                else:
                    logger.warning("Skipping unplayable expanded reel %s", rid)
            except Exception as exc:
                logger.warning("Error uploading expanded reel: %s", exc)
            upload_done += 1
            _write_expand_progress("uploading", upload_done, max(1, len(downloadable)))

    new_ranked.sort(key=lambda r: r.get("rank", 9999))
    new_ids = {r["id"] for r in new_ranked if r.get("id")}

    if getattr(config, "DIRECT_STREAM_MODE", False):
        playable_existing = []
        dropped_existing = []
        for reel in existing_items:
            cand = site_builder._pick_playable(reel, extra=uploaded_url_map.get(reel.get("id") or ""))
            if cand:
                reel["video_url"] = cand
                reel.pop("r2_url", None)
                reel["playable"] = True
                playable_existing.append(reel)
            else:
                # AUDIT-009: preserve expired existing items as metadata (playable: False) instead of deleting
                reel["playable"] = False
                dropped_existing.append(reel.get("id"))
                playable_existing.append(reel)

        if dropped_existing:
            logger.warning(
                "Direct mode expand: marked %d expired existing reels as unplayable (preserved in digest): %s",
                len(dropped_existing), dropped_existing[:10]
            )

        playable_new = []
        dropped_new = []
        for reel in new_ranked:
            cand = site_builder._pick_playable(reel, extra=uploaded_url_map.get(reel.get("id") or ""))
            if cand:
                reel["video_url"] = cand
                reel.pop("r2_url", None)
                reel["playable"] = True
                playable_new.append(reel)
            else:
                dropped_new.append(reel.get("id"))

        if dropped_new:
            logger.warning(
                "Direct mode expand: dropping %d unplayable new reels with invalid Meta CDN URL: %s",
                len(dropped_new), dropped_new[:10]
            )

        combined_items = playable_existing + playable_new

        # AUDIT-009: Pre-save count check against MIN_DEPLOY_ITEMS
        if len(combined_items) < MIN_DEPLOY_ITEMS:
            _write_checkpoint(new_ranked)
            logger.error(
                "Refusing to clobber digest: combined items %d < minimum required %d.",
                len(combined_items), MIN_DEPLOY_ITEMS
            )
            return 2

        # AUDIT-054: Accurate post-filter log arithmetic
        logger.info(
            "Expansion successfully integrated: %d existing (%d expired marked unplayable) + %d new = %d total reels.",
            len(playable_existing), len(dropped_existing), len(playable_new), len(combined_items)
        )
    else:
        combined_items = existing_items + new_ranked
        logger.info(
            "Expansion successfully integrated: %d existing + %d new = %d total reels.",
            len(existing_items), len(new_ranked), len(combined_items)
        )

    # 3. Save combined digest payload
    ranker.save_digest_batch(combined_items, run_date=week_id)

    # AUDIT-054: Checkpoint leftover derived from POST-filter combined items intersected with new_ids
    integrated_ids = {r["id"] for r in combined_items if r.get("id") and r.get("id") in new_ids and r.get("playable", True)}
    leftover = [r for r in external_reels if r.get("id") not in integrated_ids]
    if leftover:
        _write_checkpoint(leftover)
        logger.warning(
            "%d reels failed download/upload; kept in checkpoint for the next +100.",
            len(leftover),
        )
    else:
        # Everything integrated: drop every expand checkpoint so a stranded
        # older file cannot present as a live STUCK job at the next login.
        for done_file in config.DATA_DIR.glob("expand_checkpoint_*.json"):
            try:
                done_file.unlink(missing_ok=True)
            except OSError:
                pass

    # 4. Rebuild static site
    _write_expand_progress("finalizing", 1, 1)
    site_builder.build_site(
        digest_data={"run_date": week_id, "items": combined_items},
        r2_uploaded_urls=uploaded_url_map,
    )

    # 5. Deploy to GitHub Pages if requested (same viability gate as sync:
    # never push a shrunken digest over a healthy one).
    if deploy:
        if len(combined_items) < MIN_DEPLOY_ITEMS:
            logger.error(
                "Only %d reels after expansion (minimum %d required); "
                "refusing to deploy over previous digest.",
                len(combined_items), MIN_DEPLOY_ITEMS,
            )
            _clear_expand_progress()
            return 2
        if not _publish_digest():
            _alert_sync_abort("deploy failed", "expand: R2 manifest and gh-pages push both failed")
            return 2

    _clear_expand_progress()
    return 0


def _estimate_run(since_ts_override: int | None = None) -> int:
    """Read-only pre-flight estimate: project R2 usage for the next digest."""
    if getattr(config, "DIRECT_STREAM_MODE", False):
        print("Direct-Meta Stream Mode is ACTIVE: zero bytes used in Cloudflare R2 (no cloud storage).")
        return 0
    batch_bytes = storage_r2.estimate_weekly_batch_bytes()
    current_bytes, count = storage_r2.get_bucket_storage_usage()
    if current_bytes < 0:
        logger.error("Cannot verify R2 usage (outage?); estimate unavailable.")
        return 1
    try:
        all_video_keys = storage_r2.get_existing_r2_keys("videos/")
        logger.info("Pre-upload purge scope: %d previous-week keys would be deleted before upload.",
                    len(all_video_keys))
    except Exception:
        pass
    quota = config.R2_STORAGE_QUOTA_BYTES
    _target = config.digest_target()
    print(f"Estimated batch : {batch_bytes / 1073741824:.2f} GB "
          f"({_target if _target is not None else 'natural count, all-mode'} reels)")
    print(f"R2 current     : {current_bytes / 1073741824:.2f} GB ({count} objects)")
    print(f"Quota (safety) : {quota / 1073741824:.2f} GB")
    projected = current_bytes + batch_bytes
    fits_raw = projected < quota
    print(f"Without purge  : {projected / 1073741824:.2f} GB -> {'FITS' if fits_raw else 'EXCEEDS quota'}")
    print("With pre-upload purge: previous weeks are deleted before upload, so the "
          "new batch does not overlap with older feed videos in R2.")
    return 0 if fits_raw else 1


def _build_only(deploy: bool = False) -> int:
    """Compile the static site from the live digest batch (lock must be held)."""
    site_builder.build_site()
    if deploy:
        return _deploy_only()
    return 0


def _deploy_only() -> int:
    """Deploy the compiled site to GitHub Pages and Cloudflare R2 (lock must be held)."""
    if getattr(config, "DIRECT_STREAM_MODE", False):
        count = 0
        manifest_mode = _live_digest_mode()
        try:
            m_path = config.direct_manifest_file()
            if m_path.exists():
                payload = json.loads(m_path.read_text(encoding="utf-8"))
                items = payload.get("items", []) if isinstance(payload, dict) else []
                count = len(items)
                manifest_mode = config.digest_mode_of(payload)
        except Exception as exc:
            logger.error("Failed reading direct manifest for deploy check: %s", exc)
            return 2
        floor = _min_deploy_items(manifest_mode)
        if count < floor:
            logger.error(
                "Direct manifest has %d items (< minimum %d required); refusing to deploy over previous digest.",
                count, floor,
            )
            return 2
    else:
        floor = _min_deploy_items(_live_digest_mode())
        if _digest_item_count() < floor:
            logger.error(
                "Digest has fewer than %d items; refusing to deploy over the previous digest.",
                floor,
            )
            return 2
    return 0 if _publish_digest() else 1


def cleanup_transient_checkpoints(week_id: str | None = None) -> None:
    """Retire transient checkpoint and progress files created during an aborted run."""
    try:
        w = week_id or datetime.now(timezone.utc).strftime("%Y-%m-%d")
        for pat in (f"sync_progress_{w}.json", f"expand_checkpoint_{w}.json", f"expand_progress_{w}.json"):
            f = config.DATA_DIR / pat
            if f.exists():
                logger.info("Retiring transient checkpoint on interruption: %s", f.name)
                _retire_sync_file(f, "interrupted")
    except Exception as exc:
        logger.debug("Failed cleaning transient checkpoints: %s", exc)


def main() -> int:
    try:
        return _main_inner()
    except KeyboardInterrupt:
        logger.warning("\n[Instagram Digest] Process interrupted by user (SIGINT).")
        cleanup_transient_checkpoints()
        return 130


def _main_inner() -> int:
    import signal

    def _sigterm_handler(signum, frame):
        logger.warning("\n[Instagram Digest] Process terminated (SIGTERM).")
        cleanup_transient_checkpoints()
        sys.exit(143)

    try:
        signal.signal(signal.SIGTERM, _sigterm_handler)
    except (ValueError, AttributeError):
        pass

    parser = argparse.ArgumentParser(description=f"Instagram Digest v{config.APP_VERSION} — Weekly High-Signal Reel Curator")
    parser.add_argument("--sync", action="store_true", help="Run full weekly extraction, ranking, and sync")
    parser.add_argument("--ad-hoc", action="store_true", help="Run ad-hoc midweek sync picking reels between now and the last run timestamp")
    parser.add_argument("--expand", type=int, default=0, help="Expand active digest with N new external reels from Reels feed")
    parser.add_argument("--serve", action="store_true", help="Run local dashboard HTTP server on port 8080")
    parser.add_argument("--port", type=int, default=8080, help="Port for local server (default: 8080)")
    parser.add_argument("--sync-following", action="store_true", help="Force sync followed creators from Chrome session")
    parser.add_argument("--build-only", action="store_true", help="Compile static site using existing digest data")
    parser.add_argument("--deploy", action="store_true", help="Deploy compiled site to GitHub Pages")
    parser.add_argument("--dry-run", action="store_true", help="Simulate pipeline without downloading or uploading videos")
    parser.add_argument("--estimate", action="store_true", help="Read-only R2 usage projection for the next digest (no downloads/uploads/purges)")
    parser.add_argument("--force", action="store_true", help="Override the post-mass-follow cooldown guard (fresh-account protection)")
    parser.add_argument("--limit-per-creator", type=int, default=15, help="Max candidate reels per creator (default: 15; all mode reads up to this many from the first grid page, ranked mode at most 5/creator, 6 for food)")
    parser.add_argument("--mode", dest="digest_mode", choices=config.DIGEST_MODES, default=None,
                        help="Digest selection mode: 'all' = every reel in the window, grouped by creator "
                             "in channel-list order (oldest first), suggested creators last; 'ranked' = legacy "
                             "fair-share Top-N. Default: DIGEST_MODE config (all).")
    parser.add_argument("--reconcile", nargs="?", const="", default=None, metavar="WEEK",
                        help="Finish parked uploads for WEEK (default: live digest week) without touching Instagram")
    parser.add_argument("--days-back", type=int, default=7, help="Candidate publication window in days (default: 7)")
    parser.add_argument("--resume", action="store_true", help="Resume an interrupted or shortfall-paused sync run")
    parser.add_argument("--skip-email", action="store_true", help="Run pipeline but skip sending email notifications")
    parser.add_argument("--lock-status", action="store_true", help="Show which process holds data/.pipeline.lock, if any (read-only)")
    parser.add_argument("--import-following", nargs="?", const="", default=None, metavar="FILE",
                        help="Additively import followed channels (via Playwright browser login or export FILE)")
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--cookie-free", action="store_true", default=None,
                            help="Force cookie-free anonymous operation (no cookies or account login used)")
    mode_group.add_argument("--use-cookies", action="store_true", default=None,
                            help="Force authenticated cookie-based operation (using cookies.json/cookies.txt)")
    args = parser.parse_args()

    # Disable emails if --skip-email or --dry-run is specified
    if args.skip_email or args.dry_run:
        os.environ["SKIP_EMAIL"] = "1"
        setattr(config, "SKIP_EMAIL", True)
        logger.info("Email notifications disabled for this run (dry_run=%s, skip_email=%s).", args.dry_run, args.skip_email)

    # Resolve cookie-free mode: CLI flag > config.COOKIE_FREE_MODE
    if args.cookie_free:
        cookie_free = True
        mode_source = "--cookie-free"
    elif args.use_cookies:
        cookie_free = False
        mode_source = "--use-cookies"
    else:
        cookie_free = bool(config.COOKIE_FREE_MODE)
        mode_source = f"config.COOKIE_FREE_MODE (default={config.COOKIE_FREE_MODE})"
    logger.info("Pipeline mode: %s (source: %s)", "cookie-free" if cookie_free else "cookie-based", mode_source)
    logger.info("DIRECT_STREAM_MODE=%s (env %s)", config.DIRECT_STREAM_MODE, os.getenv("DIRECT_STREAM_MODE", "<unset; branch default>"))
    digest_mode = args.digest_mode or config.DIGEST_MODE
    logger.info("Digest mode: %s (source: %s)", digest_mode,
                "--mode" if args.digest_mode else f"config.DIGEST_MODE (default={config.DIGEST_MODE})")

    # Additive interactive following onboarding import
    if args.import_following is not None:
        import interactive_onboarding
        file_arg = args.import_following if args.import_following else None
        return interactive_onboarding.run_interactive_cli(source_file=file_arg)

    # Lock-holder readout: read-only, never touches the lock itself.
    if args.lock_status:
        holder = lock_holder_info()
        if holder:
            print(f"LOCKED by pid {holder['pid']} since {holder.get('started_at', '?')}: {holder.get('cmd', '?')}")
        else:
            print("FREE: no live pipeline holds data/.pipeline.lock.")
        return 0

    # Reconcile mode: finish parked uploads, zero Meta access (safe on any
    # network). Runs before everything else and never scrapes.
    if args.reconcile is not None:
        return run_reconcile(args.reconcile or None, deploy=args.deploy)

    # Expand mode
    if args.expand != 0:
        if cookie_free:
            logger.error("--expand (feed discovery) requires an authenticated account. Disable cookie-free mode to expand.")
            _alert_sync_abort("expand refused (cookie-free)",
                              "--expand feed discovery requires an authenticated account")
            return 2
        if args.expand < 0:
            parser.error("--expand requires a positive reel count")
        return run_expand(target_count=args.expand, deploy=args.deploy)

    # Pre-flight estimate (read-only): project R2 usage for the upcoming
    # digest without downloading or mutating anything. Purely advisory.
    if args.estimate:
        return _estimate_run(since_ts_override=None)

    # Serve mode
    if args.serve:
        local_server.run_local_server(port=args.port)
        return 0

    # Sync following on-demand
    if args.sync_following:
        if cookie_free:
            logger.error("Following sync requires an authenticated account. Disable cookie-free mode or omit --sync-following.")
            _alert_sync_abort("sync-following refused (cookie-free)",
                              "--sync-following requires an authenticated account")
            return 2
        extractor.sync_following_accounts(force=True)
        return 0

    # Build only mode (digest-mutating: reads the live batch while sync/expand
    # may rewrite it — hold the same cross-process lock).
    if args.build_only:
        try:
            with _pipeline_file_lock():
                return _build_only(deploy=args.deploy)
        except PipelineBusy as exc:
            logger.error("%s; refusing to start.", exc)
            return 3

    # Deploy only mode
    if args.deploy and not args.sync and not args.ad_hoc:
        try:
            with _pipeline_file_lock():
                return _deploy_only()
        except PipelineBusy as exc:
            logger.error("%s; refusing to start.", exc)
            return 3

    days_back = args.days_back
    since_ts = None
    last_run = get_last_run_info()
    # Ad-hoc runs narrow the window but must not shorten the NEXT weekly run:
    # only anchor to a previous WEEKLY run (kind tag, F20). An ad-hoc success
    # would otherwise shrink Friday's digest to "since the ad-hoc".
    anchorable = last_run and last_run.get("kind", "weekly") != "ad-hoc"
    if args.ad_hoc or (anchorable and "timestamp" in (last_run or {}) and args.days_back == 7):
        if last_run and "timestamp" in last_run:
            elapsed = time.time() - last_run["timestamp"]
            if 3600 <= elapsed <= 7 * 86400:
                since_ts = int(last_run["timestamp"])
                days_back = max(1, int(round(elapsed / 86400.0)))
                logger.info("Anchor to last run: picking reels between %s (~%d days ago) and now",
                            last_run.get("last_run_utc"), days_back)
        elif args.ad_hoc:
            logger.info("Ad-hoc run: no previous run timestamp stored; defaulting to %d days back", days_back)

    # Default to running full sync (or when --sync or --ad-hoc is specified).
    # The follow-cooldown guard refuses fresh-account follow-then-scrape
    # bursts unless --force overrides it. Resumes are exempt: banked work
    # must always be allowed to complete. In cookie-free mode, there is no
    # account identity to protect, so cooldown and trust warming are bypassed.
    if not cookie_free:
        if not args.resume and not _check_follow_cooldown(force=args.force):
            _alert_sync_abort(
                "follow cooldown active",
                "recent mass-follow burst; refusing scrape. Re-run with --force to override.")
            return 2
        if _trust_warming_active():
            logger.info("Trust warming active: doubling creator/enrich pacing for the young account.")
        _apply_trust_warming_pacing()
    return run_full_sync(
        dry_run=args.dry_run,
        deploy=args.deploy,
        days_back=days_back,
        limit_per_creator=args.limit_per_creator,
        since_timestamp=since_ts,
        resume=args.resume,
        kind="ad-hoc" if args.ad_hoc else "weekly",
        cookie_free=cookie_free,
        force=args.force,
        skip_email=args.skip_email,
        digest_mode=digest_mode,
    )


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n[Instagram Digest] Process interrupted by user (SIGINT).")
        cleanup_transient_checkpoints()
        sys.exit(130)
