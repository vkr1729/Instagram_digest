"""
test_digest_mode_all.py — DIGEST_MODE="all": no ranking, no caps, every reel
in the window grouped by creator (sources.json order, oldest first), suggested
creators last. No browser, network, R2, or mail is touched.
"""

from __future__ import annotations

import json
import time
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import config
import extractor
import main
import notifier
import ranker
import site_builder


@pytest.fixture(autouse=True)
def _all_mode_isolation(monkeypatch, tmp_path):
    monkeypatch.setattr(time, "sleep", lambda s: None)
    bl = tmp_path / "blacklist.json"
    bl.write_text(json.dumps({"creators": ["banned"]}), encoding="utf-8")
    monkeypatch.setattr(config, "BLACKLIST_FILE", bl)
    monkeypatch.setattr(config, "DIGEST_MODE", "all")
    monkeypatch.setenv("DIGEST_MODE", "all")


SOURCES = [
    {"handle": "zed", "name": "Zed", "category": "tech", "enabled": True},
    {"handle": "amy", "name": "Amy", "category": "food", "enabled": True, "favorite": True},
    {"handle": "off", "category": "finance", "enabled": False},
    {"handle": "banned", "category": "finance", "enabled": True},
]
RECS = [
    {"handle": "sugg2", "name": "S2", "category": "health"},
    {"handle": "amy", "category": "food"},       # already followed: stays in followed block
    {"handle": "sugg1", "name": "S1", "category": "niche"},
]


def _reel(rid, handle, ts, **kw):
    return {"id": rid, "creator_handle": handle, "timestamp": ts, **kw}


# ---------------------------------------------------------------- ordering

def test_order_all_reels_groups_by_source_order_oldest_first_suggested_last():
    cands = [
        _reel("s1-new", "sugg1", 300), _reel("s1-old", "sugg1", 100),
        _reel("a-new", "amy", 500), _reel("z-mid", "zed", 200),
        _reel("a-old", "amy", 50), _reel("z-old", "zed", 20),
        _reel("s2", "sugg2", 10), _reel("z-new", "zed", 900),
    ]
    out = ranker.order_all_reels(cands, SOURCES, RECS)
    assert [r["id"] for r in out] == [
        "z-old", "z-mid", "z-new",      # followed, sources.json order (zed before amy)
        "a-old", "a-new",
        "s2",                           # suggested, recommendation-list order
        "s1-old", "s1-new",
    ]
    assert [r["rank"] for r in out] == list(range(1, 9))
    assert out[0]["rank_display"] == "#01"
    assert [r["is_recommended"] for r in out] == [False] * 5 + [True] * 3
    zed = out[0]
    assert zed["category"] == "ai_tech"          # alias applied
    assert zed["creator_name"] == "Zed"
    assert zed["archetype"] == "educational"
    assert out[3]["is_favorite"] is True


def test_order_all_reels_drops_blacklisted_disabled_unknown_and_dupes():
    cands = [
        _reel("b1", "banned", 1), _reel("o1", "off", 1), _reel("x1", "stranger", 1),
        _reel("dup", "zed", 5), _reel("dup", "sugg1", 1), {"creator_handle": "zed"},
        "garbage",
    ]
    out = ranker.order_all_reels(cands, SOURCES, RECS)
    assert [(r["id"], r["creator_handle"]) for r in out] == [("dup", "zed")]


def test_order_all_reels_unknown_timestamps_last_and_source_handle_wins():
    cands = [
        _reel("collab", "someone_else", 30, source_handle="zed", grid_index=0),
        _reel("nots", "zed", "garbage"),
        _reel("early", "zed", 10),
    ]
    out = ranker.order_all_reels(cands, SOURCES, [])
    assert [r["id"] for r in out] == ["early", "collab", "nots"]
    assert out[2]["timestamp"] == 0
    assert all("source_handle" not in r and "grid_index" not in r for r in out)
    assert out[1]["creator_handle"] == "someone_else"   # display owner untouched


# ---------------------------------------------------------------- config

def test_env_choice_defaults_and_validation(monkeypatch):
    monkeypatch.delenv("DIGEST_MODE", raising=False)
    assert config._env_choice("DIGEST_MODE", config.DIGEST_MODES, "all") == "all"
    monkeypatch.setenv("DIGEST_MODE", " RANKED ")
    assert config._env_choice("DIGEST_MODE", config.DIGEST_MODES, "all") == "ranked"
    monkeypatch.setenv("DIGEST_MODE", "bogus")
    with pytest.warns(RuntimeWarning):
        assert config._env_choice("DIGEST_MODE", config.DIGEST_MODES, "all") == "all"


def test_mode_helpers(monkeypatch):
    monkeypatch.setattr(config, "TOP_DIGEST_COUNT", 250)
    assert config.digest_target("all") is None
    assert config.digest_target("ranked") == 250
    assert config.digest_target() is None                 # DIGEST_MODE=all
    assert config.digest_mode_of({}) == "ranked"          # legacy files
    assert config.digest_mode_of({"mode": "all"}) == "all"
    assert config.digest_mode_of("nope") == "ranked"
    assert config.normalize_digest_mode("x", "all") == "all"


# ---------------------------------------------------------------- helpers

def test_min_deploy_items(monkeypatch):
    monkeypatch.setattr(main, "MIN_DEPLOY_ITEMS", 150)
    assert main._min_deploy_items("ranked") == 150
    assert main._min_deploy_items(None) == 150
    assert main._min_deploy_items("all") == 1
    assert main._min_deploy_items("all", "weekly") == 1
    # Ad-hoc never shrinks the live digest.
    config.DIGEST_BATCH_FILE.write_text(json.dumps({"items": [{"id": str(i)} for i in range(7)]}))
    assert main._min_deploy_items("all", "ad-hoc") == 7
    config.DIGEST_BATCH_FILE.unlink()
    assert main._min_deploy_items("all", "ad-hoc") == 1


def test_discovery_depth():
    assert main._discovery_depth("food", 15, "all") == 15
    assert main._discovery_depth("finance", 15, "all") == 15
    assert main._discovery_depth("food", 15, "ranked") == 6
    assert main._discovery_depth("finance", 15, "ranked") == 5
    assert main._discovery_depth("finance", 0, "all") == 1


def test_enrich_queue_dedupes_and_drops_blacklisted():
    cands = [_reel("a", "zed", 0), _reel("a", "amy", 0), _reel("b", "banned", 0),
             {"creator_handle": "zed"}, _reel("c", "x", 0, source_handle="amy")]
    assert [c["id"] for c in main._all_mode_enrich_queue(cands)] == ["a", "c"]


def test_resequence_ranks_renames_files(tmp_path):
    p2 = tmp_path / "02_zed_b.mp4"
    p5 = tmp_path / "05_amy_c.mp4"
    p2.write_bytes(b"x")
    p5.write_bytes(b"y")
    reels = [{"id": "b", "rank": 2}, {"id": "c", "rank": 5}]
    paths = {"b": p2, "c": p5}
    main._resequence_ranks(reels, paths)
    assert [(r["rank"], r["rank_display"]) for r in reels] == [(1, "#01"), (2, "#02")]
    assert paths["b"].name == "01_zed_b.mp4" and paths["b"].read_bytes() == b"x"
    assert paths["c"].name == "02_amy_c.mp4" and paths["c"].read_bytes() == b"y"


def test_sync_progress_usable_mode_key():
    base = {"version": 1, "limit_per_creator": 15, "since_timestamp": None,
            "stage": "enriched", "cookie_free": False, "saved_at": time.time()}
    kw = dict(limit_per_creator=15, since_timestamp=None, banked_age_days=0)
    assert main._sync_progress_usable(base, resume=False, digest_mode="ranked", **kw)
    assert not main._sync_progress_usable(base, resume=False, digest_mode="all", **kw)
    assert main._sync_progress_usable(base, resume=True, digest_mode="all", **kw)
    tagged = {**base, "digest_mode": "all"}
    assert main._sync_progress_usable(tagged, resume=False, digest_mode="all", **kw)
    assert not main._sync_progress_usable(tagged, resume=False, digest_mode="ranked", **kw)


# ---------------------------------------------------------------- end to end

NOW = int(time.time())
DAY = 86400
# grid order is newest-first; "pin" is a pinned old reel at the top of zed's grid
GRIDS = {
    "zed": [("z-pin", NOW - 90 * DAY, True), ("z3", NOW - 1 * DAY, False), ("z2", NOW - 3 * DAY, False),
            ("z1", NOW - 5 * DAY, False), ("z-old", NOW - 9 * DAY, False), ("z-older", NOW - 12 * DAY, False)],
    "amy": [("a1", NOW - 2 * DAY, False)],
    "sugg1": [("s1b", NOW - 1 * DAY, False), ("s1a", NOW - 6 * DAY, False)],
    "sugg2": [("s2-old", NOW - 20 * DAY, False)],
}
META = {rid: (h, ts, pin) for h, grid in GRIDS.items() for rid, ts, pin in grid}


@contextmanager
def _all_sync_env(tmp_path, extract_calls, enrich_calls):
    session_mock = MagicMock()

    def _extract(handle, **kw):
        extract_calls.append((handle, kw.get("max_reels"), kw.get("include_pinned")))
        return [{"id": rid, "url": f"https://www.instagram.com/reel/{rid}/", "creator_handle": handle,
                 "timestamp": 0, "is_pinned": pin} for rid, _, pin in GRIDS.get(handle, [])]

    def _enrich(r, **kw):
        enrich_calls.append(r["id"])
        h, ts, pin = META[r["id"]]
        return {"id": r["id"], "url": r["url"], "creator_handle": h, "timestamp": ts,
                "is_pinned": pin, "video_cdn_url": f"https://cdn.example/{r['id']}.mp4"}

    def _download(url, dest, **kw):
        Path(dest).parent.mkdir(parents=True, exist_ok=True)
        Path(dest).write_bytes(b"v")
        return True

    with (
        patch.object(config, "R2_ACCOUNT_ID", ""),
        patch.object(config, "VIDEOS_DIR", tmp_path / "videos"),
        patch.object(extractor, "InstagramSession", return_value=MagicMock(
            __enter__=MagicMock(return_value=session_mock),
            __exit__=MagicMock(return_value=False))),
        # extractor.load_sources already drops blacklisted creators.
        patch.object(extractor, "load_sources",
                     return_value=[dict(s) for s in SOURCES if s["handle"] != "banned"]),
        patch.object(extractor, "human_pause", lambda *a, **k: None),
        patch.object(extractor, "extract_creator_reels", side_effect=_extract),
        patch.object(extractor, "extract_single_reel_metadata", side_effect=_enrich),
        patch.object(extractor, "download_reel_video", side_effect=_download),
        patch.object(extractor, "extract_external_reels_from_feed",
                     side_effect=AssertionError("Tier 3 must not run in all mode")),
        patch.object(main.ranker, "rank_top_reels",
                     side_effect=AssertionError("ranking must not run in all mode")),
        patch("recommendations.refresh_recommendations", return_value=[dict(r) for r in RECS]),
        patch("recommendations.load_recommended_creators", return_value=[]),
        patch.object(main.storage_r2, "upload_reel_to_r2",
                     side_effect=lambda p, week_id, key_name, existing_keys: f"https://r2.example/{key_name}"),
        patch.object(main.storage_r2, "purge_expired_r2_objects", return_value=None),
        patch.object(main.storage_r2, "purge_unreferenced_r2_videos", return_value=None),
        patch.object(main.storage_r2, "purge_expired_local_videos", return_value=None),
        patch.object(main.storage_r2, "get_existing_r2_keys", return_value=set()),
        patch.object(main.site_builder, "build_site", return_value=(Path("r"), Path("l"))) as build,
    ):
        yield build


def test_all_mode_end_to_end(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "MIN_DEPLOY_ITEMS", 150)   # ranked floor must not apply
    extract_calls, enrich_calls = [], []
    with _all_sync_env(tmp_path, extract_calls, enrich_calls) as build:
        rc = main.run_full_sync(deploy=False, cookie_free=True, days_back=7, limit_per_creator=15)
    assert rc == 0

    # Discovery: full depth + pinned for followed and every suggested creator.
    assert ("zed", 15, True) in extract_calls and ("amy", 15, True) in extract_calls
    assert ("sugg1", 15, True) in extract_calls and ("sugg2", 15, True) in extract_calls
    assert not any(h in ("banned", "off") for h, _, _ in extract_calls)

    # Early stop: z-old (first non-pinned pre-window reel, grid index 4) stops
    # zed, so z-older is never fetched; the old pinned reel does not stop it.
    assert "z-old" in enrich_calls and "z-older" not in enrich_calls
    assert "z-pin" in enrich_calls

    digest = json.loads(config.DIGEST_BATCH_FILE.read_text(encoding="utf-8"))
    assert digest["mode"] == "all"
    assert [i["id"] for i in digest["items"]] == ["z1", "z2", "z3", "a1", "s1a", "s1b"]
    assert [i["rank"] for i in digest["items"]] == [1, 2, 3, 4, 5, 6]
    assert [i["is_recommended"] for i in digest["items"]] == [False] * 4 + [True] * 2
    passed = build.call_args.kwargs["digest_data"]
    assert passed["mode"] == "all" and len(passed["items"]) == 6
    assert sorted(p.name for p in (tmp_path / "videos").rglob("*.mp4"))[0].startswith("01_")


def test_all_mode_early_stop_resume_skips_stopped_creators(tmp_path, monkeypatch):
    """A crash mid-enrichment banks enrich_stopped; the resume never refetches them."""
    monkeypatch.setattr(main, "ENRICH_BANK_EVERY", 1)
    extract_calls, enrich_calls = [], []

    class _Crash(BaseException):
        pass

    real_enrich = None
    with _all_sync_env(tmp_path, extract_calls, enrich_calls):
        real_enrich = extractor.extract_single_reel_metadata.side_effect

        def _crash_after_zed(r, **kw):
            # Visit order: amy (food), zed (non-canonical category, last),
            # then suggested sugg1 (niche) — crash once zed has been stopped.
            if r["id"] == "s1b":
                raise _Crash()
            return real_enrich(r, **kw)

        extractor.extract_single_reel_metadata.side_effect = _crash_after_zed
        with pytest.raises(_Crash):
            main.run_full_sync(deploy=False, cookie_free=True)

    progress = sorted(config.DATA_DIR.glob("sync_progress_*.json"))
    assert len(progress) == 1
    banked = json.loads(progress[0].read_text(encoding="utf-8"))
    assert banked["digest_mode"] == "all"
    assert banked["enrich_stopped"] == ["zed"]

    extract_calls.clear()
    enrich_calls.clear()
    with _all_sync_env(tmp_path, extract_calls, enrich_calls):
        assert main.run_full_sync(deploy=False, cookie_free=True, resume=True) == 0
    assert extract_calls == []                      # discovery fully banked
    assert not any(rid.startswith("z") for rid in enrich_calls)
    digest = json.loads(config.DIGEST_BATCH_FILE.read_text(encoding="utf-8"))
    assert [i["id"] for i in digest["items"]] == ["z1", "z2", "z3", "a1", "s1a", "s1b"]


def test_all_mode_adhoc_never_shrinks_live_digest(tmp_path):
    live = {"run_date": "2026-11-28", "mode": "all", "items": [{"id": f"L{i}"} for i in range(50)]}
    config.DIGEST_BATCH_FILE.write_text(json.dumps(live), encoding="utf-8")
    extract_calls, enrich_calls = [], []
    with _all_sync_env(tmp_path, extract_calls, enrich_calls):
        rc = main.run_full_sync(deploy=True, cookie_free=True, kind="ad-hoc",
                                since_timestamp=NOW - 7 * DAY)
    assert rc == 2
    assert json.loads(config.DIGEST_BATCH_FILE.read_text(encoding="utf-8")) == live
    paused = json.loads(sorted(config.DATA_DIR.glob("sync_progress_*.json"))[0].read_text())
    assert paused["stage"] == "shortfall_paused" and "deficit" not in paused


def test_all_mode_byte_budget_skipped_in_direct_mode(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DIRECT_STREAM_MODE", True)
    monkeypatch.setattr(config, "MAX_FEED_BATCH_BYTES", 1)
    monkeypatch.setattr(main, "_filter_direct_playable", lambda reels: (list(reels), []))
    monkeypatch.setattr(main.site_builder, "_pick_playable", lambda r: r.get("video_cdn_url"))
    extract_calls, enrich_calls = [], []
    with _all_sync_env(tmp_path, extract_calls, enrich_calls):
        assert main.run_full_sync(deploy=False, cookie_free=True) == 0
    digest = json.loads(config.DIGEST_BATCH_FILE.read_text(encoding="utf-8"))
    assert len(digest["items"]) == 6 and not digest.get("budget_capped")


# ---------------------------------------------------------------- consumers

def test_expand_refuses_all_mode_digest():
    config.DIGEST_BATCH_FILE.write_text(json.dumps({"run_date": "2026-11-28", "mode": "all",
                                                    "items": [{"id": "x"}]}))
    ck = config.DATA_DIR / "expand_checkpoint_2026-11-28.json"
    ck.write_text("{}")
    with patch.object(main, "_alert_sync_abort") as alert:
        assert main._run_expand(target_count=10) == 2
    assert alert.called and not ck.exists()


def test_deploy_floors_follow_manifest_mode(tmp_path, monkeypatch):
    assert site_builder._direct_deploy_floor({"mode": "all"}) == 1
    monkeypatch.setattr(config, "TOP_DIGEST_COUNT", 250)
    assert site_builder._direct_deploy_floor({}) == 150
    monkeypatch.setattr(config, "DIRECT_STREAM_MODE", True)
    monkeypatch.setattr(config, "SITE_DIR", tmp_path)
    (tmp_path / "data_direct.json").write_text(json.dumps({"mode": "all", "items": [{"id": "a"}]}))
    with patch.object(main, "_publish_digest", return_value=True) as pub:
        assert main._deploy_only() == 0
    assert pub.called


def test_notifier_no_shortfall_without_target():
    msg = notifier.build_email_message(week_id="2026-11-28", count=3, target=None)
    assert "Shortfall" not in msg.as_string()


def test_health_report_all_mode():
    config.DIGEST_BATCH_FILE.write_text(json.dumps({"run_date": "2026-11-28", "mode": "all",
                                                    "items": [{"id": "x"}]}))
    with patch("urllib.request.urlopen", side_effect=OSError("offline")):
        report = notifier.collect_health_report()
    assert report["digest_target"] is None and report["digest_ok"] is True
    subject = notifier.build_health_report_message(report)["Subject"]
    assert "/None" not in subject and "(1 reels)" in subject


def test_digest_status_api_all_mode(tmp_path, monkeypatch):
    from tests.test_overnight_round2 import _LiveServer
    (config.DIGESTS_DIR / "2026-11-28.json").write_text(json.dumps(
        {"mode": "all", "items": [{"id": "a", "creator_handle": "zed"}]}))
    srv = _LiveServer(tmp_path, monkeypatch)
    try:
        status, data = srv.api_get("/api/digest-status")
    finally:
        srv.close()
    assert status == 200
    assert data["mode"] == "all" and data["target"] is None and data["shortfall"] == 0
    assert data["count"] == 1


def test_templates_render_all_label(tmp_path, monkeypatch):
    from jinja2 import Environment, FileSystemLoader
    env = Environment(loader=FileSystemLoader(str(config.TEMPLATES_DIR)))
    html_all = env.get_template("viewer.html").render(items=[{"id": "a"}] * 3, digest_mode="all",
                                                      available_weeks=[], week_id="w")
    html_ranked = env.get_template("viewer.html").render(items=[{"id": "a"}] * 3, digest_mode="ranked",
                                                         available_weeks=[], week_id="w")
    assert "All 3" in html_all and "Top 3" not in html_all
    assert "Top 3" in html_ranked
    modals = (config.TEMPLATES_DIR / "partials" / "modals.html").read_text()
    assert "Digest Order" in modals and "Fair-Share Viral" not in modals
    swift = (config.ROOT_DIR / "Sources/InstagramDigest/Views/Modals/SettingsSheetView.swift").read_text()
    assert 'Text("Digest Order")' in swift


def test_healthcheck_floor_is_mode_aware():
    text = (config.ROOT_DIR / "healthcheck.sh").read_text()
    assert 'config.digest_mode_of(d) == "all"' in text


def test_cli_mode_flag(monkeypatch):
    seen = {}
    monkeypatch.setattr(main, "run_full_sync", lambda **kw: seen.update(kw) or 0)
    monkeypatch.setattr(main, "_follow_cooldown_active", lambda *a, **k: False, raising=False)
    monkeypatch.setattr("sys.argv", ["main.py", "--sync", "--dry-run", "--mode", "ranked"])
    assert main.main() == 0
    assert seen["digest_mode"] == "ranked"
    monkeypatch.setattr("sys.argv", ["main.py", "--sync", "--mode", "foo"])
    with pytest.raises(SystemExit):
        main.main()


def test_all_mode_login_wall_aborts_instead_of_publishing_tiny_digest(tmp_path, monkeypatch):
    """Review fix (High): with no 150 floor, a mid-run wall (every reel unreadable)
    must bank and abort, never replace the live digest with a near-empty one."""
    monkeypatch.setattr(main, "ENRICH_GLOBAL_FAIL_ABORT", 3)
    live = {"run_date": "2026-11-28", "mode": "all", "items": [{"id": "L1"}]}
    config.DIGEST_BATCH_FILE.write_text(json.dumps(live), encoding="utf-8")
    extract_calls, enrich_calls = [], []
    with _all_sync_env(tmp_path, extract_calls, enrich_calls):
        extractor.extract_single_reel_metadata.side_effect = lambda r, **kw: (
            enrich_calls.append(r["id"]) or None)
        assert main.run_full_sync(deploy=True, cookie_free=True) == 2
    assert len(enrich_calls) == 3
    assert json.loads(config.DIGEST_BATCH_FILE.read_text(encoding="utf-8")) == live
    banked = json.loads(sorted(config.DATA_DIR.glob("sync_progress_*.json"))[0].read_text())
    assert banked["stage"] == "enriched" and banked["digest_mode"] == "all"
