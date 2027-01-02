"""The background cache downloads every playlist song ahead of play, one at a
time, and backs off when YouTube refuses. No network: searches and downloads
are stubbed, and every path the cache writes lives in a temp folder."""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import playlist_sync
import serve_web


def video(vid, title, artist, dur):
    return {"source": "youtube", "id": vid, "title": title, "artist": artist, "dur": dur, "full": True}


class BgCacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="kot-bg-")
        os.makedirs(os.path.join(self.tmp, "webstate"))
        self.saved = {k: getattr(serve_web, k) for k in
                      ("LIB", "TRACKIDS", "BG_FAILED", "load_state", "yt_search",
                       "ng_search", "sc_search", "_bg_fetch", "jobs_active",
                       "MATCHED", "TRACKMETA", "ytm_search", "song_info", "verify_upload",
                       "elsewhere_candidates", "FFMPEG")}
        serve_web.LIB = self.tmp
        serve_web.TRACKIDS = os.path.join(self.tmp, "webstate", "trackids.json")
        serve_web.BG_FAILED = os.path.join(self.tmp, "webstate", "cache_failed.json")
        serve_web.MATCHED = os.path.join(self.tmp, "webstate", "matched.json")
        serve_web.TRACKMETA = os.path.join(self.tmp, "webstate", "trackmeta.json")
        serve_web._searches.clear()
        serve_web.ytm_search = lambda q: {"results": []}
        serve_web.song_info = lambda track: dict(track)
        serve_web.verify_upload = lambda vid, info: {"match": None}
        serve_web.ng_search = lambda q, t="", a="": {"results": []}
        serve_web.sc_search = lambda q: {"results": []}
        serve_web.elsewhere_candidates = lambda info: []
        serve_web.FFMPEG = "ffmpeg"     # never run here, but without one nothing is rechecked
        serve_web.jobs_active = lambda: False
        serve_web._interactive_at[0] = 0
        serve_web._bg.update(paused_until=0, backoff=0, saved=0, reason="")
        self.tracks = []
        serve_web.load_state = lambda: playlist_sync.from_links(
            [{"url": "https://open.spotify.com/playlist/x", "name": "Mix", "tracks": self.tracks}], {})
        self.fetched = []

        def fetch(track, vid):
            self.fetched.append(vid)
            if vid in self.dead:
                raise RuntimeError(self.dead[vid])
            open(os.path.join(self.tmp, vid + ".mp3"), "wb").close()
            return vid + ".mp3"
        self.dead = {}
        serve_web._bg_fetch = fetch

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(serve_web, k, v)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def ids(self):
        with open(serve_web.TRACKIDS) as f:
            return json.load(f)

    def test_missing_skips_songs_on_disk_and_duplicates(self):
        open(os.path.join(self.tmp, "have1.mp3"), "wb").close()
        open(os.path.join(self.tmp, "yt2.mp3"), "wb").close()
        serve_web.write_trackids({"Known|A": "have1"})
        self.tracks += [{"t": "Known", "a": "A"}, {"t": "New", "a": "B"},
                        {"t": "Direct", "a": "C", "source": "youtube", "id": "yt2"},
                        {"t": "New", "a": "B"}, {"t": "Other", "a": "D"}]
        self.assertEqual([t["t"] for t in serve_web.bg_missing()], ["New", "Other"])

    def test_caches_the_ranked_pick_and_remembers_it(self):
        self.tracks.append({"t": "ASGORE", "a": "Toby Fox", "ms": 155000})
        serve_web.yt_search = lambda q: {"results": [
            video("parody", "ASGORE but it's a parody", "Fan", 155),
            video("orig", "ASGORE", "Toby Fox - Topic", 155)]}
        serve_web.bg_step(now=1000)
        self.assertEqual(self.fetched, ["orig"])
        self.assertEqual(self.ids(), {"ASGORE|Toby Fox": "orig"})
        self.assertEqual(serve_web.bg_missing(), [])

    HOME = [("box", "013. Home (Music Box) (UNDERTALE Soundtrack) - Toby Fox"),
            ("home", "012. Home (UNDERTALE Soundtrack) - Toby Fox")]

    def home(self):
        """Two official uploads, both 128s; only the audio tells them apart."""
        self.tracks.append({"t": "Home", "a": "Toby Fox", "album": "UNDERTALE Soundtrack", "ms": 123000})
        serve_web.yt_search = lambda q: {"results": [video(i, t, "Toby Fox", 128) for i, t in self.HOME]}
        serve_web.verify_upload = lambda vid, info: {
            "match": vid == "home", "distance": 0.22 if vid == "home" else 0.45, "secs": 127.6,
            "mix": 0.97 if vid == "home" else None}

    def test_the_preview_decides_between_lookalikes(self):
        self.home()
        serve_web.bg_step(now=1000)
        self.assertEqual(self.ids(), {"Home|Toby Fox": "home"})

    def test_nothing_plays_when_no_upload_is_the_recording(self):
        self.home()
        serve_web.verify_upload = lambda vid, info: {"match": False, "distance": 0.48, "secs": 123}
        serve_web.bg_step(now=1000)
        self.assertEqual(serve_web.read_trackids(), {})
        self.assertEqual(serve_web.bg_status()["failed"][0]["error"], serve_web.NO_MATCH)

    def test_a_weak_mix_or_a_long_gap_is_not_sure(self):
        self.home()
        for check in ({"mix": 0.37, "secs": 123}, {"mix": 0.76, "secs": 104}):
            serve_web.verify_upload = lambda vid, info: dict(check, match=True, distance=0.2)
            pick = serve_web.pick_song(self.tracks[0], lambda vid: vid + ".mp3")
            self.assertFalse(pick["sure"], check)

    def test_rejected_uploads_are_deleted_but_only_our_own(self):
        self.home()
        serve_web.verify_upload = lambda vid, info: (
            {"match": True, "distance": 0.2, "mix": 0.95, "secs": 123} if vid == "home"
            else {"match": False, "distance": 0.48, "secs": 123})
        rows = [{"source": "youtube", "id": i, "title": "Home", "artist": "Toby Fox", "dur": 123,
                 "score": 9.0} for i in ("mine", "new", "home")]
        saved, serve_web.song_candidates = serve_web.song_candidates, lambda info: (rows, False, False)
        self.addCleanup(setattr, serve_web, "song_candidates", saved)
        open(os.path.join(self.tmp, "mine.mp3"), "wb").close()     # there before
        pick = serve_web.pick_song(self.tracks[0], lambda vid: serve_web._bg_fetch(None, vid))
        self.assertEqual(pick["id"], "home")
        songs = lambda: sorted(f for f in os.listdir(self.tmp) if f.endswith(".mp3"))
        for _ in range(100):        # tidied in the background
            if songs() == ["home.mp3", "mine.mp3"]:
                break
            time.sleep(0.02)
        self.assertEqual(songs(), ["home.mp3", "mine.mp3"])

    def test_a_waiting_listener_gets_the_best_so_far_and_it_is_checked_again(self):
        self.home()
        serve_web.verify_upload = lambda vid, info: {"match": True, "distance": 0.2, "mix": 0.7, "secs": 123}
        pick = serve_web.pick_song(self.tracks[0], lambda vid: vid + ".mp3", patience=1e-9)
        self.assertEqual((pick["sure"], pick["hurried"]), (False, True))
        serve_web.remember_pick("k", pick)
        self.assertEqual(serve_web._json_map(serve_web.MATCHED)["k"]["at"], 0)

    def test_a_match_at_another_speed_plays_at_once_for_a_listener(self):
        self.home()
        serve_web.verify_upload = lambda vid, info: {"match": True, "distance": 0.38, "speed": 1.012, "secs": 123}
        asked = []
        fetch = lambda vid: asked.append(vid) or vid + ".mp3"
        pick = serve_web.pick_song(self.tracks[0], fetch, patience=90)
        self.assertEqual((len(asked), pick["sure"], pick["hurried"]), (1, False, True))
        # Nobody waiting: every upload is heard, and then the answer stands.
        asked.clear()
        pick = serve_web.pick_song(self.tracks[0], fetch)
        self.assertEqual((len(asked), pick["sure"]), (2, True))

    def test_ids_from_other_sites_lead_back_to_their_page(self):
        url = serve_web._elsewhere_url
        self.assertEqual(url("dailymotion-xlkx2"), "https://www.dailymotion.com/video/xlkx2")
        self.assertEqual(url("bandcamp-some-band_a-song"), "https://some-band.bandcamp.com/track/a-song")
        self.assertEqual(url("archiveorg-an_item-1"), "https://archive.org/details/an_item-1")
        for other in ("dQw4w9WgXcQ", "sc-12", "ng-3", "bandcamp-x", "dailymotion-"):
            self.assertIsNone(url(other), other)
        self.assertTrue(all(len(p) + 1 > 9 for p in serve_web.ELSEWHERE))
        self.assertEqual(serve_web._elsewhere_row("archiveorg-", "../x", "t", "a"), [])

    def test_another_site_is_used_only_when_its_audio_matches(self):
        self.home()
        other = {"source": "elsewhere", "id": "dailymotion-x1", "title": "Home", "artist": "Fan",
                 "dur": 123, "score": 4.0}
        serve_web.elsewhere_candidates = lambda info: [other]
        miss = {"match": False, "distance": 0.48, "secs": 123}
        for check in ({"match": None}, miss):
            serve_web.verify_upload = lambda vid, info: check if vid == other["id"] else miss
            with self.assertRaisesRegex(RuntimeError, serve_web.NO_MATCH):
                serve_web.pick_song(self.tracks[0], lambda vid: vid + ".mp3")
        good = {"match": True, "distance": 0.2, "mix": 0.95, "secs": 123}
        serve_web.verify_upload = lambda vid, info: good if vid == other["id"] else miss
        pick = serve_web.pick_song(self.tracks[0], lambda vid: vid + ".mp3")
        self.assertEqual((pick["id"], pick["sure"]), (other["id"], True))

    def test_another_site_does_not_replace_a_better_match(self):
        self.home()
        checks = {"dailymotion-x1": {"match": True, "distance": 0.3, "mix": 0.86, "secs": 123}}
        serve_web.verify_upload = lambda vid, info: checks.get(
            vid, {"match": True, "distance": 0.1, "mix": 0.78, "secs": 123})
        asked = []
        serve_web.elsewhere_candidates = lambda info: asked.append(1) or [
            {"source": "elsewhere", "id": "dailymotion-x1", "title": "Home", "artist": "", "score": 4.0}]
        pick = serve_web.pick_song(self.tracks[0], lambda vid: vid + ".mp3")
        self.assertNotEqual(pick["id"], "dailymotion-x1")
        self.assertTrue(asked)

    def test_another_sites_403_does_not_pause_youtube(self):
        self.home()
        serve_web.verify_upload = lambda vid, info: {"match": False, "distance": 0.48, "secs": 123}
        serve_web.elsewhere_candidates = lambda info: [
            {"source": "elsewhere", "id": "dailymotion-x1", "title": "Home", "artist": "", "score": 4.0}]
        self.dead["dailymotion-x1"] = "HTTP Error 403: Forbidden"
        serve_web.bg_step(now=1000)
        self.assertIn("dailymotion-x1", self.fetched)
        self.assertEqual(serve_web._bg["paused_until"], 0)

    def refusing(self, other):
        """YouTube refuses every download; `other` is what another site has."""
        self.home()
        asked = []

        def fetch(vid):
            asked.append(vid)
            if vid.startswith("dailymotion-"):
                return vid + ".mp3"
            raise RuntimeError("Sign in to confirm you're not a bot")
        serve_web.verify_upload = lambda vid, info: other
        serve_web.elsewhere_candidates = lambda info: [
            {"source": "elsewhere", "id": "dailymotion-x1", "title": "Home", "artist": "", "score": 4.0}]
        return asked, lambda: serve_web.pick_song(self.tracks[0], fetch)

    def test_a_refusal_is_not_an_excuse_for_a_lookalike(self):
        for mix in (0.16, 0.76):
            asked, pick = self.refusing({"match": True, "distance": 0.3, "mix": mix, "secs": 123})
            with self.assertRaisesRegex(serve_web.RateLimited, "refusing"):
                pick()
            self.assertEqual(len([v for v in asked if not v.startswith("dailymotion-")]), 1)

    def test_a_refusal_still_allows_the_same_recording_elsewhere(self):
        _, pick = self.refusing({"match": True, "distance": 0.2, "mix": 0.95, "secs": 123})
        self.assertEqual(pick()["id"], "dailymotion-x1")

    def test_an_old_wrong_match_is_replaced(self):
        self.home()
        open(os.path.join(self.tmp, "box.mp3"), "wb").close()
        serve_web.write_trackids({"Home|Toby Fox": "box"})
        serve_web.bg_step(now=1000)
        self.assertEqual(self.ids(), {"Home|Toby Fox": "home"})
        self.assertEqual(serve_web.bg_step(now=1100), serve_web.BG_IDLE, "checked once, not forever")

    def test_a_right_old_match_is_kept_without_asking_youtube(self):
        self.home()
        open(os.path.join(self.tmp, "home.mp3"), "wb").close()
        serve_web.write_trackids({"Home|Toby Fox": "home"})
        serve_web.yt_search = lambda q: self.fail("no search needed")
        serve_web.bg_step(now=1000)
        self.assertEqual((self.fetched, self.ids()), ([], {"Home|Toby Fox": "home"}))

    def test_a_dead_candidate_falls_through_to_the_next(self):
        self.tracks.append({"t": "Song", "a": "Band"})
        serve_web.yt_search = lambda q: {"results": [
            video("gone", "Song", "Band", 0), video("alt", "Song", "Band", 0)]}
        self.dead["gone"] = "ERROR: Video unavailable"
        serve_web.bg_step(now=1000)
        self.assertEqual(self.fetched, ["gone", "alt"])
        self.assertEqual(self.ids(), {"Song|Band": "alt"})

    def test_a_refusal_pauses_and_doubles_without_marking_failure(self):
        self.tracks.append({"t": "Song", "a": "Band"})
        serve_web.yt_search = lambda q: {"results": [video("v1", "Song", "Band", 0)]}
        self.dead["v1"] = "ERROR: [youtube] v1: Sign in to confirm you're not a bot"
        serve_web.bg_step(now=1000)
        self.assertEqual(serve_web._bg["state"], "paused")
        self.assertEqual(serve_web._bg["paused_until"], 1000 + serve_web.BG_BACKOFF[0])
        self.assertEqual(serve_web.bg_status()["failed"], [])
        self.fetched.clear()
        serve_web.bg_step(now=1001)
        self.assertEqual(self.fetched, [], "nothing is tried while paused")
        later = 1000 + serve_web.BG_BACKOFF[0] + 1
        serve_web.bg_step(now=later)
        self.assertEqual(serve_web._bg["paused_until"], later + 2 * serve_web.BG_BACKOFF[0])

    def test_search_refusal_is_a_pause_too(self):
        self.tracks.append({"t": "Song", "a": "Band"})
        def refuse(q):
            raise serve_web.RateLimited("youtube search: HTTP 429")
        serve_web.yt_search = refuse
        serve_web.bg_step(now=1000)
        self.assertEqual(serve_web._bg["state"], "paused")
        self.assertEqual(serve_web.bg_status()["failed"], [])

    def test_an_unfindable_song_is_reported_and_retried_a_day_later(self):
        self.tracks += [{"t": "Nowhere", "a": "Nobody"}, {"t": "Song", "a": "Band"}]
        serve_web.yt_search = lambda q: {"results": [video("v", "Song", "Band", 0)]} if "Song" in q else {"results": []}
        serve_web.bg_step(now=1000)
        failed = serve_web.bg_status()["failed"]
        self.assertEqual([(f["key"], f["error"]) for f in failed], [("Nowhere|Nobody", "no source found")])
        serve_web.bg_step(now=1100)
        self.assertEqual(self.fetched, ["v"], "the failed song is skipped, the next one cached")
        self.assertEqual(serve_web.bg_step(now=1200), serve_web.BG_IDLE)
        serve_web.bg_step(now=1000 + serve_web.BG_RETRY + 1)
        self.assertEqual(serve_web.bg_status()["failed"][0]["at"], 1000 + serve_web.BG_RETRY + 1)

    def test_a_passing_download_error_is_retried_within_the_hour(self):
        self.tracks.append({"t": "Song", "a": "Band"})
        serve_web.yt_search = lambda q: {"results": [video("v", "Song", "Band", 0), video("essay", "Song reaction", "Band", 0)]}
        self.dead["v"] = "ERROR: unable to download video data: HTTP Error 503: Service Unavailable"
        serve_web.bg_step(now=1000)
        self.assertEqual(self.fetched, ["v"], "a passing error does not fall through to a worse match")
        self.assertEqual(len(serve_web.bg_status()["failed"]), 1)
        self.fetched.clear()
        serve_web.bg_step(now=1000 + 600)
        self.assertEqual(self.fetched, [], "not retried right away")
        del self.dead["v"]
        serve_web.bg_step(now=1000 + serve_web.BG_RETRY_SOON + 1)
        self.assertEqual(self.fetched, ["v"])
        self.assertEqual(serve_web.bg_status()["failed"], [])

    def test_a_youtube_403_is_a_refusal_not_a_broken_song(self):
        self.tracks += [{"t": "Song", "a": "Band"}, {"t": "Other", "a": "Band"}]
        serve_web.yt_search = lambda q: {"results": [video("v", "Song", "Band", 0), video("w", "Other", "Band", 0)]}
        self.dead["v"] = "ERROR: unable to download video data: HTTP Error 403: Forbidden"
        serve_web.bg_step(now=1000)
        self.assertEqual(serve_web._bg["state"], "paused")
        self.assertEqual(serve_web.bg_status()["failed"], [], "the song is not blamed")
        serve_web.bg_step(now=1100)
        self.assertEqual(self.fetched, ["v"], "nothing else is tried while paused")

    def test_a_failed_song_cached_some_other_way_is_not_reported(self):
        self.tracks.append({"t": "Nowhere", "a": "Nobody"})
        serve_web.yt_search = lambda q: {"results": []}
        serve_web.bg_step(now=1000)
        self.assertEqual(len(serve_web.bg_status()["failed"]), 1)
        open(os.path.join(self.tmp, "played.mp3"), "wb").close()
        serve_web.write_trackids({"Nowhere|Nobody": "played"})
        self.assertEqual(serve_web.bg_status()["failed"], [])

    def test_a_pause_says_why(self):
        self.tracks.append({"t": "Song", "a": "Band"})
        def refuse(q):
            raise serve_web.RateLimited("youtube search: HTTP 429")
        serve_web.yt_search = refuse
        serve_web.bg_step(now=1000)
        self.assertEqual(serve_web.bg_status()["reason"], "youtube search: HTTP 429")

    def test_waits_while_the_page_is_busy(self):
        self.tracks.append({"t": "Song", "a": "Band"})
        serve_web.yt_search = lambda q: self.fail("must not search while the page is busy")
        serve_web._interactive_at[0] = 995
        self.assertEqual(serve_web.bg_step(now=1000), 2)
        serve_web._interactive_at[0] = 0
        serve_web.jobs_active = lambda: True
        self.assertEqual(serve_web.bg_step(now=1000), 2)


class YtSearchRefusalTests(unittest.TestCase):
    def test_429_raises_rate_limited(self):
        err = urllib.error.HTTPError("u", 429, "Too Many Requests", {}, None)
        with mock.patch("urllib.request.urlopen", side_effect=err):
            with self.assertRaises(serve_web.RateLimited):
                serve_web.yt_search("x")

    def test_bot_check_page_raises_rate_limited(self):
        page = mock.MagicMock()
        page.__enter__.return_value.read.return_value = b"<html>consent</html>"
        with mock.patch("urllib.request.urlopen", return_value=page):
            with self.assertRaises(serve_web.RateLimited):
                serve_web.yt_search("x")


if __name__ == "__main__":
    unittest.main()
