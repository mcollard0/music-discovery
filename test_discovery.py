import json
import sqlite3
import tempfile
import argparse
import contextlib
import io
import requests
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

from config_loader import LEGACY_SETTING_RENAMES, normalize_config
from discover import Catalog, DiskCatalog, FAILED_CANDIDATE_RETRY_SECONDS, Network, REQUEST_MAX_BYTES, State, StopRun, candidates, download, find_video, identity, metadata, new_summary, process_requests, read_request, recording_matches, review_video_candidates, run, safe_name, send_telegram_summary, telegram_message, video_match_summary, video_matches
from lyrics_bridge import has_sidecar


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)

    def tearDown(self):
        self.temporary.cleanup()

    def test_limits_survive_restart_and_do_not_count_failed_reservations(self):
        first = State(self.root, "America/Chicago")
        first.reserve("requests", 2)
        first.db.close()
        second = State(self.root, "America/Chicago")
        second.reserve("requests", 2)
        with self.assertRaises(StopRun):
            second.reserve("requests", 2)
        self.assertEqual(second.counts()["requests"], 2)
        self.assertEqual(second.counts()["downloads"], 0)
        second.db.close()

    def test_artist_title_history_is_indexed_and_survives_restart(self):
        first = State(self.root, "America/Chicago")
        track = {"artist": "Björk", "title": "It's Oh So Quiet", "category": "90s"}
        first.remember(track, "error", detail="Temporary failure", retry=86400)
        first.db.close()
        second = State(self.root, "America/Chicago")
        matched = second.track({"artist": "BJORK", "title": "IT’S OH SO QUIET"})
        self.assertEqual(matched["status"], "error")
        history = second.db.execute("SELECT status,detail FROM attempt_history WHERE artist_key=? AND title_key=?",
                                    ("bjork", "it s oh so quiet")).fetchall()
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["detail"], "Temporary failure")
        self.assertAlmostEqual(matched["retry_at"] - time.time(), FAILED_CANDIDATE_RETRY_SECONDS, delta=5)
        plan = second.db.execute("EXPLAIN QUERY PLAN SELECT * FROM tracks WHERE artist_key=? AND title_key=?",
                                 ("bjork", "it s oh so quiet")).fetchone()[3]
        self.assertIn("track_artist_title", plan)
        second.db.close()

    def test_discovery_expands_to_five_pages_in_all_three_categories(self):
        state = State(self.root, "America/Chicago")
        network = Mock()
        network.state = state
        network.config = {"tags": {"edm": ["edm"], "80s": ["80s"], "90s": ["90s"]}}
        pages = []
        def source(_network, category, tag, page):
            pages.append((category, page))
            return [{"artist": "Artist", "title": f"{category} page {page}", "category": category}]
        with patch("discover.chart", side_effect=source):
            tracks = list(candidates(network))
        self.assertEqual(len(tracks), 15)
        self.assertEqual(set(pages), {(category, page) for category in ("edm", "80s", "90s") for page in range(1, 6)})
        self.assertEqual([t["category"] for t in tracks[:3]], ["edm", "80s", "90s"])
        state.close()

    def test_request_ceiling_resets_per_run_but_daily_statistics_persist(self):
        state = State(self.root, "America/Chicago")
        config = {"max_run_requests": 2, "daily_requests": 100, "request_delay_sec": 0, "user_agent": "test"}
        first = Network(config, state)
        first.pace()
        first.pace()
        with self.assertRaisesRegex(StopRun, "Run request ceiling"):
            first.pace()
        second = Network(config, state)
        second.pace()
        second.pace()
        self.assertEqual(state.counts()["requests"], 4)
        state.close()

    def test_manual_add_network_bypasses_request_quotas_but_not_cooldown(self):
        state = State(self.root, "America/Chicago")
        config = {"max_run_requests": 1, "daily_requests": 1, "request_delay_sec": 0, "user_agent": "test"}
        network = Network(config, state)
        network.manual_add = True
        network.pace()
        network.pace()
        self.assertEqual(state.counts()["requests"], 0)
        state.set_setting("cooldown", time.time() + 60)
        with self.assertRaisesRegex(StopRun, "Provider cooldown"):
            network.pace()
        state.close()

    def test_yt_dlp_failure_logs_return_code_and_stderr(self):
        state = State(self.root, "America/Chicago")
        config = {"yt_dlp": "yt-dlp", "max_run_requests": 2, "daily_requests": 100, "request_delay_sec": 0, "user_agent": "test"}
        result = Mock(returncode=2, stdout="", stderr="ERROR: requested format is not available")
        with patch("discover.subprocess.run", return_value=result), self.assertLogs("music-discovery", "WARNING") as logs:
            with self.assertRaisesRegex(RuntimeError, "requested format is not available"):
                Network(config, state).yt(["https://example.invalid/video"])
        self.assertIn("yt-dlp failed with exit code 2: ERROR: requested format is not available", logs.output[0])
        state.close()

    def test_legacy_second_settings_are_normalized_and_conflicts_rejected(self):
        legacy = {key: index for index, key in enumerate(LEGACY_SETTING_RENAMES, start=1)}
        with self.assertLogs("music-discovery-config", "WARNING") as logs:
            normalized = normalize_config(legacy)
        self.assertEqual(normalized, {canonical: index for index, canonical in enumerate(LEGACY_SETTING_RENAMES.values(), start=1)})
        self.assertEqual(len(logs.output), len(LEGACY_SETTING_RENAMES))
        with self.assertRaisesRegex(ValueError, "minimum_duration.*minimum_duration_sec"):
            normalize_config({"minimum_duration": 60, "minimum_duration_sec": 60})

    def test_song_limit_overrides_config_and_skips_do_not_use_success_goal(self):
        state_dir = self.root / "state"
        config = {"state_dir": str(state_dir), "timezone": "America/Chicago", "songs_per_run": 2,
                  "max_candidate_checks": 100, "media_root": str(self.root), "jellyfin_database": "unused"}
        initial = State(state_dir, config["timezone"])
        # Old candidate/attempt totals must not prevent reaching the goal.
        initial.db.execute("UPDATE daily SET downloads=7,candidates=20,attempts=5")
        initial.db.commit()
        initial.db.close()
        tracks = [{"artist": "Artist", "title": title, "category": "edm"}
                  for title in ("Owned", "Rejected", "Failed download", "Good A", "Good B", "Extra")]
        catalog = Mock()
        catalog.contains.side_effect = lambda t: t["title"] == "Owned"
        catalog.keys = set()
        disk = Mock()
        disk.contains.return_value = False
        attempted = []
        def validate(network, track):
            if track["title"] == "Rejected":
                raise ValueError("No matching recording")
            track["url"] = "https://example.invalid/song"
        def fetch(network, track):
            network.state.increment("attempts")
            attempted.append(track["title"])
            if track["title"] == "Failed download":
                raise RuntimeError("Download failed")
            with network.state.db:
                network.state.db.execute("UPDATE daily SET downloads=downloads+1")
            path = self.root / (track["title"] + ".mp3")
            path.touch()
            network.state.remember(track, "downloaded", path=str(path))
            return path
        args = argparse.Namespace(dry_run=False, artist=None, title=None, category="edm", url=None,
                                  retry=False, candidate_limit=None, song_limit=3, telegram_summary=False)
        with patch("discover.ensure_media"), patch("discover.Catalog", return_value=catalog), \
             patch("discover.DiskCatalog", return_value=disk), patch("discover.Network", side_effect=lambda c,s: argparse.Namespace(state=s)), \
             patch("discover.candidates", return_value=iter(tracks)), patch("discover.metadata"), \
             patch("discover.find_video", side_effect=validate), patch("discover.download", side_effect=fetch), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(run(config, args), 0)
        self.assertEqual(attempted, ["Failed download", "Good A", "Good B", "Extra"])
        report = json.loads((state_dir / "last-run.json").read_text())
        self.assertEqual(report["stop_reason"], "goal_reached")
        self.assertEqual(report["goal"], 3)
        self.assertEqual(report["target_this_run"], 3)
        self.assertEqual(report["daily"]["downloads"], 10)
        self.assertEqual(report["daily"]["attempts"], 9)
        self.assertEqual([t["title"] for t in report["processed"]], ["Good A", "Good B", "Extra"])
        self.assertEqual(report["summary"]["counts"], {"searched": 5, "already_present": 1, "failures": 2, "added": 3})
        self.assertEqual([t["title"] for t in report["summary"]["added"]], ["Good A", "Good B", "Extra"])
        restarted = State(state_dir, config["timezone"])
        # A new invocation has a fresh goal even after nine successes today.
        self.assertEqual(restarted.remaining(2), 2)
        failed = restarted.track({"artist": "Artist", "title": "Failed download"})
        self.assertAlmostEqual(failed["retry_at"] - time.time(), FAILED_CANDIDATE_RETRY_SECONDS, delta=5)
        restarted.db.close()
    def test_explicit_url_bypasses_cached_eligible_candidate(self):
        state_dir = self.root / "state"
        config = {"state_dir": str(state_dir), "timezone": "America/Chicago", "songs_per_run": 1,
                  "max_candidate_checks": 1, "media_root": str(self.root), "jellyfin_database": "unused"}
        track = {"artist": "Artist", "title": "Song", "category": "edm", "url": "https://example.invalid/cached", "video_id": "cached"}
        state = State(state_dir, config["timezone"])
        state.remember(track, "eligible")
        state.close()
        args = argparse.Namespace(dry_run=True, artist="Artist", title="Song", category="edm",
                                  url="https://example.invalid/explicit", retry=True, candidate_limit=None,
                                  song_limit=None, telegram_summary=False)
        catalog = Mock()
        catalog.contains.return_value = False
        catalog.keys = set()
        disk = Mock()
        disk.contains.return_value = False
        def validate(_network, candidate):
            self.assertEqual(candidate["url"], args.url)
            candidate["video_id"] = "explicit"
        with patch("discover.ensure_media"), patch("discover.Catalog", return_value=catalog), \
             patch("discover.DiskCatalog", return_value=disk), patch("discover.Network", side_effect=lambda c,s: argparse.Namespace(state=s)), \
             patch("discover.metadata"), patch("discover.find_video", side_effect=validate) as find, \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(run(config, args), 0)
        find.assert_called_once()
        report = json.loads((state_dir / "last-run.json").read_text())
        self.assertEqual(report["processed"][0]["url"], args.url)

    def test_video_matches_returns_distinct_ranked_candidates_and_display_data(self):
        track = {"artist": "Artist", "title": "Song"}
        original = {"id": "original", "title": "Artist - Song (Original Mix)", "artist": "Artist",
                    "channel": "Artist", "duration": 240, "webpage_url": "https://example.invalid/original"}
        remix = {"id": "remix", "title": "Artist - Song (Remix)", "artist": "Artist",
                 "channel": "Artist", "duration": 240, "webpage_url": "https://example.invalid/remix"}
        network = Mock()
        network.config = {"minimum_duration_sec": 60, "maximum_duration_sec": 900, "youtube_search_results": 10}
        network.yt.side_effect = [
            json.dumps({"entries": [original, remix]}), json.dumps(original), json.dumps(remix),
            json.dumps({"entries": [original]}), json.dumps(original),
        ]
        matches = video_matches(network, track)
        self.assertEqual([match["id"] for match in matches], ["original", "remix"])
        self.assertEqual(video_match_summary(matches[0], track),
                         {"artist": "Artist", "title": "Song (Original Mix)",
                          "url": "https://example.invalid/original", "video_id": "original"})

    def test_review_video_candidates_lists_unverified_search_results_under_their_actual_metadata(self):
        track = {"artist": "ashtin larold", "title": "ugly"}
        candidate = {"id": "ugly", "title": "UGLY", "channel": "86LOVE - Topic", "duration": 155}
        unrelated = {"id": "other", "title": "Another Result", "channel": "A Channel", "duration": 120}
        network = Mock()
        network.config = {"minimum_duration_sec": 60, "maximum_duration_sec": 900, "youtube_search_results": 10}
        network.yt.return_value = json.dumps({"entries": [candidate, unrelated]})
        self.assertEqual(review_video_candidates(network, track),
                         [{"artist": "86LOVE", "title": "UGLY", "url": "https://www.youtube.com/watch?v=ugly", "video_id": "ugly"},
                          {"artist": "A Channel", "title": "Another Result", "url": "https://www.youtube.com/watch?v=other", "video_id": "other"}])

    def test_selected_candidate_bypasses_automatic_matching_but_keeps_duration_validation(self):
        track = {"artist": "86LOVE", "title": "UGLY", "url": "https://example.invalid/ugly"}
        candidate = {"id": "ugly", "title": "Unrelated Upload", "channel": "Untrusted Channel", "duration": 155,
                     "webpage_url": track["url"]}
        network = Mock()
        network.config = {"minimum_duration_sec": 60, "maximum_duration_sec": 900}
        network.yt.return_value = json.dumps(candidate)
        self.assertEqual(find_video(network, track, selected_candidate=True)["id"], "ugly")
        self.assertEqual(track["url"], "https://example.invalid/ugly")

    def test_select_matches_reports_choices_without_downloading(self):
        state_dir = self.root / "state"
        config = {"state_dir": str(state_dir), "timezone": "America/Chicago", "songs_per_run": 1,
                  "max_candidate_checks": 1, "media_root": str(self.root), "jellyfin_database": "unused"}
        args = argparse.Namespace(dry_run=False, artist="Artist", title="Song", category=None, url=None,
                                  retry=False, candidate_limit=None, song_limit=None, telegram_summary=False,
                                  select_matches=True, report={})
        catalog = Mock()
        catalog.contains.return_value = False
        catalog.keys = set()
        disk = Mock()
        disk.contains.return_value = False
        matches = [
            {"id": "one", "title": "Artist - Song", "artist": "Artist", "channel": "Artist",
             "duration": 240, "webpage_url": "https://example.invalid/one"},
            {"id": "two", "title": "Artist - Song (Remix)", "artist": "Artist", "channel": "Artist",
             "duration": 240, "webpage_url": "https://example.invalid/two"},
        ]
        with patch("discover.ensure_media"), patch("discover.Catalog", return_value=catalog), \
             patch("discover.DiskCatalog", return_value=disk), \
             patch("discover.Network", side_effect=lambda _config, state: argparse.Namespace(state=state)), \
             patch("discover.metadata"), patch("discover.video_matches", return_value=matches), \
             patch("discover.download") as download_track, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(run(config, args), 0)
        download_track.assert_not_called()
        self.assertEqual(args.report["stop_reason"], "selection_required")
        self.assertEqual([match["url"] for match in args.report["selection"]["matches"]],
                         ["https://example.invalid/one", "https://example.invalid/two"])

    def test_select_matches_offers_fallback_candidate_when_requested_artist_has_no_match(self):
        state_dir = self.root / "state"
        config = {"state_dir": str(state_dir), "timezone": "America/Chicago", "songs_per_run": 1,
                  "max_candidate_checks": 1, "media_root": str(self.root), "jellyfin_database": "unused"}
        args = argparse.Namespace(dry_run=False, artist="ashtin larold", title="ugly", category=None, url=None,
                                  retry=False, candidate_limit=None, song_limit=None, telegram_summary=False,
                                  select_matches=True, report={})
        previous = State(state_dir, config["timezone"])
        previous.remember({"artist": "ashtin larold", "title": "ugly", "category": None}, "error",
                          detail="No unambiguous official recording in the first 10 search results",
                          retry=FAILED_CANDIDATE_RETRY_SECONDS)
        previous.close()
        catalog = Mock()
        catalog.contains.return_value = False
        catalog.keys = set()
        disk = Mock()
        disk.contains.return_value = False
        fallback = [{"artist": "86LOVE", "title": "UGLY", "url": "https://example.invalid/ugly", "video_id": "ugly"}]
        with patch("discover.ensure_media"), patch("discover.Catalog", return_value=catalog), \
             patch("discover.DiskCatalog", return_value=disk), \
             patch("discover.Network", side_effect=lambda _config, state: argparse.Namespace(state=state)), \
             patch("discover.metadata"), patch("discover.video_matches", return_value=[]), \
             patch("discover.review_video_candidates", return_value=fallback), patch("discover.download") as download_track, \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(run(config, args), 0)
        download_track.assert_not_called()
        self.assertEqual(args.report["selection"]["matches"], fallback)

    def test_youtube_search_result_override_is_applied_to_this_run(self):
        state_dir = self.root / "state"
        config = {"state_dir": str(state_dir), "timezone": "America/Chicago", "songs_per_run": 1,
                  "max_candidate_checks": 1, "media_root": str(self.root), "jellyfin_database": "unused",
                  "youtube_search_results": 10}
        args = argparse.Namespace(dry_run=True, artist="Artist", title="Song", category=None, url=None,
                                  retry=False, candidate_limit=None, song_limit=None, telegram_summary=False,
                                  youtube_search_results=100)
        catalog = Mock()
        catalog.contains.return_value = False
        catalog.keys = set()
        disk = Mock()
        disk.contains.return_value = False
        def validate(network, track):
            self.assertEqual(network.config["youtube_search_results"], 100)
            track["url"] = "https://example.invalid/song"
        with patch("discover.ensure_media"), patch("discover.Catalog", return_value=catalog), \
             patch("discover.DiskCatalog", return_value=disk), \
             patch("discover.Network", side_effect=lambda config, state: argparse.Namespace(config=config, state=state)), \
             patch("discover.metadata"), patch("discover.find_video", side_effect=validate), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(run(config, args), 0)

    def test_manual_cli_add_bypasses_candidate_ceiling_and_uses_one_song_goal(self):
        state_dir = self.root / "state"
        config = {"state_dir": str(state_dir), "timezone": "America/Chicago", "songs_per_run": 20,
                  "max_candidate_checks": 0, "media_root": str(self.root), "jellyfin_database": "unused"}
        args = argparse.Namespace(dry_run=False, artist="Artist", title="Song", category=None, url=None,
                                  retry=False, candidate_limit=None, song_limit=None, telegram_summary=False)
        catalog = Mock()
        catalog.contains.return_value = False
        catalog.keys = set()
        disk = Mock()
        disk.contains.return_value = False
        network = Mock()
        network.state = None
        with patch("discover.ensure_media"), patch("discover.Catalog", return_value=catalog), \
             patch("discover.DiskCatalog", return_value=disk), patch("discover.Network", return_value=network), \
             patch("discover.metadata"), patch("discover.find_video"), patch("discover.download", return_value=self.root / "Song.mp3"), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(run(config, args), 0)
        self.assertTrue(network.manual_add)
        report = json.loads((state_dir / "last-run.json").read_text())
        self.assertEqual((report["goal"], report["checked_this_run"], report["summary"]["counts"]["added"]), (1, 1, 1))

    def test_explicit_request_without_category_ignores_cached_edm_category(self):
        state_dir = self.root / "state"
        config = {"state_dir": str(state_dir), "timezone": "America/Chicago", "songs_per_run": 1,
                  "max_candidate_checks": 1, "media_root": str(self.root), "jellyfin_database": "unused"}
        state = State(state_dir, config["timezone"])  # an earlier run cached this song under the old "edm" default
        state.remember({"artist": "Jaden", "title": "Again (feat. SYRE)", "category": "edm", "url": "https://example.invalid/v", "video_id": "v"}, "eligible")
        state.close()
        args = argparse.Namespace(dry_run=True, artist="Jaden", title="Again (feat. SYRE)", category=None, url=None, retry=False,
                                  candidate_limit=None, song_limit=None, telegram_summary=False)
        catalog = Mock()
        catalog.contains.return_value = False
        catalog.keys = set()
        disk = Mock()
        disk.contains.return_value = False
        with patch("discover.ensure_media"), patch("discover.Catalog", return_value=catalog), \
             patch("discover.DiskCatalog", return_value=disk), patch("discover.Network", side_effect=lambda c, s: argparse.Namespace(state=s)), \
             patch("discover.metadata") as lookup, patch("discover.find_video") as find, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(run(config, args), 0)
        lookup.assert_not_called()
        find.assert_not_called()  # the verified candidate is still reused
        processed = json.loads((state_dir / "last-run.json").read_text())["processed"][0]
        self.assertIsNone(processed["category"])
        self.assertEqual(processed["url"], "https://example.invalid/v")

    def test_download_tags_genre_only_from_a_real_source(self):
        config = {"state_dir": str(self.root / "state"), "timezone": "America/Chicago", "songs_per_run": 5, "media_root": str(self.root / "music"),
                  "maximum_file_mib": 100, "download_delay_min_sec": 0, "download_delay_max_sec": 0, "minimum_duration_sec": 60, "maximum_duration_sec": 900}
        (self.root / "music").mkdir()
        state = State(config["state_dir"], config["timezone"])
        def fake_yt(arguments, timeout=300):
            Path(arguments[arguments.index("--output") + 1].replace("%(ext)s", "mp3")).write_bytes(b"x")
        saved = {}
        def fake_mp3(path, ID3=None):
            media = Mock()
            media.info.length = 200
            media.tags = {}
            media.save.side_effect = lambda: saved.setdefault(media.tags["title"][0], dict(media.tags))
            return media
        network = argparse.Namespace(config=config, state=state, yt=fake_yt)
        with patch("discover.ensure_media"), patch("discover.MP3", side_effect=fake_mp3), patch("discover.subprocess.run"):
            download(network, {"artist": "Jaden", "title": "Again (feat. SYRE)", "category": None, "url": "u"})
            download(network, {"artist": "Artist", "title": "Chart Song", "category": "edm", "source_tag": "deep house", "url": "u"})
            download(network, {"artist": "Artist", "title": "Decade Song", "category": "90s", "url": "u"})
        state.close()
        self.assertNotIn("genre", saved["Again (feat. SYRE)"])
        self.assertEqual(saved["Chart Song"]["genre"], ["deep house"])
        self.assertEqual(saved["Decade Song"]["genre"], ["90s"])

    def request_config(self):
        state_dir = self.root / "state"
        (state_dir / "requests").mkdir(parents=True)
        return {"state_dir": str(state_dir), "timezone": "America/Chicago"}, state_dir / "requests"

    def test_read_request_accepts_8_kib_and_rejects_larger_files(self):
        request = self.root / "batch.json"
        body = b'{"artist":"Artist","title":"Song"}'
        request.write_bytes(body + b" " * (REQUEST_MAX_BYTES - len(body)))
        self.assertEqual(REQUEST_MAX_BYTES, 8 * 1024)
        self.assertEqual(read_request(request)["title"], "Song")
        request.write_bytes(request.read_bytes() + b" ")
        with self.assertRaisesRegex(ValueError, "request is too large"):
            read_request(request)

    def test_process_requests_runs_each_song_and_answers_every_request(self):
        config, requests_dir = self.request_config()
        (requests_dir / "gridshift-tg-1.json").write_text(json.dumps({"artist": "Jaden", "title": "Again (feat. SYRE)", "requested_at": 1}))
        (requests_dir / "gridshift-tg-2.json").write_text(json.dumps({"artist": "", "title": "No artist"}))
        (requests_dir / "notes.txt").write_text("ignored")
        calls = []
        def fake_run(_config, args):
            calls.append(args)
            args.report.update({"mode": "download", "stop_reason": "goal_reached", "checked_this_run": 1,
                                "processed": [{"url": "https://example.invalid/v"}], "summary": {"counts": {"added": 1}}})
            return 0
        with patch("discover.run", side_effect=fake_run):
            self.assertEqual(process_requests(config), 2)
        self.assertEqual(len(calls), 1)
        args = calls[0]
        self.assertEqual((args.artist, args.title, args.category, args.song_limit, args.wait_for_lock, args.dry_run),
                         ("Jaden", "Again (feat. SYRE)", None, 1, True, False))
        added = json.loads((requests_dir / "results" / "gridshift-tg-1.json").read_text())
        self.assertEqual((added["outcome"], added["artist"], added["url"]), ("added", "Jaden", "https://example.invalid/v"))
        invalid = json.loads((requests_dir / "results" / "gridshift-tg-2.json").read_text())
        self.assertEqual(invalid["outcome"], "invalid")
        self.assertIn("artist", invalid["detail"])
        self.assertEqual(sorted(p.name for p in requests_dir.iterdir()), ["notes.txt", "results"])  # requests removed, junk untouched

    def test_process_requests_returns_selection_and_forwards_explicit_url(self):
        config, requests_dir = self.request_config()
        (requests_dir / "gridshift-tg-choice.json").write_text(json.dumps(
            {"artist": "Artist", "title": "Song", "select_matches": True, "requested_at": 1}))
        calls = []
        def fake_run(_config, args):
            calls.append(args)
            args.report.update({"mode": "download", "stop_reason": "selection_required", "checked_this_run": 1,
                                "processed": [], "selection": {"matches": [{"artist": "Artist", "title": "Song",
                                                                              "url": "https://example.invalid/song", "video_id": "song"}]},
                                "summary": {"counts": {}}})
            return 0
        with patch("discover.run", side_effect=fake_run):
            self.assertEqual(process_requests(config), 1)
        self.assertTrue(calls[0].select_matches)
        result = json.loads((requests_dir / "results" / "gridshift-tg-choice.json").read_text())
        self.assertEqual(result["outcome"], "selection_required")
        self.assertEqual(result["matches"][0]["url"], "https://example.invalid/song")
        (requests_dir / "gridshift-tg-resume.json").write_text(json.dumps(
            {"artist": "Artist", "title": "Song", "url": "https://example.invalid/song",
             "selected_candidate": True, "requested_at": 2}))
        with patch("discover.run", side_effect=fake_run):
            self.assertEqual(process_requests(config), 1)
        self.assertEqual(calls[1].url, "https://example.invalid/song")
        self.assertFalse(calls[1].select_matches)
        self.assertTrue(calls[1].selected_candidate)

    def test_process_requests_supports_multi_song_batch_in_one_drop_file(self):
        config, requests_dir = self.request_config()
        batch = {"id": "gridshift-tg-batch", "artist": "slyvie miles", "title": "alive",
                 "requests": [{"artist": "slyvie miles", "title": t} for t in ("alive", "breathe", "fly", "get naughty")],
                 "requested_at": 1, "dry_run": False}
        (requests_dir / "gridshift-tg-batch.json").write_text(json.dumps(batch))
        calls = []
        def fake_run(_config, args):
            calls.append((args.artist, args.title))
            args.report.update({"mode": "download", "stop_reason": "goal_reached", "checked_this_run": 1,
                                "processed": [{"url": f"https://example.invalid/{args.title}"}], "summary": {"counts": {"added": 1}}})
            return 0
        with patch("discover.run", side_effect=fake_run):
            self.assertEqual(process_requests(config), 1)
        self.assertEqual(calls, [("slyvie miles", "alive"), ("slyvie miles", "breathe"), ("slyvie miles", "fly"), ("slyvie miles", "get naughty")])
        result = json.loads((requests_dir / "results" / "gridshift-tg-batch.json").read_text())
        self.assertEqual(len(result["results"]), 4)
        self.assertEqual([r["title"] for r in result["results"]], ["alive", "breathe", "fly", "get naughty"])
        self.assertTrue(all(r["outcome"] == "added" for r in result["results"]))

    def test_process_requests_reports_failures_and_never_leaves_a_request_behind(self):
        config, requests_dir = self.request_config()
        (requests_dir / "a.json").write_text(json.dumps({"artist": "A", "title": "Song", "dry_run": True}))
        (requests_dir / "b.json").write_text(json.dumps({"artist": "B", "title": "Song"}))
        (requests_dir / "c.json").symlink_to(self.root / "secret.json")
        (self.root / "secret.json").write_text(json.dumps({"artist": "X", "title": "Y"}))
        def fake_run(_config, args):
            if args.artist == "A":
                args.report.update({"mode": "preview", "stop_reason": "goal_reached", "checked_this_run": 1, "processed": [{"url": "u"}], "summary": {"counts": {}}})
                return 0
            raise StopRun("Music drive is not mounted at the configured location")
        with patch("discover.run", side_effect=fake_run):
            self.assertEqual(process_requests(config), 3)
        results = {p.stem: json.loads(p.read_text()) for p in (requests_dir / "results").glob("*.json")}
        self.assertEqual(results["a"]["outcome"], "found")
        self.assertEqual((results["b"]["outcome"], results["b"]["detail"]), ("error", "Music drive is not mounted at the configured location"))
        self.assertEqual(results["c"]["outcome"], "invalid")  # links are not followed out of the shared directory
        self.assertEqual(list(requests_dir.glob("*.json")), [])

    def test_explicit_run_waits_for_an_active_run_when_queued(self):
        state_dir = self.root / "state"
        state_dir.mkdir()
        config = {"state_dir": str(state_dir), "timezone": "America/Chicago", "songs_per_run": 1}
        args = argparse.Namespace(dry_run=True, artist="A", title="B", category=None, url=None, retry=False,
                                  candidate_limit=None, song_limit=None, telegram_summary=False, wait_for_lock=True, report={})
        modes = []
        def flock(_stream, mode):
            modes.append(mode)
            if mode & 4:  # LOCK_NB: another run holds it
                raise BlockingIOError
        with patch("discover.fcntl.flock", side_effect=flock), patch("discover.ensure_media", side_effect=StopRun("stop here")):
            with self.assertRaises(StopRun):
                run(config, args)
        self.assertEqual(len(modes), 2)  # tried non-blocking, then waited

    def test_active_jellyfin_wal_is_visible_and_remains_unmodified(self):
        data_dir = self.root / "jellyfin-data"
        data_dir.mkdir()
        database = data_dir / "jellyfin.db"
        writer = sqlite3.connect(database)
        writer.execute("PRAGMA journal_mode=WAL")
        writer.executescript("""CREATE TABLE BaseItems(Id TEXT,Name TEXT,Artists TEXT,
            AlbumArtists TEXT,Path TEXT,MediaType TEXT);
            CREATE TABLE BaseItemProviders(ItemId TEXT,ProviderId TEXT,ProviderValue TEXT);""")
        writer.execute("INSERT INTO BaseItems VALUES(?,?,?,?,?,?)", ("one", "Take On Me", "a-ha", "a-ha", str(self.root / "a-ha/song.mp3"), "Audio"))
        writer.execute("INSERT INTO BaseItemProviders VALUES(?,?,?)", ("one", "MusicBrainzTrack", "recording-one"))
        writer.commit()
        before = writer.total_changes
        data_dir.chmod(0o550)
        try:
            catalog = Catalog(database, self.root)
            self.assertTrue(catalog.contains({"artist": "A-HA", "title": "Take on me"}))
            self.assertTrue(catalog.contains({"artist": "Alias", "title": "Alternate", "recording": "recording-one"}))
            self.assertFalse(catalog.contains({"artist": "a-ha", "title": "Take On Me (Live)"}))
            self.assertEqual(writer.total_changes, before)
        finally:
            data_dir.chmod(0o750)
            writer.close()

    def test_checkpointed_jellyfin_wal_without_sidecars_opens_in_read_only_directory(self):
        data_dir = self.root / "jellyfin-checkpointed"
        data_dir.mkdir()
        database = data_dir / "jellyfin.db"
        writer = sqlite3.connect(database)
        writer.execute("PRAGMA journal_mode=WAL")
        writer.executescript("""CREATE TABLE BaseItems(Id TEXT,Name TEXT,Artists TEXT,
            AlbumArtists TEXT,Path TEXT,MediaType TEXT);
            CREATE TABLE BaseItemProviders(ItemId TEXT,ProviderId TEXT,ProviderValue TEXT);""")
        writer.execute("INSERT INTO BaseItems VALUES(?,?,?,?,?,?)", ("one", "Take On Me", "a-ha", "a-ha", str(self.root / "a-ha/song.mp3"), "Audio"))
        writer.commit()
        writer.close()  # closes cleanly and removes -wal/-shm sidecars while header stays in WAL mode
        self.assertFalse(Path(str(database) + "-wal").exists())
        data_dir.chmod(0o550)  # simulates ProtectSystem=strict on /var/lib/jellyfin/data
        try:
            catalog = Catalog(database, self.root)
            self.assertTrue(catalog.contains({"artist": "a-ha", "title": "Take On Me"}))
            self.assertFalse(Path(str(database) + "-wal").exists())
            self.assertFalse(Path(str(database) + "-shm").exists())
        finally:
            data_dir.chmod(0o750)

    def test_unindexed_filename_duplicate_is_found(self):
        album = self.root / "A-ha" / "Hunting High and Low"
        album.mkdir(parents=True)
        (album / "01 Take On Me.mp3").write_bytes(b"")
        disk = DiskCatalog(self.root)
        self.assertTrue(disk.contains({"artist": "a-ha", "title": "Take On Me"}))
        self.assertFalse(disk.contains({"artist": "a-ha", "title": "Take On Me (Live)"}))

    def test_song_identity_preserves_versions(self):
        self.assertEqual(identity("Björk", "It's Oh So Quiet"), identity("bjork", "IT’S OH SO QUIET"))
        self.assertNotEqual(identity("Artist", "Song"), identity("Artist", "Song (Remix)"))

    def test_only_matching_official_recordings_are_accepted(self):
        track = {"artist": "MIMIFY", "title": "I Waited too Long (Original Mix)"}
        info = {"title": "MIMIFY - I Waited too Long (Original Mix)", "channel": "MIMIFY", "duration": 470}
        self.assertTrue(recording_matches(info, track))
        self.assertFalse(recording_matches({**info, "channel": "Random uploads"}, track))
        self.assertFalse(recording_matches({**info, "is_live": True}, track))
        self.assertTrue(recording_matches({**info, "title": info["title"] + " (Slowed)"}, track))
        self.assertTrue(recording_matches(info, {**track, "title": "I Waited too Long"}))
        self.assertFalse(recording_matches({**info, "title": "MIMIFY - I Waited too Long Slowed"}, track))
        self.assertTrue(recording_matches({"title": "a-ha - Take On Me (Official Video)", "channel": "a-ha", "duration": 240},
                                          {"artist": "a-ha", "title": "Take On Me"}))
        self.assertTrue(recording_matches({"title": "MIMIFY - Still in Pain (Original Mix)", "channel": "MIMIFY",
                                           "duration": 501}, {"artist": "MIMIFY", "title": "Still in Pain (Original Mix)"}))

    def test_artist_owned_channel_variants_are_accepted(self):
        cases = (
            ({"artist": "D-Block & S-te-Fan", "title": "Kingdom"},
             {"title": "D-Block & S-te-Fan - Kingdom (Official Video)", "channel": "D-Block & S-te-Fan (DBSTF)", "duration": 240}),
            ({"artist": "The Prophet", "title": "Recession"},
             {"title": "The Prophet - Recession (Official Video)", "channel": "DJ The Prophet", "duration": 240}),
            ({"artist": "The Cranberries", "title": "When You're Gone"},
             {"title": "The Cranberries - When You're Gone (Official Video)", "channel": "TheCranberriesTV", "duration": 240}),
        )
        for track, info in cases:
            with self.subTest(channel=info["channel"]):
                self.assertTrue(recording_matches(info, track))

    def test_video_search_accepts_featured_artists_and_uses_configured_depth(self):
        track = {"artist": "Modestep", "title": "Another Day", "category": "edm"}
        entry = {"id": "s53hi2NrOik", "title": "Modestep - Another Day ft. Popeska", "channel": "ModestepVEVO", "duration": 264}
        network = Mock()
        network.config = {"minimum_duration_sec": 60, "maximum_duration_sec": 900, "youtube_search_results": 10}
        network.yt.side_effect = [
            json.dumps({"entries": [entry]}),
            json.dumps({**entry, "webpage_url": "https://www.youtube.com/watch?v=s53hi2NrOik"}),
        ]
        info = find_video(network, track)
        self.assertEqual(info["id"], "s53hi2NrOik")
        self.assertEqual(track["url"], "https://www.youtube.com/watch?v=s53hi2NrOik")
        self.assertIn("ytsearch10:Modestep Another Day official audio", network.yt.call_args_list[0].args[0])

    def test_video_search_fetches_exact_title_when_flat_metadata_omits_a_collaborator_credit(self):
        track = {"artist": "Ashtin Larold", "title": "UGLY"}
        entry = {"id": "ugly", "title": "UGLY", "channel": "86LOVE - Topic", "duration": 155}
        full = {**entry, "artist": "86LOVE, Ashtin Larold", "track": "UGLY",
                "webpage_url": "https://www.youtube.com/watch?v=ugly"}
        network = Mock()
        network.config = {"minimum_duration_sec": 60, "maximum_duration_sec": 900, "youtube_search_results": 100}
        network.yt.side_effect = [json.dumps({"entries": [entry]}), json.dumps(full)]
        info = find_video(network, track)
        self.assertEqual(info["id"], "ugly")
        self.assertEqual(track["url"], "https://www.youtube.com/watch?v=ugly")
        self.assertIn("ytsearch100:Ashtin Larold UGLY official audio", network.yt.call_args_list[0].args[0])

    def test_unspecified_mix_prefers_original_over_remix_and_accepts_remix_fallback(self):
        track = {"artist": "slyvie miles", "title": "the script"}
        remix = {"id": "remix1", "title": "Sylvie Miles - The Script (Remix)", "channel": "Sylvie Miles", "duration": 300}
        original = {"id": "loR63QZpX1w", "title": "Sylvie Miles - The Script (Original Mix)", "channel": "Sylvie Miles", "duration": 377}
        self.assertTrue(recording_matches(original, track))
        self.assertTrue(recording_matches(remix, track))
        network = Mock()
        network.config = {"minimum_duration_sec": 60, "maximum_duration_sec": 900, "youtube_search_results": 10}
        network.yt.side_effect = [
            json.dumps({"entries": [remix, original]}),
            json.dumps({**original, "webpage_url": "https://www.youtube.com/watch?v=loR63QZpX1w"}),
        ]
        info = find_video(network, track)
        self.assertEqual(info["id"], "loR63QZpX1w")
        # When only a remix is available and no mix was specified, accept the remix.
        network.yt.side_effect = [
            json.dumps({"entries": [remix]}),
            json.dumps({**remix, "webpage_url": "https://www.youtube.com/watch?v=remix1"}),
            json.dumps({"entries": []}),
        ]
        track_remix_fallback = {"artist": "slyvie miles", "title": "the script"}
        info_fallback = find_video(network, track_remix_fallback)
        self.assertEqual(info_fallback["id"], "remix1")

    def test_prefix_title_match_accepts_hurt_me_again_and_prefers_exact_title(self):
        track = {"artist": "mimify", "title": "hurt me"}
        prefix_entry = {"id": "4k0ykdOUTw8", "title": "MIMIFY - Hurt Me Again (Original Mix)", "channel": "MIMIFY", "duration": 496}
        collab_channel_entry = {"id": "unbL822LGIs", "title": "MIMIFY - Lost Without You (Original Mix)", "channel": "MIMIFY and 3 more", "duration": 548}
        exact_entry = {"id": "wAKOuDeD2DM", "title": "MIMIFY - Heartless Me (Original Mix)", "channel": "MIMIFY", "duration": 494}
        self.assertTrue(recording_matches(prefix_entry, track))
        self.assertTrue(recording_matches(collab_channel_entry, {"artist": "mimify", "title": "Lost Without You (Original Mix)"}))
        self.assertTrue(recording_matches(exact_entry, {"artist": "mimify", "title": "heartless me"}))
        # Exact match beats prefix match when both exist (e.g. 'heartless' vs 'Heartless Me' and 'Heartless')
        exact_heartless = {"id": "uQvaVcLWB48", "title": "MIMIFY - Heartless (Original Mix)", "channel": "MIMIFY", "duration": 532}
        network = Mock()
        network.config = {"minimum_duration_sec": 60, "maximum_duration_sec": 900, "youtube_search_results": 10}
        network.yt.side_effect = [
            json.dumps({"entries": [exact_entry, exact_heartless]}),
            json.dumps({**exact_heartless, "webpage_url": "https://www.youtube.com/watch?v=uQvaVcLWB48"}),
        ]
        info = find_video(network, {"artist": "mimify", "title": "heartless"})
        self.assertEqual(info["id"], "uQvaVcLWB48")

    def test_wildcard_artist_accepts_first_match_and_extracts_artist(self):
        track = {"artist": "auto", "title": "Herringbone"}
        entry = {"id": "-qEpcBDv1lE", "title": "BiG AL & Phasen - Herringbone (Original Mix)", "channel": "GNTLMN", "duration": 383}
        network = Mock()
        network.config = {"minimum_duration_sec": 60, "maximum_duration_sec": 900, "youtube_search_results": 10}
        network.yt.side_effect = [
            json.dumps({"entries": [entry]}),
            json.dumps({**entry, "webpage_url": "https://www.youtube.com/watch?v=-qEpcBDv1lE"}),
        ]
        info = find_video(network, track)
        self.assertEqual(info["id"], "-qEpcBDv1lE")
        self.assertEqual(track["artist"], "BiG AL & Phasen")

    def test_trusted_official_channel_accepts_requested_remix(self):
        info = {"title": "Modestep - Another Day (Ft. Popeska) (xKore Remix) (Official Video)",
                "channel": "UKF Dubstep", "duration": 259}
        track = {"artist": "Modestep", "title": "Another Day (xKore Remix)"}
        self.assertFalse(recording_matches(info, track, ()))
        self.assertTrue(recording_matches(info, track, ("UKF Dubstep",)))

    def test_decade_uses_first_release_not_video_upload(self):
        state = State(self.root, "America/Chicago")
        network = Mock()
        network.state = state
        network.get.return_value.json.return_value = {"recordings": [{"id": "one", "title": "Song",
            "artist-credit": [{"artist": {"name": "Artist"}}], "first-release-date": "1985-01-01"}]}
        track = {"artist": "Artist", "title": "Song", "category": "80s"}
        metadata(network, track)
        self.assertEqual(track["year"], 1985)
        with self.assertRaises(ValueError):
            metadata(network, {"artist": "Artist", "title": "Song", "category": "90s"})
        state.db.close()

    def test_unknown_dates_fail_closed_for_decades(self):
        state = State(self.root, "America/Chicago")
        network = Mock()
        network.state = state
        network.get.return_value.json.return_value = {"recordings": []}
        with self.assertRaises(ValueError):
            metadata(network, {"artist": "Artist", "title": "Unknown", "category": "80s"})
        state.db.close()

    def test_musicbrainz_retries_http_503_with_exponential_backoff(self):
        state = State(self.root, "America/Chicago")
        retry_response = Mock(status_code=503)
        retry_error = requests.HTTPError("MusicBrainz unavailable", response=retry_response)
        network = Mock()
        network.state = state
        network.get.side_effect = [
            retry_error,
            retry_error,
            retry_error,
            retry_error,
            Mock(json=Mock(return_value={"recordings": [{"id": "recording-id", "title": "Song",
                "artist-credit": [{"artist": {"name": "Artist"}}], "first-release-date": "2025-01-01"}]})),
        ]
        track = {"artist": "Artist", "title": "Song", "category": None}
        with patch("discover.time.sleep") as sleep:
            metadata(network, track)
        self.assertEqual(track["recording"], "recording-id")
        self.assertEqual(network.get.call_count, 5)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [1.1 * 3 ** retry for retry in range(4)])
        state.close()

    def test_lyrics_bridge_preserves_timed_sidecars(self):
        track = self.root / "Song.mp3"
        track.touch()
        self.assertFalse(has_sidecar(track))
        track.with_suffix(".lrc").write_text("[00:01.00]Existing timed lyric")
        self.assertTrue(has_sidecar(track))

    def test_filename_cannot_escape_artist_directory(self):
        self.assertNotIn("/", safe_name("../../Artist/Song"))
        self.assertNotIn("\\", safe_name("..\\Song"))
        self.assertEqual(safe_name("..."), "Unknown")

    def test_telegram_summary_escapes_track_metadata_and_keeps_added_list(self):
        summary = new_summary()
        summary["searched"].append({"artist": "Artist", "title": "Song", "category": "edm"})
        summary["already_present"].append({"artist": "Owned", "title": "Track", "category": "90s"})
        summary["failures"].append({"artist": "Failed", "title": "Track", "category": "80s"})
        summary["added"].append({"artist": "A < B", "title": "Song & Title", "category": "edm"})
        message = telegram_message(summary)
        self.assertIn("Searched: 1", message)
        self.assertIn("Already present: 1", message)
        self.assertIn("Failures: 1", message)
        self.assertIn("Added: 1", message)
        self.assertIn("A &lt; B — Song &amp; Title", message)

    def test_telegram_summary_sends_without_exposing_credentials(self):
        config = {"telegram_summary": {"bot_token_env": "TEST_TELEGRAM_TOKEN", "chat_id_env": "TEST_TELEGRAM_CHAT"}}
        response = Mock()
        response.json.return_value = {"ok": True}
        with patch.dict("os.environ", {"TEST_TELEGRAM_TOKEN": "test-token", "TEST_TELEGRAM_CHAT": "12345"}), \
             patch("discover.requests.post", return_value=response) as post:
            self.assertTrue(send_telegram_summary(config, new_summary()))
        self.assertIn("/bottest-token/sendMessage", post.call_args.args[0])
        self.assertEqual(post.call_args.kwargs["data"]["chat_id"], "12345")

    def test_telegram_summary_does_not_send_when_credentials_are_unavailable(self):
        config = {"telegram_summary": {"bot_token_env": "MISSING_TOKEN", "chat_id_env": "MISSING_CHAT"}}
        with patch.dict("os.environ", {}, clear=True), patch("discover.requests.post") as post:
            self.assertFalse(send_telegram_summary(config, new_summary()))
        post.assert_not_called()
    def test_telegram_summary_tolerates_delivery_failure(self):
        config = {"telegram_summary": {"bot_token_env": "TEST_TELEGRAM_TOKEN", "chat_id_env": "TEST_TELEGRAM_CHAT"}}
        with patch.dict("os.environ", {"TEST_TELEGRAM_TOKEN": "test-token", "TEST_TELEGRAM_CHAT": "12345"}), \
             patch("discover.requests.post", side_effect=requests.ConnectionError):
            self.assertFalse(send_telegram_summary(config, new_summary()))


if __name__ == "__main__":
    unittest.main()
