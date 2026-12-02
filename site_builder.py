"""
site_builder.py — Compiles static HTML5/CSS/JS viewer and deploys to GitHub Pages (gh-pages branch).
"""

from __future__ import annotations

import hashlib
import html
import json
import logging
import os
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader

import atomic_io
import config
try:
    import storage_r2
except ImportError:
    storage_r2 = None  # type: ignore[assignment]

logger = logging.getLogger("InstagramDigest.SiteBuilder")
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")


def _safe_component(value, fallback):
    """Mirror of main._safe_component (kept local: main imports this module)."""
    import re as _re
    s = _re.sub(r"[^A-Za-z0-9._-]", "", str(value or "")).strip(".")
    return s or fallback


def _prune_site_assets(current_ids: set[str], keep_week_ids: set[str]) -> None:
    """Prune stale share pages, thumbnails, and archives no longer in current retention window."""
    share_dir = config.SITE_DIR / "share"
    if share_dir.exists():
        for f in share_dir.glob("*.html"):
            if f.stem not in current_ids:
                f.unlink(missing_ok=True)

    thumb_dir = config.SITE_DIR / "thumbnails"
    if thumb_dir.exists():
        for f in thumb_dir.glob("*.jpg"):
            stem = f.stem
            if stem.endswith("_portrait"):
                stem = stem[: -len("_portrait")]
            if stem not in current_ids:
                f.unlink(missing_ok=True)

    archive_dir = config.SITE_DIR / "archive"
    if archive_dir.exists():
        for f in archive_dir.glob("*.html"):
            wk = f.stem.replace("local_", "")
            if wk not in keep_week_ids:
                f.unlink(missing_ok=True)


def is_direct_stream_url(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    value = value.strip()
    if not value:
        return False
    try:
        from urllib.parse import urlparse
        parsed = urlparse(value)
        host = (parsed.hostname or "").lower()
        return parsed.scheme == "https" and any(
            host == domain or host.endswith(f".{domain}")
            for domain in ("fbcdn.net", "cdninstagram.com")
        )
    except ValueError:
        return False


def _pick_playable(reel: dict[str, Any], extra: str = "") -> str:
    """Return first valid direct stream URL for reel among (extra, video_cdn_url, video_url)."""
    r2_dom = (getattr(config, "R2_PUBLIC_DOMAIN", "") or "").rstrip("/")
    for cand in (extra, reel.get("video_cdn_url"), reel.get("video_url")):
        if isinstance(cand, str) and (not r2_dom or r2_dom not in cand) and is_direct_stream_url(cand):
            return cand
    return ""


def write_direct_manifest(
    items: list[dict[str, Any]],
    week_id: str | None = None,
    run_date: str | None = None,
    output_path: Path | None = None,
    extra_manifest: dict[str, Any] | None = None,
) -> Path:
    """Pure writer for the zero-cloud / direct-meta manifest (data_direct.json).

    Never calls S3 or prunes assets. Sets video_url to the validated Meta CDN URL
    (or item's direct stream URL), removes r2_url, preserves canonical URL and
    size_bytes, drops unplayable items, and writes atomically.
    """
    effective_week = week_id or run_date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if output_path is None:
        output_path = config.direct_manifest_file()
    output_path.parent.mkdir(parents=True, exist_ok=True)

    direct_items: list[dict[str, Any]] = []
    blanked_ids: list[str] = []
    r2_dom = (getattr(config, "R2_PUBLIC_DOMAIN", "") or "").rstrip("/")
    thumb_dir = output_path.parent / "thumbnails"
    pages_base = (getattr(config, "PAGES_BASE_URL", "") or "").rstrip("/")

    for item in items:
        it = dict(item)
        raw_id = it.get("id")
        reel_id = str(raw_id).strip() if raw_id is not None and not isinstance(raw_id, bool) else ""
        if not reel_id:
            blanked_ids.append("missing-id")
            continue

        candidate = _pick_playable(it)
        if not candidate:
            logger.debug(
                "write_direct_manifest: reel %s dropped (unplayable). video_cdn_url=%r, video_url=%r",
                reel_id,
                it.get("video_cdn_url"),
                it.get("video_url"),
            )
            blanked_ids.append(reel_id)
            continue

        it["video_url"] = candidate
        it.pop("r2_url", None)
        it.pop("local_url", None)
        it.pop("video_cdn_url", None)

        it["url"] = f"https://www.instagram.com/reel/{reel_id}/"

        if pages_base:
            thumb_file = thumb_dir / f"{reel_id}.jpg"
            portrait_file = thumb_dir / f"{reel_id}_portrait.jpg"
            # Prioritize vertical 9:16 portrait for mobile app reel cards & grid gallery
            if portrait_file.exists():
                it["thumbnail"] = f"{pages_base}/thumbnails/{reel_id}_portrait.jpg"
                it["poster"] = f"{pages_base}/thumbnails/{reel_id}_portrait.jpg"
            elif thumb_file.exists():
                it["thumbnail"] = f"{pages_base}/thumbnails/{reel_id}.jpg"
                it["poster"] = f"{pages_base}/thumbnails/{reel_id}.jpg"
            else:
                it["thumbnail"] = f"{pages_base}/apple-touch-icon.png"
                it["poster"] = it["thumbnail"]

        try:
            raw_sz = it.get("size_bytes")
            if raw_sz is not None and not isinstance(raw_sz, bool):
                sb = int(raw_sz)
                if sb > 0:
                    it["size_bytes"] = sb
                else:
                    it.pop("size_bytes", None)
            else:
                it.pop("size_bytes", None)
        except (TypeError, ValueError):
            it.pop("size_bytes", None)

        direct_items.append(it)

    if blanked_ids:
        logger.warning(
            "write_direct_manifest: %d/%d reels blanked (no valid direct Meta URL): %s",
            len(blanked_ids),
            len(items),
            blanked_ids[:10],
        )

    now_iso = datetime.now(timezone.utc).isoformat()
    payload: dict[str, Any] = {
        "schema_version": 2,
        "channel": "direct",
        "run_date": effective_week,
        "created_at": now_iso,
        "generated_at": now_iso,
        "count": len(direct_items),
        "items": direct_items,
    }
    if extra_manifest:
        _RESERVED = {"schema_version", "channel", "run_date", "created_at", "generated_at", "count", "items"}
        for k, v in extra_manifest.items():
            if k in _RESERVED:
                logger.warning("write_direct_manifest: refusing to overwrite reserved key %s", k)
                continue
            payload[k] = v

    atomic_io.durable_write_json(output_path, payload)
    logger.info("Saved direct manifest (%d items) to %s", len(direct_items), output_path)
    return output_path


def _direct_deploy_floor(payload: Any) -> int:
    """Pages deploy floor for a direct manifest: 60% of TOP_DIGEST_COUNT for
    ranked digests, any non-empty digest for all-mode (natural count)."""
    import math
    target = config.digest_target(config.digest_mode_of(payload))
    return 1 if target is None else math.ceil(0.6 * target)


def build_site(
    digest_data: dict[str, Any] | None = None,
    r2_uploaded_urls: dict[str, str] | None = None,
) -> tuple[Path, Path]:
    """
    Renders Variant 1A static site:
    - site/index.html (with Cloudflare R2 streaming URLs for GitHub Pages)
    - site/local_index.html (with local disk video URLs for local dashboard)
    """
    if not digest_data:
        if config.DIGEST_BATCH_FILE.exists():
            try:
                digest_data = json.loads(config.DIGEST_BATCH_FILE.read_text(encoding="utf-8"))
            except Exception as exc:
                # Torn batch must never kill the build: quarantine for
                # forensics and fall back to an empty digest (PY-P1-4).
                try:
                    from datetime import datetime as _dt, timezone as _tz
                    ts = _dt.now(_tz.utc).strftime("%Y%m%dT%H%M%SZ")
                    backup = config.DIGEST_BATCH_FILE.with_name(
                        f"{config.DIGEST_BATCH_FILE.name}.corrupt-{ts}")
                    backup.write_bytes(config.DIGEST_BATCH_FILE.read_bytes())
                    logger.warning("Quarantined corrupt %s to %s: %s",
                                   config.DIGEST_BATCH_FILE, backup, exc)
                except Exception:
                    logger.warning("Unreadable %s; building empty site: %s",
                                   config.DIGEST_BATCH_FILE, exc)
                digest_data = {"run_date": datetime.now(timezone.utc).strftime("%Y-%m-%d"), "items": []}
        else:
            digest_data = {"run_date": datetime.now(timezone.utc).strftime("%Y-%m-%d"), "items": []}

    # Work on copies: annotating items with URLs must never mutate the caller's digest.
    pristine = [dict(i) for i in digest_data.get("items", [])]
    raw_items = [dict(i) for i in digest_data.get("items", [])]
    week_id = digest_data.get("run_date", datetime.now(timezone.utc).strftime("%Y-%m-%d"))
    digest_mode = config.digest_mode_of(digest_data)

    env = Environment(
        loader=FileSystemLoader(str(config.TEMPLATES_DIR)),
        autoescape=True,
    )
    template = env.get_template("viewer.html")

    # Build R2 items (for GitHub Pages deployment)
    r2_items = []
    local_items = []
    url_map = r2_uploaded_urls or {}
    for item in raw_items:
        if r2_uploaded_urls is not None and item.get("id") not in url_map:
            continue  # never render a card we cannot play

        r2_item = dict(item)
        local_item = dict(item)

        # Video URL resolution
        video_filename = (
            f"{item.get('rank', 1):02d}_"
            f"{_safe_component(item.get('creator_handle'), 'creator')}_"
            f"{_safe_component(item.get('id'), 'reel')}.mp4"
        )
        # Prefer the persisted object URL (written at upload time); the derived
        # name is a last resort for legacy digests that predate it.
        r2_dom = "" if getattr(config, "DIRECT_STREAM_MODE", False) else (getattr(config, "R2_PUBLIC_DOMAIN", "") or "").rstrip("/")
        r2_url = url_map.get(item.get("id")) or item.get("r2_url") or (
            f"{r2_dom}/videos/{week_id}/{video_filename}" if r2_dom else ""
        )
        local_url = f"/videos/{week_id}/{video_filename}"

        r2_item["video_url"] = r2_url
        r2_item["r2_url"] = r2_url
        r2_item["local_url"] = local_url

        local_item["video_url"] = local_url
        local_item["r2_url"] = r2_url
        local_item["local_url"] = local_url

        item["r2_url"] = r2_url
        item["local_url"] = local_url
        item["video_url"] = r2_url

        r2_items.append(r2_item)
        local_items.append(local_item)

    # Discover available weekly batches (only list weeks that still exist locally or on R2)
    archive_dir = config.SITE_DIR / "archive"
    archive_dir.mkdir(parents=True, exist_ok=True)

    available_week_ids = set()
    s3 = None if getattr(config, "DIRECT_STREAM_MODE", False) else (storage_r2.get_s3_client() if storage_r2 else None)
    if hasattr(config, "DIGESTS_DIR") and config.DIGESTS_DIR.exists():
        for f in config.DIGESTS_DIR.glob("*.json"):
            wk = f.stem
            local_has_videos = (config.VIDEOS_DIR / wk).exists() and any((config.VIDEOS_DIR / wk).glob("*.mp4"))
            r2_has_videos = False
            if s3 and config.R2_PUBLIC_DOMAIN:
                try:
                    resp = s3.list_objects_v2(Bucket=config.R2_BUCKET_NAME, Prefix=f"videos/{wk}/", MaxKeys=1)
                    if resp.get("KeyCount", 0) > 0:
                        r2_has_videos = True
                except Exception:
                    pass
            if local_has_videos or r2_has_videos or wk == week_id:
                available_week_ids.add(wk)
    available_week_ids.add(week_id)

    # Limit available weeks to RETENTION_WEEKS
    max_weeks = max(1, config.RETENTION_WEEKS)
    sorted_weeks = sorted(list(available_week_ids), reverse=True)[:max_weeks]
    latest_week = sorted_weeks[0] if sorted_weeks else week_id

    # Add share_url and thumbnail to items
    share_dir = config.SITE_DIR / "share"
    share_dir.mkdir(parents=True, exist_ok=True)
    thumb_dir = config.SITE_DIR / "thumbnails"
    thumb_dir.mkdir(parents=True, exist_ok=True)
    week_video_dir = config.VIDEOS_DIR / week_id

    # Prune stale assets (C6) — keep thumbnails/share pages for every
    # retained week archive, not just the current week.
    current_ids = {i["id"] for i in r2_items if i.get("id")}
    prune_ids = set(current_ids)
    try:
        for w in set(sorted_weeks):
            wf = config.DIGESTS_DIR / f"{w}.json"
            if wf.exists():
                wdata = json.loads(wf.read_text(encoding="utf-8"))
                for it in wdata.get("items", []) or []:
                    if isinstance(it, dict) and it.get("id"):
                        prune_ids.add(str(it["id"]))
    except Exception as exc:
        logger.warning("Could not union kept-week ids for prune: %s", exc)
    _prune_site_assets(current_ids=prune_ids, keep_week_ids=set(sorted_weeks))

    # Multi-threaded thumbnail generation with -q:v 5 (B4, P3).
    # Each reel gets two images in one ffmpeg pass: a 1200x630 landscape
    # frame for WhatsApp/Twitter link previews (landscape required), and a
    # 720x1280 vertical frame that matches the reel itself for the system
    # share sheet attachment and the share-page poster.
    def _make_thumb(reel_id: str) -> None:
        thumb_file = thumb_dir / f"{reel_id}.jpg"
        portrait_file = thumb_dir / f"{reel_id}_portrait.jpg"
        if thumb_file.exists() and portrait_file.exists():
            return
        if not (week_video_dir.exists() and shutil.which("ffmpeg")):
            return
        matches = list(week_video_dir.glob(f"*_{reel_id}.mp4"))
        if not matches:
            return
        # PY-P2-5: multiple rank prefixes for one id resolve newest-by-mtime
        # (re-ranks leave stale prefixed copies); warn loudly on ffmpeg
        # timeout instead of silently skipping (was: debug-level, invisible).
        if len(matches) > 1:
            matches.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        # Render to temp names (ffmpeg needs the .jpg extension to pick the
        # encoder), then publish atomically: a timeout can never leave a
        # truncated JPEG that later runs treat as "already generated".
        _safe_id = _safe_component(reel_id, "reel")
        tmp_thumb = thumb_dir / f".tmp-{_safe_id}.jpg"
        tmp_portrait = thumb_dir / f".tmp-{_safe_id}_portrait.jpg"
        try:
            subprocess.run(
                [
                    "ffmpeg", "-y", "-ss", "00:00:01", "-i", str(matches[0]),
                    "-filter_complex",
                    "[0:v]split=2[for_og][for_v];"
                    "[for_og]scale=1200:630:force_original_aspect_ratio=increase,"
                    "crop=1200:630,boxblur=25:5[bg];"
                    "[0:v]scale=-1:630[fg];[bg][fg]overlay=(W-w)/2:0[og];"
                    "[for_v]scale=720:1280:force_original_aspect_ratio=increase,"
                    "crop=720:1280[vert]",
                    "-map", "[og]", "-vframes", "1", "-q:v", "5", str(tmp_thumb),
                    "-map", "[vert]", "-vframes", "1", "-q:v", "5", str(tmp_portrait),
                ],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20, check=True,
            )
            if tmp_thumb.stat().st_size > 0 and tmp_portrait.stat().st_size > 0:
                os.replace(tmp_thumb, thumb_file)
                os.replace(tmp_portrait, portrait_file)
        except Exception as exc:
            logger.warning("Thumbnail generation failed for %s: %s", reel_id, exc)
        finally:
            for t in (tmp_thumb, tmp_portrait):
                t.unlink(missing_ok=True)

    with ThreadPoolExecutor(max_workers=4) as thumb_executor:
        list(thumb_executor.map(_make_thumb, list(current_ids)))

    for item in r2_items:
        reel_id = item.get("id", "")
        item["share_url"] = f"{config.PAGES_BASE_URL}/share/{reel_id}.html"
        portrait_file = thumb_dir / f"{reel_id}_portrait.jpg"
        thumb_file = thumb_dir / f"{reel_id}.jpg"
        if thumb_file.exists():
            item["thumbnail"] = f"{config.PAGES_BASE_URL}/thumbnails/{reel_id}.jpg"
        elif not item.get("thumbnail"):
            item["thumbnail"] = f"{config.PAGES_BASE_URL}/apple-touch-icon.png"

        if portrait_file.exists():
            item["poster"] = f"{config.PAGES_BASE_URL}/thumbnails/{reel_id}_portrait.jpg"
        else:
            item["poster"] = item["thumbnail"]

    for item in local_items:
        reel_id = item.get("id", "")
        item["share_url"] = f"/share/{reel_id}.html"
        portrait_file = thumb_dir / f"{reel_id}_portrait.jpg"
        thumb_file = thumb_dir / f"{reel_id}.jpg"
        if thumb_file.exists():
            item["thumbnail"] = f"/thumbnails/{reel_id}.jpg"
        elif not item.get("thumbnail"):
            item["thumbnail"] = "/apple-touch-icon.png"

        if portrait_file.exists():
            item["poster"] = f"/thumbnails/{reel_id}_portrait.jpg"
        else:
            item["poster"] = item["thumbnail"]

    def build_weeks_metadata(is_local: bool) -> list[dict[str, Any]]:
        meta_list = []
        for idx, w in enumerate(sorted_weeks):
            is_curr = (w == latest_week)
            if is_curr:
                label = "Current"
            elif idx == 1:
                label = "Prev"
            else:
                label = f"Prev {idx}"

            if is_local:
                url = "local_index.html" if is_curr else f"archive/local_{w}.html"
            else:
                url = "index.html" if is_curr else f"archive/{w}.html"

            meta_list.append({
                "week_id": w,
                "label": label,
                "is_current": is_curr,
                "url": url,
            })
        return meta_list

    weeks_r2 = build_weeks_metadata(is_local=False)
    weeks_local = build_weeks_metadata(is_local=True)

    # Viewing PIN: obfuscation, not authentication (the bundle is public and so
    # is data.json). PBKDF2 + per-build salt only makes the PIN itself
    # non-trivial to recover from the bundle (an unsalted SHA-256 of a 4-digit
    # PIN falls in under a millisecond) — it does not make the gate strong.
    import secrets
    PIN_PBKDF2_ITERATIONS = 200_000
    _view_pin = os.getenv("VIEWING_PIN", "").strip()
    pin_salt = secrets.token_hex(16) if _view_pin else ""
    pin_hash = (
        hashlib.pbkdf2_hmac("sha256", _view_pin.encode(), bytes.fromhex(pin_salt), PIN_PBKDF2_ITERATIONS).hex()
        if _view_pin else ""
    )

    bw = "" if getattr(config, "DIRECT_STREAM_MODE", False) else config.BOOKMARK_API_BASE
    r2d = "" if getattr(config, "DIRECT_STREAM_MODE", False) else config.R2_PUBLIC_DOMAIN

    # 1. Render site/index.html (GitHub Pages version)
    rendered_r2 = template.render(
        items=r2_items,
        week_id=week_id,
        available_weeks=weeks_r2,
        is_local=False,
        default_speed=config.DEFAULT_PLAYBACK_SPEED,
        pages_base_url=config.PAGES_BASE_URL,
        pin_hash=pin_hash, pin_salt=pin_salt, pin_iterations=PIN_PBKDF2_ITERATIONS,
        bookmark_api_base=bw,
        r2_public_domain=r2d,
        digest_mode=digest_mode,
    )
    r2_index_path = config.SITE_DIR / "index.html"
    atomic_io.durable_write_text(r2_index_path, rendered_r2)

    # 2. Render site/local_index.html (Local dashboard version)
    rendered_local = template.render(
        items=local_items,
        week_id=week_id,
        available_weeks=weeks_local,
        is_local=True,
        default_speed=config.DEFAULT_PLAYBACK_SPEED,
        pages_base_url=os.getenv("LOCAL_BASE_URL", "http://localhost:8080"),
        pin_hash=pin_hash, pin_salt=pin_salt, pin_iterations=PIN_PBKDF2_ITERATIONS,
        bookmark_api_base=bw,
        r2_public_domain="",
        digest_mode=digest_mode,
    )
    local_index_path = config.SITE_DIR / "local_index.html"
    atomic_io.durable_write_text(local_index_path, rendered_local)

    # 3. Generate Standalone WhatsApp & Social Open Graph Share Pages
    for item in r2_items:
        reel_id = item.get("id", "")
        if not reel_id:
            continue
        thumb = item.get("thumbnail") or f"{config.PAGES_BASE_URL}/apple-touch-icon.png"
        # The 9:16 player fills exactly with the vertical frame; the
        # landscape frame stays on the OG tags, which require landscape.
        portrait_file = thumb_dir / f"{reel_id}_portrait.jpg"
        poster = (
            f"{config.PAGES_BASE_URL}/thumbnails/{reel_id}_portrait.jpg"
            if portrait_file.exists()
            else thumb
        )
        raw_caption = html.escape((item.get("caption") or "").strip(), quote=True)
        handle = html.escape(str(item.get("creator_handle", "")), quote=True)
        rank_dsp = html.escape(str(item.get("rank_display", "#01")), quote=True)
        video_url = html.escape(str(item.get("r2_url", "")), quote=True)
        thumb_esc = html.escape(str(thumb), quote=True)
        poster_esc = html.escape(str(poster), quote=True)
        reel_id_esc = html.escape(str(reel_id), quote=True)

        display_caption = raw_caption or f"Reel by @{handle}"
        caption_block = f'<p style="margin:14px 0 4px;font-size:13px;color:#d1d5db;line-height:1.4;text-align:left;width:100%;">{display_caption[:180]}</p>'
        og_desc = display_caption[:220]

        share_page_content = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <title>Reel by @{handle} • {rank_dsp}</title>
  <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">

  <!-- WhatsApp & Social Open Graph Rich Card Metadata -->
  <meta property="og:site_name" content="Instagram Digest">
  <meta property="og:type" content="website">
  <meta property="og:title" content="Reel by @{handle} ({rank_dsp})">
  <meta property="og:description" content="{og_desc}">
  <meta property="og:url" content="{config.PAGES_BASE_URL}/share/{reel_id_esc}.html?v=3">
  <meta property="og:image" content="{thumb_esc}?v=3">
  <meta property="og:image:secure_url" content="{thumb_esc}?v=3">
  <meta property="og:image:type" content="image/jpeg">
  <meta property="og:image:width" content="1200">
  <meta property="og:image:height" content="630">
  <meta property="og:image:alt" content="Reel by @{handle}">

  <!-- Twitter / X Summary Card -->
  <meta name="twitter:card" content="summary_large_image">
  <meta name="twitter:title" content="Reel by @{handle} ({rank_dsp})">
  <meta name="twitter:description" content="{og_desc}">
  <meta name="twitter:image" content="{thumb_esc}?v=3">
</head>
<body style="background:#000;color:#fff;margin:0;padding:0;display:flex;flex-direction:column;align-items:center;justify-content:center;min-height:100vh;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,sans-serif;">
  <div style="width:100%;max-width:440px;margin:auto;display:flex;flex-direction:column;align-items:center;padding:16px;box-sizing:border-box;">
    <div style="display:flex;align-items:center;justify-content:space-between;width:100%;margin-bottom:12px;">
      <span style="font-weight:700;font-size:16px;">@{handle}</span>
      <span style="background:rgba(255,255,255,0.15);padding:3px 8px;border-radius:12px;font-size:12px;font-weight:600;">{rank_dsp}</span>
    </div>
    <div style="position:relative;width:100%;aspect-ratio:9/16;background:#111;border-radius:16px;overflow:hidden;box-shadow:0 12px 40px rgba(0,0,0,0.8);">
      <video src="{video_url}" poster="{poster_esc}" controls playsinline autoplay loop onerror="this.outerHTML='<p style=\\'padding:40px;color:#999;text-align:center\\'>This reel has expired from the weekly digest.</p>'" style="width:100%;height:100%;object-fit:cover;display:block;"></video>
    </div>
    {caption_block}
  </div>
</body>
</html>"""
        atomic_io.durable_write_text(share_dir / f"{reel_id}.html", share_page_content)

    # 4. Also render as archive copies
    # Archive pages live one directory deeper: rewrite same-origin asset refs
    # to ../ or the SW/manifest/icons 404 (P2-3). Videos/thumbnails/share links
    # are absolute and unaffected.
    _ARCHIVE_REWRITES = (
        ('"./sw.js', '"../sw.js'),
        ('"manifest.webmanifest"', '"../manifest.webmanifest"'),
        ('"apple-touch-icon.png"', '"../apple-touch-icon.png"'),
    )
    for _name, _html in ((f"{week_id}.html", rendered_r2),
                         (f"local_{week_id}.html", rendered_local)):
        for _old, _new in _ARCHIVE_REWRITES:
            _html = _html.replace(_old, _new)
        atomic_io.durable_write_text(archive_dir / _name, _html)

    # 4. Write data.json API payload (pruned to playable reels when a URL map was provided)
    # Rec #3: emit real per-reel file sizes so the app's preflight
    # (DownloadAllCoordinator) and promotion integrity check
    # (MediaCacheManager.promotePartFile) work on real bytes instead of
    # the 7.5 MB average. No app changes needed — both already decode
    # size_bytes/sizeBytes and skip gracefully when absent.
    try:
        from urllib.parse import quote as _quote
        _week_video_dir = config.VIDEOS_DIR / week_id
        _size_cache: dict[str, int] = {}
        if _week_video_dir.exists():
            for _item in raw_items:
                _rid = str(_item.get("id") or "")
                if not _rid or _rid in _size_cache:
                    continue
                _size: int | None = None
                for _pat in (f"*_{_rid}.mp4", f"*_{_quote(_rid, safe='')}.mp4"):
                    try:
                        _matches = list(_week_video_dir.glob(_pat))
                    except Exception:
                        _matches = []
                    if len(_matches) > 1:
                        try:
                            _matches.sort(key=lambda p: p.stat().st_mtime, reverse=True)
                        except OSError:
                            pass
                    if _matches:
                        try:
                            _size = int(_matches[0].stat().st_size)
                        except OSError:
                            _size = None
                        if _size:
                            break
                if _size:
                    _size_cache[_rid] = _size
        if _size_cache:
            for _lst in (pristine, raw_items, r2_items, local_items):
                for _it in _lst:
                    _s = _size_cache.get(str(_it.get("id") or ""))
                    if _s:
                        _it["size_bytes"] = _s
    except Exception as exc:
        logger.warning("size_bytes injection skipped: %s", exc)
    # Write direct manifest (data_direct.json) when in direct stream mode
    if getattr(config, "DIRECT_STREAM_MODE", False):
        extra: dict[str, Any] = {"budget_capped": True} if digest_data and digest_data.get("budget_capped") else {}
        if digest_mode == "all":
            extra["mode"] = "all"
        write_direct_manifest(pristine, week_id=week_id, extra_manifest=extra or None)

    # In legacy mode (DIRECT_STREAM_MODE=False), update production data.json
    if not getattr(config, "DIRECT_STREAM_MODE", False):
        data_payload = dict(digest_data)
        data_payload["run_date"] = week_id
        if r2_uploaded_urls is not None:
            data_payload["items"] = [i for i in raw_items if i.get("id") in current_ids]
            data_payload["count"] = len(data_payload["items"])
        else:
            data_payload["items"] = raw_items
        atomic_io.durable_write_json(config.SITE_DIR / "data.json", data_payload)

    # 5. Write .nojekyll for GitHub Pages
    atomic_io.durable_write_text(config.SITE_DIR / ".nojekyll", "")

    # 6. Copy PWA and Apple Touch Icon assets (atomic: temp + replace, PY-P2-8)
    assets_dir = config.ROOT_DIR / "assets"
    for icon_name in ["apple-touch-icon.png", "icon-192.png", "icon-512.png", "icon.svg"]:
        src_icon = assets_dir / icon_name
        if src_icon.exists():
            dest_icon = config.SITE_DIR / icon_name
            try:
                _tmp_icon = dest_icon.with_name(f".{dest_icon.name}.tmp-{os.getpid()}")
                shutil.copy2(src_icon, _tmp_icon)
                os.replace(_tmp_icon, dest_icon)
            except OSError as exc:
                logger.warning("Icon copy failed for %s: %s", icon_name, exc)

    # 7. Write Web App Manifest for iOS/Android Add to Home Screen
    manifest_data = {
        "name": "Instagram Digest",
        "short_name": "Digest",
        "description": "Weekly curated Instagram Reels digest",
        "version": config.APP_VERSION,
        "start_url": "./",
        "display": "standalone",
        "display_override": ["fullscreen", "standalone"],
        "background_color": "#000000",
        "theme_color": "#000000",
        "icons": [
            {
                "src": "apple-touch-icon.png",
                "sizes": "180x180 360x360",
                "type": "image/png"
            },
            {
                "src": "icon-192.png",
                "sizes": "192x192",
                "type": "image/png"
            },
            {
                "src": "icon-512.png",
                "sizes": "512x512",
                "type": "image/png"
            }
        ]
    }
    atomic_io.durable_write_json(config.SITE_DIR / "manifest.webmanifest", manifest_data)

    # 8. Copy Service Worker
    sw_src = config.TEMPLATES_DIR / "sw.js"
    if sw_src.exists():
        for _dest in (config.SITE_DIR / "sw.js", archive_dir / "sw.js"):
            # Atomic publish (temp + replace); the archive copy gives Prev-week
            # pages a same-scope worker (P2-3). CacheStorage is per-origin so
            # caches stay shared.
            _tmp = _dest.with_name(f"{_dest.name}.tmp-{os.getpid()}")
            shutil.copy2(sw_src, _tmp)
            os.replace(_tmp, _dest)

    logger.info("Successfully compiled static site at %s and %s (%d available weeks)",
                r2_index_path, local_index_path, len(sorted_weeks))
    return r2_index_path, local_index_path


def _pages_bundle_is_remote(site_dir: Path, direct_mode: bool | None = None) -> bool:
    """True when the rendered manifest has remote video URLs meeting quorum.

    Checks data_direct.json when direct_mode is True, otherwise data.json.
    An all-local /videos/ bundle means remote delivery was unconfigured at build time.
    """
    if direct_mode is None:
        direct_mode = getattr(config, "DIRECT_STREAM_MODE", False)
    manifest_name = "data_direct.json" if direct_mode else "data.json"
    manifest_file = site_dir / manifest_name
    try:
        payload = json.loads(manifest_file.read_text(encoding="utf-8"))
    except Exception:
        return False
    items = payload.get("items") if isinstance(payload, dict) else None
    if not items:
        return False
    if direct_mode:
        good = sum(1 for i in items if isinstance(i, dict) and is_direct_stream_url(i.get("video_url") or ""))
        import math
        required = min(len(items), max(1, math.ceil(0.6 * len(items))))
        logger.info(
            "_pages_bundle_is_remote direct mode: %d/%d valid direct stream URLs (required %d)",
            good, len(items), required
        )
        return good >= required
    for item in items:
        if not isinstance(item, dict):
            continue
        for key in ("video_url", "r2_url", "video_cdn_url"):
            url = str(item.get(key) or "")
            if url.startswith("http://") or url.startswith("https://"):
                return True
    return False


_AMBIENT_GH_TOKEN_VARS = ("GITHUB_TOKEN", "GH_TOKEN", "GITHUB_PERSONAL_ACCESS_TOKEN")


def _redact_secret(text: str | None, secret: str) -> str:
    """Strip a secret (and its base64 header form) from git output before logging."""
    out = text or ""
    if secret:
        import base64
        out = out.replace(secret, "***")
        out = out.replace(base64.b64encode(f"x-access-token:{secret}".encode()).decode(), "***")
    return out


def _gh_push_command(pat: str) -> tuple[list[str], dict[str, str]]:
    """Build the gh-pages push command and environment.

    With a PAT, authenticate via a one-shot http.extraheader so the token is
    never written to site/.git/config, and drop the ambient credential helpers.
    Without one, scrub stale GITHUB_TOKEN/GH_TOKEN exports so an expired shell
    token cannot shadow the stored git credential for the right account.
    """
    env = {k: v for k, v in os.environ.items() if k not in _AMBIENT_GH_TOKEN_VARS}
    env["GIT_TERMINAL_PROMPT"] = "0"
    if not pat:
        return ["git", "push", "-f", "origin", "gh-pages"], env
    import base64
    basic = base64.b64encode(f"x-access-token:{pat}".encode()).decode()
    return [
        "git", "-c", "credential.helper=",
        "-c", f"http.extraheader=Authorization: Basic {basic}",
        "push", "-f", "origin", "gh-pages",
    ], env


def _is_served_manifest_valid(live_payload: dict[str, Any], expect_date: str) -> bool:
    """Validate that served manifest matches expect_date and has >=60% valid direct URLs."""
    if not isinstance(live_payload, dict):
        return False
    if expect_date and live_payload.get("run_date") != expect_date:
        return False
    live_items = live_payload.get("items") or []
    if not isinstance(live_items, list) or len(live_items) < 1:
        return False
    good_urls = sum(
        1 for i in live_items
        if isinstance(i, dict) and is_direct_stream_url(i.get("video_url") or "")
    )
    return (good_urls / len(live_items)) >= 0.6


def deploy_direct_to_gh_pages(site_dir: Path | None = None, repo_url: str | None = None) -> bool:
    """Deploy data_direct.json and thumbnails to gh-pages while strictly

    preserving the production data.json manifest and legacy assets.
    """
    site_dir = site_dir or config.SITE_DIR
    repo_url = repo_url or config.GH_PAGES_REPO
    logger.info("Deploying Direct-Meta Stream Manifest to GitHub Pages (%s)...", repo_url)

    direct_manifest = site_dir / "data_direct.json"
    if not direct_manifest.exists():
        logger.error("Cannot deploy: %s does not exist.", direct_manifest)
        return False

    try:
        manifest_payload = json.loads(direct_manifest.read_text(encoding="utf-8"))
        direct_items = manifest_payload.get("items", []) if isinstance(manifest_payload, dict) else []
    except Exception as exc:
        logger.error("Cannot deploy: %s unreadable: %s", direct_manifest, exc)
        return False

    min_deploy_floor = _direct_deploy_floor(manifest_payload)
    if len(direct_items) < min_deploy_floor:
        logger.error(
            "Refusing to deploy: data_direct.json has %d items, which is below the minimum floor of %d "
            "(ranked: 60%% of TOP_DIGEST_COUNT=%d; all mode: non-empty).",
            len(direct_items), min_deploy_floor, config.TOP_DIGEST_COUNT
        )
        return False

    if not _pages_bundle_is_remote(site_dir, direct_mode=True):
        logger.error("Refusing to deploy: %s has no remote direct video URLs.", direct_manifest)
        return False

    if not shutil.which("git"):
        logger.error("Git is not found; skipping GitHub Pages deployment.")
        return False

    import tempfile
    import hashlib

    temp_deploy_dir = Path(tempfile.mkdtemp(prefix="ig_direct_deploy_"))
    try:
        env = {k: v for k, v in os.environ.items() if k not in _AMBIENT_GH_TOKEN_VARS}
        env["GIT_TERMINAL_PROMPT"] = "0"

        # Build authenticated push & clone commands
        if not config.GH_PAGES_PAT:
            clone_cmd = ["git", "clone", "--depth", "1", "--branch", "gh-pages", repo_url, str(temp_deploy_dir)]
            push_direct_cmd = ["git", "push", "origin", "gh-pages"]
        else:
            import base64
            basic = base64.b64encode(f"x-access-token:{config.GH_PAGES_PAT}".encode()).decode()
            clone_cmd = [
                "git", "-c", "credential.helper=",
                "-c", f"http.extraheader=Authorization: Basic {basic}",
                "clone", "--depth", "1", "--branch", "gh-pages", repo_url, str(temp_deploy_dir)
            ]
            push_direct_cmd = [
                "git", "-c", "credential.helper=",
                "-c", f"http.extraheader=Authorization: Basic {basic}",
                "push", "origin", "gh-pages"
            ]

        res = subprocess.run(clone_cmd, capture_output=True, text=True, timeout=120, env=env)
        if res.returncode != 0:
            logger.error(
                "Failed to clone existing gh-pages branch: %s. "
                "gh-pages branch missing on remote; restore from backup, refusing to recreate.",
                _redact_secret(res.stderr, config.GH_PAGES_PAT),
            )
            return False

        # Invariant check: production data.json MUST exist on gh-pages (absence is failure)
        prod_data_file = temp_deploy_dir / "data.json"
        if not prod_data_file.exists():
            logger.error("CRITICAL SAFETY ABORT: Production data.json missing on cloned gh-pages branch!")
            return False
        prod_sha_before = hashlib.sha256(prod_data_file.read_bytes()).hexdigest()

        # Overlay data_direct.json
        shutil.copy2(direct_manifest, temp_deploy_dir / "data_direct.json")

        # Overlay new thumbnails if available
        src_thumbs = site_dir / "thumbnails"
        if src_thumbs.exists():
            dst_thumbs = temp_deploy_dir / "thumbnails"
            dst_thumbs.mkdir(parents=True, exist_ok=True)
            for t in src_thumbs.glob("*.jpg"):
                shutil.copy2(t, dst_thumbs / t.name)

        # AUDIT-012: Fail-closed thumbnail pruning (only prune when BOTH manifests parsed)
        dst_thumbs = temp_deploy_dir / "thumbnails"
        if dst_thumbs.exists():
            direct_parse_ok = False
            prod_parse_ok = False
            m_items = []
            p_items = []
            try:
                m_data = json.loads(direct_manifest.read_text(encoding="utf-8"))
                m_items = m_data.get("items", []) if isinstance(m_data, dict) else []
                direct_parse_ok = True
            except Exception as exc:
                logger.error("Direct manifest unreadable during thumbnail prune check: %s", exc)

            if prod_data_file and prod_data_file.exists():
                try:
                    p_data = json.loads(prod_data_file.read_text(encoding="utf-8"))
                    p_items = p_data.get("items", []) if isinstance(p_data, dict) else []
                    prod_parse_ok = True
                except Exception as exc:
                    logger.error("Production data.json unreadable during thumbnail prune check: %s", exc)

            if direct_parse_ok and prod_parse_ok:
                keep_thumb_names = set()
                for item in m_items:
                    rid = str(item.get("id") or "")
                    if rid:
                        keep_thumb_names.add(f"{rid}.jpg")
                        keep_thumb_names.add(f"{rid}_portrait.jpg")
                for item in p_items:
                    rid = str(item.get("id") or "")
                    if rid:
                        keep_thumb_names.add(f"{rid}.jpg")
                        keep_thumb_names.add(f"{rid}_portrait.jpg")

                pruned_count = 0
                for f in dst_thumbs.iterdir():
                    if f.is_file():
                        if f.name.startswith(".tmp-") or f.name.startswith("."):
                            continue
                        if f.name not in keep_thumb_names:
                            f.unlink(missing_ok=True)
                            pruned_count += 1
                if pruned_count > 0:
                    logger.info("Direct deploy: pruned %d stale thumbnails from gh-pages/thumbnails", pruned_count)
            else:
                logger.warning(
                    "Skipping thumbnail prune because manifests could not be verified (direct_ok=%s, prod_ok=%s)",
                    direct_parse_ok, prod_parse_ok
                )

        # Copy .nojekyll
        atomic_io.durable_write_text(temp_deploy_dir / ".nojekyll", "")

        # CRITICAL VERIFICATION: Ensure production data.json was NOT mutated
        if not prod_data_file.exists():
            logger.error("CRITICAL SAFETY ABORT: Production data.json disappeared during overlay!")
            return False
        prod_sha_after = hashlib.sha256(prod_data_file.read_bytes()).hexdigest()
        if prod_sha_after != prod_sha_before:
            logger.error("CRITICAL SAFETY ABORT: Production data.json hash changed from %s to %s!", prod_sha_before, prod_sha_after)
            return False

        subprocess.run(["git", "config", "user.name", "InstagramDigest Bot"], cwd=temp_deploy_dir, check=True, timeout=60)
        subprocess.run(["git", "config", "user.email", "digest@bot.local"], cwd=temp_deploy_dir, check=True, timeout=60)
        subprocess.run(["git", "add", "."], cwd=temp_deploy_dir, check=True, timeout=60)

        diff_check = subprocess.run(["git", "diff", "--staged", "--quiet"], cwd=temp_deploy_dir)
        if diff_check.returncode == 0:
            logger.info("GitHub Pages direct channel is already up-to-date (no changes to commit).")
            # AUDIT-044: Bounded verification of served manifest before writing marker
            target_url = getattr(config, "DIRECT_PAGES_MANIFEST_URL", None)
            if target_url is None and callable(getattr(config, "direct_pages_manifest_url", None)):
                target_url = config.direct_pages_manifest_url()
            target_url = target_url or ""
            if target_url:
                try:
                    import urllib.request as _urlreq
                    expect_date = json.loads(direct_manifest.read_text(encoding="utf-8")).get("run_date") or ""
                    req = _urlreq.Request(
                        f"{target_url}?cb={int(time.time())}",
                        headers={"User-Agent": "InstagramDigest-direct-check/1.0"}
                    )
                    with _urlreq.urlopen(req, timeout=30) as resp:
                        live = json.loads(resp.read().decode("utf-8", "replace"))
                    if _is_served_manifest_valid(live, expect_date):
                        try:
                            atomic_io.durable_write_json(config.direct_deployed_week_file(), {"run_date": expect_date})
                        except Exception as exc:
                            logger.warning("Could not record deployed direct week: %s", exc)
                        return True
                    else:
                        logger.warning("No-change path: remote manifest at %s not valid yet; falling through to poll loop", target_url)
                except Exception as get_err:
                    logger.warning("No-change path: GET %s failed (%s); falling through to poll loop", target_url, get_err)
            else:
                try:
                    expect_date = json.loads(direct_manifest.read_text(encoding="utf-8")).get("run_date") or ""
                    atomic_io.durable_write_json(config.direct_deployed_week_file(), {"run_date": expect_date})
                except Exception as exc:
                    logger.warning("Could not record deployed direct week: %s", exc)
                return True
        else:
            now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            subprocess.run(
                ["git", "commit", "-m", f"Direct stream manifest update: {now_str}"],
                cwd=temp_deploy_dir, check=True, stdout=subprocess.DEVNULL, timeout=60
            )

            push_res = subprocess.run(push_direct_cmd, cwd=temp_deploy_dir, capture_output=True, text=True, timeout=180, env=env)
            if push_res.returncode != 0:
                logger.warning("Failed pushing direct manifest to gh-pages: %s", _redact_secret(push_res.stderr, config.GH_PAGES_PAT))
                return False

            logger.info("Successfully pushed data_direct.json to GitHub Pages!")

        # Poll direct_pages_manifest_url to verify serving (AUDIT-043)
        target_url = getattr(config, "DIRECT_PAGES_MANIFEST_URL", None)
        if target_url is None and callable(getattr(config, "direct_pages_manifest_url", None)):
            target_url = config.direct_pages_manifest_url()
        target_url = target_url or ""
        if target_url:
            try:
                import time as _time
                import urllib.request as _urlreq
                expect_date = json.loads(direct_manifest.read_text(encoding="utf-8")).get("run_date") or ""
                deadline = _time.time() + 600
                served_ok = False
                poll_count = 0
                while _time.time() < deadline:
                    poll_count += 1
                    try:
                        req = _urlreq.Request(
                            f"{target_url}?cb={int(_time.time())}",
                            headers={"User-Agent": "InstagramDigest-direct-check/1.0"}
                        )
                        with _urlreq.urlopen(req, timeout=30) as resp:
                            live = json.loads(resp.read().decode("utf-8", "replace"))
                        if _is_served_manifest_valid(live, expect_date):
                            served_ok = True
                            break
                        else:
                            logger.info("Pages direct poll %d: served manifest not valid yet", poll_count)
                    except Exception as poll_err:
                        logger.info("Pages direct poll %d: not serving %s yet (%s)", poll_count, expect_date, poll_err)
                    _time.sleep(30)
                if not served_ok:
                    logger.error("Pages direct manifest not serving valid manifest for %s after 10 min; treating deploy as failed.", expect_date)
                    return False
            except Exception as poll_exc:
                logger.error("Pages direct serve check errored; treating deploy as failed: %s", poll_exc)
                return False

        # Record deployed direct week marker
        try:
            served_week = json.loads(direct_manifest.read_text(encoding="utf-8")).get("run_date") or ""
            atomic_io.durable_write_json(config.direct_deployed_week_file(), {"run_date": served_week})
        except Exception as exc:
            logger.warning("Could not record deployed direct week: %s", exc)

        return True
    except Exception as exc:
        logger.exception("Error during direct GitHub Pages deployment: %s", exc)
        return False
    finally:
        shutil.rmtree(temp_deploy_dir, ignore_errors=True)


def deploy_to_gh_pages(site_dir: Path | None = None, repo_url: str | None = None) -> bool:
    """Deploy site_dir contents to orphan gh-pages branch with force push.

    Refuses when the rendered data.json carries local /videos/ URLs with R2
    unconfigured: those 404 on Pages (PY-P1-9). Local preview stays available
    via local_index.html served by the dashboard.
    """
    site_dir = site_dir or config.SITE_DIR
    repo_url = repo_url or config.GH_PAGES_REPO
    if getattr(config, "DIRECT_STREAM_MODE", False):
        return deploy_direct_to_gh_pages(site_dir=site_dir, repo_url=repo_url)

    logger.info("Deploying Instagram Digest to GitHub Pages (%s)...", repo_url)

    if not _pages_bundle_is_remote(site_dir):
        logger.error(
            "Refusing to deploy: site data.json has no remote R2 video URLs "
            "(R2 unconfigured?). Serve local_index.html from the dashboard instead.")
        return False

    if not shutil.which("git"):
        logger.error("Git is not found; skipping GitHub Pages deployment.")
        return False

    temp_git_dir = site_dir / ".git"
    try:
        if temp_git_dir.exists():
            shutil.rmtree(temp_git_dir, ignore_errors=True)

        subprocess.run(["git", "init"], cwd=site_dir, check=True, stdout=subprocess.DEVNULL, timeout=300)
        subprocess.run(["git", "config", "user.name", "InstagramDigest Bot"], cwd=site_dir, check=True, timeout=300)
        subprocess.run(["git", "config", "user.email", "digest@bot.local"], cwd=site_dir, check=True, timeout=300)
        subprocess.run(["git", "checkout", "-b", "gh-pages"], cwd=site_dir, check=True, stdout=subprocess.DEVNULL, timeout=300)
        subprocess.run(["git", "add", "."], cwd=site_dir, check=True, timeout=300)

        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        subprocess.run(
            ["git", "commit", "-m", f"Instagram Digest sync: {now_str}"],
            cwd=site_dir, check=True, stdout=subprocess.DEVNULL, timeout=300
        )
        subprocess.run(["git", "remote", "add", "origin", repo_url], cwd=site_dir, check=True, timeout=300)

        logger.info("Pushing to origin gh-pages (force)...")
        push_cmd, push_env = _gh_push_command(config.GH_PAGES_PAT)
        res = subprocess.run(push_cmd, cwd=site_dir, capture_output=True, text=True, timeout=300, env=push_env)
        if res.returncode == 0:
            logger.info("Successfully deployed to GitHub Pages! Live at https://vkr1729.github.io/Instagram_digest/")
            # Rec #6: confirm Pages actually serves the new week the way the
            # phone sees it (push success != Pages build success). Timeout is
            # an alerted abort, not silent success. deployed_week.json is
            # written only once the check passes, so a Pages-build lag can
            # never poison the JIT purge keep-set (P1-5).
            served_ok = False
            try:
                import time as _time
                import urllib.request as _urlreq
                pages_url = (config.PAGES_BASE_URL.rstrip("/") + "/data.json") if config.PAGES_BASE_URL else ""
                if not pages_url:
                    # No Pages URL configured (tests, local-only): the push
                    # itself is the only signal available.
                    served_ok = True
                else:
                    deadline = _time.time() + 600
                    expect = ""
                    try:
                        expect = json.loads((site_dir / "data.json").read_text(encoding="utf-8")).get("run_date") or ""
                    except Exception:
                        pass
                    attempt = 0
                    while _time.time() < deadline:
                        attempt += 1
                        try:
                            req = _urlreq.Request(f"{pages_url}?cb={int(_time.time())}",
                                                  headers={"User-Agent": "InstagramDigest-deploy-check/1.0"})
                            with _urlreq.urlopen(req, timeout=30) as resp:
                                live = json.loads(resp.read().decode("utf-8", "replace"))
                            if not expect or live.get("run_date") == expect:
                                served_ok = True
                                break
                        except Exception as poll_exc:
                            logger.info("Pages poll %d: not serving new week yet (%s).", attempt, poll_exc)
                        _time.sleep(30)
                    if not served_ok:
                        logger.error("Pages not serving new week %s after 10 min; treating deploy as failed.", expect)
                        return False
            except Exception as exc:
                logger.warning("Pages serve-check skipped: %s", exc)
                served_ok = True
            # P1-5: record what Pages (and the iOS app) now serve — the JIT
            # purge must never delete it, even if a later local save disagrees.
            if served_ok:
                try:
                    served = json.loads((site_dir / "data.json").read_text(encoding="utf-8")).get("run_date") or ""
                    atomic_io.durable_write_json(config.DATA_DIR / "deployed_week.json", {"run_date": served})
                except Exception as exc:
                    logger.warning("Could not record deployed week: %s", exc)
            return True
        else:
            logger.warning("Failed pushing to gh-pages: %s", _redact_secret(res.stderr, config.GH_PAGES_PAT))
            return False
    except Exception as exc:
        logger.exception("Error during GitHub Pages deployment: %s", exc)
        return False
    finally:
        if temp_git_dir.exists():
            shutil.rmtree(temp_git_dir, ignore_errors=True)
