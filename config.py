"""
config.py — Central configuration and paths for Instagram Digest v5.0.0.
"""

from __future__ import annotations

import os
import warnings
from pathlib import Path
from typing import Any

APP_VERSION = "5.1.0"  # Single source of truth for the release version.

# Base paths
ROOT_DIR = Path(__file__).resolve().parent
DATA_DIR = ROOT_DIR / "data"
SITE_DIR = ROOT_DIR / "site"
TEMPLATES_DIR = ROOT_DIR / "templates"
VIDEOS_DIR = ROOT_DIR / "videos"
DIGESTS_DIR = DATA_DIR / "digests"

# Ensure runtime directories exist
DATA_DIR.mkdir(parents=True, exist_ok=True)
SITE_DIR.mkdir(parents=True, exist_ok=True)
VIDEOS_DIR.mkdir(parents=True, exist_ok=True)
DIGESTS_DIR.mkdir(parents=True, exist_ok=True)

# Native .env loader (zero external dependency required)
ENV_FILE = ROOT_DIR / ".env"


def check_env_file_permissions(path: Path | None = None) -> bool:
    """True when the env file is absent or not group/other-readable.

    R2/SMTP secrets live here; mode 0644 leaks them to every local user.
    """
    p = path or ENV_FILE
    try:
        if not p.exists():
            return True
        mode = p.stat().st_mode
    except OSError:
        return True
    return not (mode & 0o077)


USER_ENV_FILE = Path.home() / ".env"
for env_path in (ENV_FILE, USER_ENV_FILE):
    if env_path.exists():
        if env_path == ENV_FILE and not check_env_file_permissions():
            import warnings
            warnings.warn(
                f"Insecure permissions on {ENV_FILE}; run `chmod 600 {ENV_FILE}` "
                "so R2/SMTP secrets are not readable by other local users.",
                RuntimeWarning,
                stacklevel=2,
            )
        for line in env_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
                v = v[1:-1]
            if k and k not in os.environ:
                os.environ[k] = v

# Cloudflare R2 Credentials
R2_ACCOUNT_ID = os.getenv("R2_ACCOUNT_ID", "").strip()
R2_ACCESS_KEY_ID = os.getenv("R2_ACCESS_KEY_ID", "").strip()
R2_SECRET_ACCESS_KEY = os.getenv("R2_SECRET_ACCESS_KEY", "").strip()
R2_BUCKET_NAME = os.getenv("R2_BUCKET_NAME", "instagram-digest").strip()
R2_PUBLIC_DOMAIN = os.getenv("R2_PUBLIC_DOMAIN", "").strip().rstrip("/")
R2_ENDPOINT_URL = f"https://{R2_ACCOUNT_ID}.r2.cloudflarestorage.com" if R2_ACCOUNT_ID else ""

# GitHub Deployment
GH_PAGES_REPO = os.getenv("GH_PAGES_REPO", "https://github.com/vkr1729/Instagram_digest.git").strip()
GH_PAGES_PAT = (
    os.getenv("GH_PAGES_PAT")
    or os.getenv("GITHUB_PAT")
    or os.getenv("GH_TOKEN")
    or os.getenv("GITHUB_TOKEN")
    or ""
).strip()
PAGES_BASE_URL = os.getenv("PAGES_BASE_URL", "https://vkr1729.github.io/Instagram_digest").strip().rstrip("/")
BOOKMARK_API_BASE = os.getenv("BOOKMARK_API_BASE", "").strip().rstrip("/")

# Notification / Email Configuration
SMTP_HOST = os.getenv("SMTP_HOST", os.getenv("SMTP_SERVER", "smtp.gmail.com")).strip()


def _env_int(name: str, default: int, lo: int | None = None, hi: int | None = None) -> int:
    """Parse an int env var defensively: garbage → default, then clamped."""
    try:
        v = int(os.getenv(name, str(default)).strip())
    except (TypeError, ValueError):
        v = default
    if lo is not None:
        v = max(lo, v)
    if hi is not None:
        v = min(hi, v)
    return v


def _env_float(name: str, default: float) -> float:
    """Parse a float env var defensively: garbage → default."""
    try:
        return float(os.getenv(name, str(default)).strip())
    except (TypeError, ValueError):
        return default


def _env_bool(name: str, default: bool = False) -> bool:
    """Parse a bool env var defensively: accepts 1/true/yes/on (case-insensitive); garbage → default."""
    raw = os.getenv(name)
    if raw is None:
        return default
    val = raw.strip().lower()
    if val in ("1", "true", "yes", "on"):
        return True
    if val in ("0", "false", "no", "off"):
        return False
    return default


def _env_choice(name: str, choices: tuple[str, ...], default: str) -> str:
    """Parse an enumerated env var: unset/blank → default; case-insensitive
    match; anything else warns and falls back to default."""
    raw = (os.getenv(name) or "").strip().lower()
    if not raw:
        return default
    if raw in choices:
        return raw
    warnings.warn(
        f"{name}={raw!r} is not one of {choices}; using {default!r}",
        RuntimeWarning,
        stacklevel=2,
    )
    return default


COOKIE_FREE_MODE = _env_bool("COOKIE_FREE_MODE", True)
DIRECT_STREAM_MODE = _env_bool("DIRECT_STREAM_MODE", True)

# Digest selection mode.
#   all    (default) — no ranking/caps: every reel posted in the run window by
#          followed creators, one creator block after another in sources.json
#          order (oldest reel first), then suggested creators the same way.
#   ranked (legacy)  — fair-share viral ranking capped at TOP_DIGEST_COUNT.
DIGEST_MODES = ("all", "ranked")
DIGEST_MODE = _env_choice("DIGEST_MODE", DIGEST_MODES, "all")


def normalize_digest_mode(value: Any, default: str = "ranked") -> str:
    """Coerce a stored/CLI mode value; unknown or missing → ``default``."""
    v = str(value or "").strip().lower()
    return v if v in DIGEST_MODES else default


def digest_mode_of(payload: Any, key: str = "mode") -> str:
    """Mode recorded in a digest/manifest/checkpoint payload. Files written
    before the mode existed carry no key and are ranked digests."""
    if isinstance(payload, dict):
        return normalize_digest_mode(payload.get(key), "ranked")
    return "ranked"


def digest_target(mode: str | None = None) -> int | None:
    """Selection target for a mode: None (natural count) in all mode,
    TOP_DIGEST_COUNT in ranked mode. Reads module globals at call time."""
    mode = normalize_digest_mode(mode if mode is not None else DIGEST_MODE, "all")
    return None if mode == "all" else TOP_DIGEST_COUNT

# Zero-Cloud / Direct-Meta Stream Configuration
# CONTRACT-PAIR: Must match DigestDataService.swift:directManifestURL (".../data_direct.json") (AUDIT-071)
def direct_pages_manifest_url() -> str:
    """Dynamic manifest URL derived at call time from PAGES_BASE_URL."""
    base = PAGES_BASE_URL.rstrip("/")
    return f"{base}/data_direct.json"


def direct_manifest_file() -> Path:
    """Dynamic path to data_direct.json derived at call time from SITE_DIR."""
    return SITE_DIR / "data_direct.json"


def direct_deployed_week_file() -> Path:
    """Dynamic path to deployed_direct_week.json derived at call time from DATA_DIR."""
    return DATA_DIR / "deployed_direct_week.json"


SMTP_PORT = _env_int("SMTP_PORT", 587, 1, 65535)
SMTP_USER = os.getenv("SMTP_USER", os.getenv("SMTP_USERNAME", "")).strip()
SMTP_PASS = os.getenv("SMTP_PASS", os.getenv("SMTP_PASSWORD", "")).strip().strip('"')
NOTIFICATION_EMAIL = os.getenv("NOTIFICATION_EMAIL", os.getenv("RECIPIENT_EMAIL", "")).strip()
SKIP_EMAIL = _env_bool("SKIP_EMAIL", False)
CHECKPOINT_TTL_HOURS = _env_float("CHECKPOINT_TTL_HOURS", 24.0)

# Pipeline & Retention Limits (Default: 1 week rolling archive)
RETENTION_WEEKS = _env_int("RETENTION_WEEKS", 1, 1, 52)
RETENTION_DAYS = _env_int("RETENTION_DAYS", RETENTION_WEEKS * 7 + 1, 1, 365)
TOP_DIGEST_COUNT = _env_int("TOP_DIGEST_COUNT", 250, 1, 1000)
MAX_PER_CREATOR = _env_int("MAX_PER_CREATOR", 4, 1, 50)
# Favorites: creators whose taste aligns with the owner. Ranker guarantees
# FAVORITE_GUARANTEED_PICKS base picks each (vs 1 for everyone else), raises
# their per-creator cap to FAVORITE_MAX_PER_CREATOR, and multiplies their
# viral scores by FAVORITE_SCORE_BOOST so non-viral reels still clear the
# fill. Marked per-source via "favorite": true in sources.json.
FAVORITE_GUARANTEED_PICKS = _env_int("FAVORITE_GUARANTEED_PICKS", 2, 1, 10)
FAVORITE_MAX_PER_CREATOR = _env_int("FAVORITE_MAX_PER_CREATOR", 8, 1, 50)
FAVORITE_SCORE_BOOST = _env_float("FAVORITE_SCORE_BOOST", 1.5)
# Tier 3 (external feed discovery) deprecated in cookie-free mode.
# Kept for backward compatibility with existing tests.
MAX_EXTERNAL_SHARE = _env_float("MAX_EXTERNAL_SHARE", 0.40)
MAX_FEED_EVALUATIONS = _env_int("MAX_FEED_EVALUATIONS", 1000, 100, 2000)
# High-signal bar for Tier 3 externals: visible likes, or (likes hidden)
# comment count. Lowering this raises the hit rate (fewer evals per find)
# but admits weaker reels; the estimator below reports the tradeoff.
MIN_EXTERNAL_LIKES = _env_int("MIN_EXTERNAL_LIKES", 25000, 1000, 1000000)
MIN_EXTERNAL_COMMENTS = _env_int("MIN_EXTERNAL_COMMENTS", 150, 10, 10000)
# Cooldown after mass-following a fresh account (new accounts get flagged
# for follow-then-scrape bursts). Refuses scrape starts within this window
# of a high-velocity follow burst unless --force is passed.
FOLLOW_COOLDOWN_HOURS = _env_float("FOLLOW_COOLDOWN_HOURS", 48.0)
FOLLOW_BURST_THRESHOLD = _env_int("FOLLOW_BURST_THRESHOLD", 20, 1, 1000)
# Warming mode for young accounts: multiplies creator/enrich pauses to slow
# the run down. Auto-enabled while the account is < 14 days past its first
# follow burst; TRUST_WARMING=0 forces off, =1 forces on.
TRUST_WARMING = os.getenv("TRUST_WARMING", "").strip()
# One-sided flood guard: no single category may exceed this share of the digest.
# (Replaces the old fixed 40/15/15/10/10/10 percentage targets.)
MAX_CATEGORY_SHARE = _env_float("MAX_CATEGORY_SHARE", 0.50)
MAX_FEED_BATCH_BYTES = _env_int("MAX_FEED_BATCH_BYTES", int(5.8 * 1024 * 1024 * 1024))  # 5.8 GB ceiling on weekly feed batch
R2_STORAGE_QUOTA_BYTES = 8 * 1024 * 1024 * 1024  # 8 GB ceiling: up to 5.8 GB weekly feed + 2.0 GB bookmarks cap + 200 MB buffer (under 10 GB free)

# Playback & UI Defaults
DEFAULT_PLAYBACK_SPEED = _env_float("DEFAULT_PLAYBACK_SPEED", 1.0)
AUTO_ADVANCE_DELAY_SECONDS = 0.5
AVAILABLE_SPEEDS = [1.0, 1.25, 1.5, 1.75, 2.0]

# Category Buckets (id/label/emoji drive digest filter chips; ranking no longer
# uses fixed percentage targets — see MAX_CATEGORY_SHARE)
CATEGORIES = [
    {"id": "all", "label": f"All Top {TOP_DIGEST_COUNT}", "emoji": "🔥"},
    {"id": "entertainment", "label": "Entertainment", "emoji": "🎬"},
    {"id": "finance", "label": "Finance", "emoji": "💰"},
    {"id": "ai_tech", "label": "AI & Tech", "emoji": "💻"},
    {"id": "niche", "label": "Niche", "emoji": "🧠"},
    {"id": "health", "label": "Health", "emoji": "🏋️"},
    {"id": "food", "label": "Food & Recipes", "emoji": "🥗"},
]

# File Locations
SOURCES_FILE = ROOT_DIR / "sources.json"
FOLLOWING_CACHE_FILE = DATA_DIR / "following_cache.json"
DIGEST_BATCH_FILE = DATA_DIR / "top100_digest.json"
WEEKLY_ARCHIVE_FILE = DATA_DIR / "archive_history.json"
WATCHED_FILE = DATA_DIR / "watched.json"
BLACKLIST_FILE = DATA_DIR / "blacklist.json"
LAST_RUN_FILE = DATA_DIR / "last_run.json"


def __getattr__(name: str) -> Any:
    if name == "DIRECT_PAGES_MANIFEST_URL":
        return direct_pages_manifest_url()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
