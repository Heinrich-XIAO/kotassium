"""The background cache downloads every playlist song ahead of play, one at a
time, and backs off when YouTube refuses. No network: searches and downloads
are stubbed, and every path the cache writes lives in a temp folder."""
import json
import os
import shutil
import sys
import tempfile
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
                       "ng_search", "sc_search", "_bg_fetch", "jobs_active")}
        serve_web.LIB = self.tmp
        serve_web.TRACKIDS = os.path.join(self.tmp, "webstate", "trackids.json")
        serve_web.BG_FAILED = os.path.join(self.tmp, "webstate", "cache_failed.json")
        serve_web.ng_search = lambda q, t="", a="": {"results": []}
        serve_web.sc_search = lambda q: {"results": []}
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
