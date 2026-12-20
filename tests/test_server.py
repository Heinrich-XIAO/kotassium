import base64
import http.client
import shutil
import tempfile
import json
import os
import sys
import threading
import time
import unittest
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import serve_web


class ServerSecurityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = serve_web.make_server("127.0.0.1", 0)
        cls.port = cls.srv.server_address[1]
        cls.thread = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def req(self, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        c.request(method, path, body=body, headers=headers or {})
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, data

    def test_health(self):
        code, body = self.req("GET", "/api/health")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["app"], "kotassium")

    def test_update_status(self):
        code, body = self.req("GET", "/api/update")
        self.assertEqual(code, 200)
        st = json.loads(body)
        self.assertIn("state", st)
        self.assertIn("version", st)
        self.assertFalse(st["supported"])  # only the frozen macOS app updates

    def test_update_post_is_origin_guarded(self):
        code, _ = self.req("POST", "/api/update",
                           headers={"Origin": "https://evil.example"})
        self.assertEqual(code, 403)

    def test_rollback_post_is_origin_guarded(self):
        code, _ = self.req("POST", "/api/update/rollback",
                           headers={"Origin": "https://evil.example"})
        self.assertEqual(code, 403)

    def test_rollback_post_reports_unsupported_platform(self):
        code, body = self.req("POST", "/api/update/rollback", body=b"{}",
                              headers={"Origin": "http://127.0.0.1:%d" % self.port,
                                       "Content-Type": "application/json"})
        self.assertEqual(code, 200)
        self.assertIn("rollback is only available", json.loads(body)["error"])

    def test_rollback_is_post_only(self):
        code, _ = self.req("GET", "/api/update/rollback")
        self.assertEqual(code, 404)

    def test_update_check_is_origin_guarded(self):
        code, _ = self.req("POST", "/api/update/check",
                           headers={"Origin": "https://evil.example"})
        self.assertEqual(code, 403)

    def test_update_check_is_post_only(self):
        code, _ = self.req("GET", "/api/update/check")
        self.assertEqual(code, 404)

    def test_update_check_answers_immediately(self):
        real = serve_web.updater.latest_release
        with serve_web.updater._lock:
            saved = dict(serve_web.updater._state)
            serve_web.updater._state.update(state="idle", available=False, error=None)
        release = threading.Event()

        def slow():
            release.wait(3)
            return {"tag_name": "v9.9.9", "assets": []}

        serve_web.updater.latest_release = slow
        try:
            code, body = self.req("POST", "/api/update/check", body=b"{}",
                                  headers={"Origin": "http://127.0.0.1:%d" % self.port,
                                           "Content-Type": "application/json"})
            self.assertEqual(code, 200)
            st = json.loads(body)
            self.assertIn(st["state"], ("checking", "idle"))
            release.set()
            # the background worker settles back to idle on its own
            for _ in range(200):
                st = json.loads(self.req("GET", "/api/update")[1])
                if st["state"] != "checking":
                    break
                time.sleep(0.02)
            self.assertEqual(st["state"], "idle")
        finally:
            release.set()
            end = time.time() + 3
            while serve_web.updater.status()["state"] == "checking" and time.time() < end:
                time.sleep(0.02)
            with serve_web.updater._lock:
                serve_web.updater._state.clear()
                serve_web.updater._state.update(saved)
            serve_web.updater.latest_release = real

    def test_dns_rebinding_host_rejected(self):
        code, _ = self.req("GET", "/api/health", headers={"Host": "evil.example"})
        self.assertEqual(code, 403)

    def test_ip_literal_host_accepted(self):
        code, _ = self.req("GET", "/api/health", headers={"Host": "10.1.2.3:8421"})
        self.assertEqual(code, 200)

    def test_cross_origin_post_rejected(self):
        code, _ = self.req("POST", "/api/links/drop?url=x",
                           headers={"Origin": "https://evil.example"})
        self.assertEqual(code, 403)

    def test_same_origin_post_accepted(self):
        # Bad payload, but it should get past the origin guard (400, not 403).
        code, _ = self.req("POST", "/api/cover/cache", body=b"{}",
                           headers={"Origin": "http://127.0.0.1:%d" % self.port,
                                    "Content-Type": "application/json"})
        self.assertEqual(code, 400)

    def test_drop_is_post_only(self):
        code, _ = self.req("GET", "/api/links/drop?url=x")
        self.assertEqual(code, 404)

    def test_traversal_blocked(self):
        code, _ = self.req("GET", "/lib/..%2F..%2Flinks.json")
        self.assertEqual(code, 404)
        code, _ = self.req("GET", "/cover/..%2F..%2Flinks.json")
        self.assertEqual(code, 404)


class CoverIndexTests(unittest.TestCase):
    """/api/cover/index hands the page the durable url -> filename map.

    The page keeps that map in memory only, so without this endpoint every
    reload re-learned each thumbnail at its own pace and the same song showed
    a local file in one view and the raw remote URL in another.
    """

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="kot-covers-")
        cls._saved = (serve_web.COVER_DIR, serve_web.COVERS_JSON)
        serve_web.COVER_DIR = cls.tmp
        serve_web.COVERS_JSON = os.path.join(cls.tmp, "covers.json")
        cls.srv = serve_web.make_server("127.0.0.1", 0)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        (serve_web.COVER_DIR, serve_web.COVERS_JSON) = cls._saved
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def req(self, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        c.request(method, path, body=body, headers=headers or {})
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, data

    def post_cover(self, url, payload=b"\xff\xd8\xff\xe0fakjpeg"):
        body = json.dumps({"url": url, "data": base64.b64encode(payload).decode()}).encode()
        return self.req("POST", "/api/cover/cache", body=body,
                        headers={"Origin": "http://127.0.0.1:%d" % self.port,
                                 "Content-Type": "application/json"})

    def test_index_lists_cached_covers(self):
        code, body = self.post_cover("https://img.example/a.jpg")
        self.assertEqual(code, 200)
        f = json.loads(body)["file"]
        code, body = self.req("GET", "/api/cover/index")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body), {"https://img.example/a.jpg": f})

    def test_index_is_empty_without_a_map(self):
        if os.path.exists(serve_web.COVERS_JSON):
            os.remove(serve_web.COVERS_JSON)
        code, body = self.req("GET", "/api/cover/index")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body), {})

    def test_warm_covers_fetches_each_remote_cover_once_and_keeps_going(self):
        # A cover already on disk must not be fetched again, duplicates
        # collapse, /cover/ urls are skipped, and one failure must not stop
        # the rest of the playlist's artwork from landing locally.
        serve_web.cover_store("https://img.example/warm-cached.jpg", b"\xff\xd8\xff cached")
        got = []
        def fake(url):
            got.append(url)
            if "broken" in url:
                raise RuntimeError("boom")
            return b"\xff\xd8\xff" + url.encode()
        serve_web.warm_covers([
            "https://img.example/warm-a.jpg",
            "https://img.example/warm-a.jpg",
            "/cover/already.jpg",
            "https://img.example/warm-cached.jpg",
            "https://img.example/warm-broken.jpg",
            "https://img.example/warm-b.jpg",
            "",
        ], delay=0, fetch=fake)
        self.assertEqual(got, ["https://img.example/warm-a.jpg",
                               "https://img.example/warm-broken.jpg",
                               "https://img.example/warm-b.jpg"])
        self.assertNotEqual(serve_web.cover_local("https://img.example/warm-a.jpg"),
                            "https://img.example/warm-a.jpg")
        self.assertNotEqual(serve_web.cover_local("https://img.example/warm-b.jpg"),
                            "https://img.example/warm-b.jpg")
        # The failure was neither retried nor cached.
        self.assertEqual(serve_web.cover_local("https://img.example/warm-broken.jpg"),
                         "https://img.example/warm-broken.jpg")

    def test_playlist_cover_is_returned_in_links_and_get(self):
        original = serve_web.read_links
        serve_web.read_links = lambda: [{
            "url": "https://open.spotify.com/playlist/example",
            "name": "Example", "count": 1, "total": 1,
            "tracks": [{"t": "Song", "cover": "https://img.example/a.jpg"}],
            "cover": "https://img.example/a.jpg",
        }]
        old_covers = serve_web.COVERS_JSON
        serve_web.COVERS_JSON = os.path.join(self.tmp, "no-cover-map.json")
        try:
            code, body = self.req("GET", "/api/links")
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(body)["links"][0]["cover"],
                             "https://img.example/a.jpg")
            code, body = self.req("GET", "/api/links/get?url=" +
                                  urllib.parse.quote("https://open.spotify.com/playlist/example"))
            self.assertEqual(code, 200)
            result = json.loads(body)
            self.assertEqual(result["cover"], "https://img.example/a.jpg")
            self.assertEqual(result["tracks"][0]["cover"], "https://img.example/a.jpg")
        finally:
            serve_web.read_links = original
            serve_web.COVERS_JSON = old_covers

    def test_resolve_prefers_the_playlists_own_thumbnail(self):
        import spotify_get
        saved = (spotify_get.resolve, spotify_get.playlist_image,
                 serve_web.save_link, serve_web.warm_covers)
        saved_links = []
        warmed = []
        warmed_evt = threading.Event()
        def record_warm(urls):
            warmed.append(list(urls))
            warmed_evt.set()
        serve_web.warm_covers = record_warm
        spotify_get.resolve = lambda url: ("My Playlist", [
            {"title": "T", "artist": "A", "dur": 4.0, "album": "",
             "cover": "https://img.example/first.jpg"}])
        spotify_get.playlist_image = lambda url: "https://i.scdn.co/image/plthumb"
        serve_web.save_link = lambda url, jr: saved_links.append(jr)
        target = "/api/spot/resolve?url=" + urllib.parse.quote(
            "https://open.spotify.com/playlist/abc123")
        try:
            code, body = self.req("GET", target)
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(body)["cover"],
                             "https://i.scdn.co/image/plthumb")
            self.assertEqual(saved_links[-1]["cover"],
                             "https://i.scdn.co/image/plthumb")
            # The add-time warmer is kicked off with every stored cover url,
            # so the artwork lands on disk instead of being re-fetched by
            # every tile, hover and session afterwards.
            self.assertTrue(warmed_evt.wait(2))
            self.assertIn("https://i.scdn.co/image/plthumb", warmed[0])
            self.assertIn("https://img.example/first.jpg", warmed[0])
            # No image from Spotify: the first track's art still covers it.
            spotify_get.playlist_image = lambda url: None
            code, body = self.req("GET", target)
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(body)["cover"],
                             "https://img.example/first.jpg")
        finally:
            spotify_get.resolve, spotify_get.playlist_image = saved[:2]
            serve_web.save_link = saved[2]
            serve_web.warm_covers = saved[3]

    def test_index_is_closed_behind_the_password(self):
        saved = (serve_web.PASSWORD, serve_web.AUTH, serve_web.SESSION)
        serve_web.PASSWORD, serve_web.AUTH = "hunter2", True
        serve_web.SESSION = serve_web._session_token()
        serve_web._fails.clear()
        try:
            code, body = self.req("GET", "/api/cover/index")
            self.assertEqual(code, 401)
            self.assertEqual(json.loads(body)["error"], "auth")
        finally:
            (serve_web.PASSWORD, serve_web.AUTH, serve_web.SESSION) = saved
            serve_web._fails.clear()


class SkipTests(unittest.TestCase):
    """/api/skips remembers songs skipped early, so smart shuffle never deals
    a rejected song back or seeds from it - across reloads and devices."""

    @classmethod
    def setUpClass(cls):
        cls._saved = serve_web.SKIPS
        cls.tmp = tempfile.mkdtemp(prefix="kot-skips-")
        serve_web.SKIPS = os.path.join(cls.tmp, "skips.json")
        cls.srv = serve_web.make_server("127.0.0.1", 0)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        serve_web.SKIPS = cls._saved
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def req(self, method, path, body=None):
        headers = {"Origin": "http://127.0.0.1:%d" % self.port}
        if body is not None:
            headers["Content-Type"] = "application/json"
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        c.request(method, path, body=body, headers=headers)
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, data

    def post(self, body):
        return self.req("POST", "/api/skips", json.dumps(body).encode())[0]

    def get(self):
        return json.loads(self.req("GET", "/api/skips")[1])

    def test_skip_counts_and_finish_forgets(self):
        self.assertEqual(self.post({"key": "Song|Artist"}), 200)
        self.assertEqual(self.post({"key": "Song|Artist"}), 200)
        self.assertEqual(self.get()["Song|Artist"]["n"], 2)
        self.assertEqual(self.post({"key": "Song|Artist", "finished": True}), 200)
        self.assertNotIn("Song|Artist", self.get())

    def test_old_skips_expire(self):
        serve_web.note_skip("Old|One", False, now=time.time() - serve_web.SKIP_TTL - 10)
        self.assertNotIn("Old|One", self.get())

    def test_rejects_keys_that_are_not_title_artist(self):
        self.assertEqual(self.post({"key": "nobar"}), 400)
        self.assertEqual(self.req("POST", "/api/skips", b"not json")[0], 400)


class TrackIdTests(unittest.TestCase):
    """/api/trackids keeps the title|artist -> id map next to the library.

    The page remembered which video it downloaded for a track in localStorage
    only, so a cleared web view, a second device or a slightly different
    title/artist sent a song that was already on disk back through a fresh
    search - and a search can answer with another video, which downloads the
    song again under its own id.
    """

    @classmethod
    def setUpClass(cls):
        cls._saved = (serve_web.LIB, serve_web.TRACKIDS)
        cls.tmp = tempfile.mkdtemp(prefix="kot-ids-")
        for name in ("abc123.m4a", "zzz999.mp3", "abc123_preview.m4a"):
            with open(os.path.join(cls.tmp, name), "wb") as f:
                f.write(b"\0\1")
        serve_web.LIB = cls.tmp
        serve_web.TRACKIDS = os.path.join(cls.tmp, "webstate", "trackids.json")
        os.makedirs(os.path.dirname(serve_web.TRACKIDS), exist_ok=True)
        cls.srv = serve_web.make_server("127.0.0.1", 0)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        (serve_web.LIB, serve_web.TRACKIDS) = cls._saved
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def req(self, method, path, body=None):
        headers = {"Origin": "http://127.0.0.1:%d" % self.port}
        if body is not None:
            headers["Content-Type"] = "application/json"
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        c.request(method, path, body=body, headers=headers)
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, data

    def post_ids(self, ids):
        return self.req("POST", "/api/trackids", json.dumps({"ids": ids}).encode())

    def ids(self):
        return json.loads(self.req("GET", "/api/trackids")[1])

    def test_remembers_and_forgets(self):
        with open(serve_web.TRACKIDS, "w") as f:
            f.write("{}")
        self.assertEqual(self.post_ids({"Song One|Artist": "abc123"})[0], 200)
        self.assertEqual(self.ids().get("Song One|Artist"), "abc123")
        # a second report merges instead of replacing the map
        self.post_ids({"Song Two|Artist": "zzz999"})
        self.assertEqual(self.ids(), {"Song One|Artist": "abc123",
                                      "Song Two|Artist": "zzz999"})
        # an empty id forgets a pairing the track made wrong
        self.post_ids({"Song Two|Artist": ""})
        self.assertNotIn("Song Two|Artist", self.ids())

    def test_drops_ids_whose_file_is_gone(self):
        with open(serve_web.TRACKIDS, "w") as f:
            json.dump({"Kept|A": "abc123", "Deleted|A": "gone999"}, f)
        self.assertEqual(self.ids(), {"Kept|A": "abc123"})

    def test_check_keeps_pairings_on_disk_and_names_the_rest_gone(self):
        # The page hands over its localStorage-only pairings on load. One whose
        # file is here is kept (no second download); one whose file was
        # deleted - a wrong match removed by hand - comes back as `gone`, so
        # the page searches again instead of re-fetching the same upload.
        with open(serve_web.TRACKIDS, "w") as f:
            f.write("{}")
        code, body = self.req("POST", "/api/trackids", json.dumps(
            {"ids": {"Kept|A": "abc123", "Boss Theme|LouisF": "sc-1940629487"},
             "check": True}).encode())
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["gone"], ["Boss Theme|LouisF"])
        self.assertEqual(self.ids(), {"Kept|A": "abc123"})
        with open(serve_web.TRACKIDS) as f:
            self.assertNotIn("Boss Theme|LouisF", json.load(f))

    def test_ignores_ids_that_are_not_track_ids(self):
        with open(serve_web.TRACKIDS, "w") as f:
            f.write("{}")
        self.post_ids({"Bad|A": "../../etc/passwd", "Also|A": "has space"})
        self.assertEqual(self.ids(), {})
        self.assertEqual(self.req("POST", "/api/trackids", b"{}")[0], 400)


class SongCacheTests(unittest.TestCase):
    def setUp(self):
        # TRACKIDS is fixed from LIB at import, so patching LIB alone left
        # cache_clear() rewriting the real ~/Music/Kotassium map.
        self._saved = (serve_web.LIB, serve_web.TRACKIDS)
        self.tmp = tempfile.mkdtemp(prefix="kot-cache-")
        serve_web.LIB = self.tmp
        serve_web.TRACKIDS = os.path.join(self.tmp, "webstate", "trackids.json")
        for name in ("aaa111.mp3", "aaa111_preview.mp3", "bbb222.m4a",
                     "ccc333.webm", "ccc333_preview.webm", ".yt_ddd444.webm",
                     "notes.txt"):
            with open(os.path.join(self.tmp, name), "wb") as f:
                f.write(b"x" * 10)
        os.makedirs(os.path.join(self.tmp, "webstate"))
        with open(os.path.join(self.tmp, "webstate", "links.json"), "w") as f:
            f.write("[]")

    def tearDown(self):
        serve_web.LIB, serve_web.TRACKIDS = self._saved
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_stats_count_tracks_and_bytes(self):
        st = serve_web.cache_stats()
        self.assertEqual((st["tracks"], st["bytes"]), (3, 50))

    def test_clear_forgets_pairings_except_the_playing_track(self):
        serve_web.write_trackids({"ASGORE|Toby Fox": "aaa111", "Playing|A": "ccc333"})
        serve_web.cache_clear(keep=["ccc333"])
        with open(serve_web.TRACKIDS) as f:
            self.assertEqual(json.load(f), {"Playing|A": "ccc333"})

    def test_clear_removes_audio_and_spares_the_rest(self):
        st = serve_web.cache_clear(keep=["ccc333"])
        self.assertEqual((st["tracks"], st["bytes"]), (1, 20))
        self.assertEqual(sorted(os.listdir(self.tmp)),
                         [".yt_ddd444.webm", "ccc333.webm",
                          "ccc333_preview.webm", "notes.txt", "webstate"])


class ResolverTests(unittest.TestCase):
    def test_ytdlp_resolves(self):
        self.assertTrue(serve_web.YTDLP, "yt-dlp should resolve to a command")

    def test_desktop_download_asks_for_m4a_audio_first(self):
        # A filtering HTTPS proxy that can only inspect MP4 answered 403 to
        # yt-dlp's default pick, WebM/Opus, so every desktop download failed.
        launched = []

        class FakeProc:
            stdout = iter(())

            def wait(self):
                return 1

        def fake_popen(cmd, **kw):
            launched.append(cmd)
            return FakeProc()

        lib = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, lib, True)
        for name, value in (("LIB", lib), ("FFMPEG", "/bin/true"), ("YTDLP", ["yt-dlp"]),
                            ("YTDLP_INPROC", False), ("_macos_ca_bundle", lambda: None)):
            self.addCleanup(setattr, serve_web, name, getattr(serve_web, name))
            setattr(serve_web, name, value)
        self.addCleanup(setattr, serve_web.subprocess, "Popen", serve_web.subprocess.Popen)
        serve_web.subprocess.Popen = fake_popen

        with self.assertRaises(RuntimeError):
            serve_web.ytdl("jNQXAC9IVRw")
        cmd = launched[0]
        self.assertIn("-f", cmd)
        self.assertEqual(cmd[cmd.index("-f") + 1], "bestaudio[ext=m4a]/bestaudio/best")
        # yt-dlp is handed the ffmpeg the server found: Finder's PATH has no
        # /opt/homebrew/bin, so yt-dlp's own lookup misses it.
        self.assertEqual(cmd[cmd.index("--ffmpeg-location") + 1], "/bin/true")

    def test_host_helpers(self):
        self.assertTrue(serve_web.host_allowed("127.0.0.1:8421"))
        self.assertTrue(serve_web.host_allowed("localhost"))
        self.assertTrue(serve_web.host_allowed("[::1]:8421"))
        self.assertFalse(serve_web.host_allowed("attacker.example"))
        self.assertTrue(serve_web.origin_allowed(None, "127.0.0.1:8421"))
        self.assertTrue(serve_web.origin_allowed("http://127.0.0.1:8421", "127.0.0.1:8421"))
        self.assertFalse(serve_web.origin_allowed("https://attacker.example", "127.0.0.1:8421"))


class AuthTests(unittest.TestCase):
    """The password gate that makes a public URL safe."""

    @classmethod
    def setUpClass(cls):
        cls._saved = (serve_web.PASSWORD, serve_web.AUTH, serve_web.SESSION, serve_web.STATE)
        cls.tmp = tempfile.mkdtemp(prefix="kot-auth-")
        serve_web.STATE = cls.tmp
        serve_web.PASSWORD = "hunter2"
        serve_web.AUTH = True
        serve_web.SESSION = serve_web._session_token()
        serve_web._fails.clear()
        cls.srv = serve_web.make_server("127.0.0.1", 0)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        shutil.rmtree(cls.tmp, ignore_errors=True)
        (serve_web.PASSWORD, serve_web.AUTH, serve_web.SESSION, serve_web.STATE) = cls._saved

    def req(self, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        c.request(method, path, body=body, headers=headers or {})
        r = c.getresponse()
        data = r.read()
        hdrs = dict(r.getheaders())
        c.close()
        return r.status, hdrs, data

    def test_page_redirects_to_login(self):
        code, hdrs, _ = self.req("GET", "/")
        self.assertEqual(code, 303)
        self.assertTrue(hdrs.get("Location", "").startswith("/login"))

    def test_api_is_closed(self):
        code, _, body = self.req("GET", "/api/library")
        self.assertEqual(code, 401)
        self.assertEqual(json.loads(body)["error"], "auth")

    def test_audio_is_closed(self):
        code, _, _ = self.req("GET", "/lib/whatever.mp3")
        self.assertEqual(code, 401)

    def test_health_and_manifest_stay_public(self):
        self.assertEqual(self.req("GET", "/api/health")[0], 200)
        self.assertEqual(self.req("GET", "/manifest.webmanifest")[0], 200)
        self.assertEqual(self.req("GET", "/login")[0], 200)

    def test_login_rejects_wrong_password(self):
        code, _, body = self.req("POST", "/login", body="password=nope",
                                 headers={"Content-Type": "application/x-www-form-urlencoded",
                                          "Origin": "http://127.0.0.1:%d" % self.port})
        self.assertEqual(code, 401)
        self.assertIn(b"Wrong password", body)

    def test_login_grants_a_session(self):
        origin = "http://127.0.0.1:%d" % self.port
        code, hdrs, _ = self.req("POST", "/login", body="password=hunter2",
                                 headers={"Content-Type": "application/x-www-form-urlencoded",
                                          "Origin": origin})
        self.assertEqual(code, 303)
        cookie = hdrs.get("Set-Cookie", "")
        self.assertIn("kot_session=", cookie)
        self.assertIn("HttpOnly", cookie)
        tok = cookie.split("kot_session=")[1].split(";")[0]
        code, _, body = self.req("GET", "/", headers={"Cookie": "kot_session=" + tok})
        self.assertEqual(code, 200)
        self.assertIn(b"Kotassium", body)
        code, _, _ = self.req("GET", "/api/library", headers={"Cookie": "kot_session=" + tok})
        self.assertEqual(code, 200)

    def test_login_keeps_the_destination(self):
        # The shells open /?desktop=1; losing that flag after login would start
        # the 2s reload poll and reload the app mid-track on every deploy.
        code, hdrs, _ = self.req("GET", "/?desktop=1")
        self.assertEqual(code, 303)
        loc = hdrs.get("Location", "")
        self.assertTrue(loc.startswith("/login?next="))
        self.assertEqual(urllib.parse.unquote(loc.split("next=")[1]), "/?desktop=1")

        code, hdrs, _ = self.req(
            "POST", "/login", body="password=hunter2&next=%2F%3Fdesktop%3D1",
            headers={"Content-Type": "application/x-www-form-urlencoded",
                     "Origin": "http://127.0.0.1:%d" % self.port})
        self.assertEqual(code, 303)
        self.assertEqual(hdrs.get("Location"), "/?desktop=1")

    def test_login_does_not_redirect_off_site(self):
        code, hdrs, _ = self.req(
            "POST", "/login", body="password=hunter2&next=%2F%2Fevil.example",
            headers={"Content-Type": "application/x-www-form-urlencoded",
                     "Origin": "http://127.0.0.1:%d" % self.port})
        self.assertEqual(code, 303)
        self.assertEqual(hdrs.get("Location"), "/")

    def test_tunnel_hostname_is_accepted(self):
        # A reverse proxy forwards Host: <public name>; without the allowlist
        # every tunnel would 403 on the first request.
        saved = serve_web.EXTRA_HOSTS
        serve_web.EXTRA_HOSTS = ("music.example.com",)
        try:
            self.assertTrue(serve_web.host_allowed("music.example.com"))
            self.assertTrue(serve_web.host_allowed("music.example.com:443"))
            self.assertFalse(serve_web.host_allowed("evil.example"))
            code, _, _ = self.req("GET", "/api/health", headers={"Host": "music.example.com"})
            self.assertEqual(code, 200)
        finally:
            serve_web.EXTRA_HOSTS = saved

    def test_forged_cookie_is_rejected(self):
        code, _, _ = self.req("GET", "/", headers={"Cookie": "kot_session=deadbeef"})
        self.assertEqual(code, 303)

    def test_logout_clears_the_cookie(self):
        code, hdrs, _ = self.req("POST", "/logout", body="",
                                 headers={"Cookie": "kot_session=" + serve_web.SESSION,
                                          "Origin": "http://127.0.0.1:%d" % self.port})
        self.assertEqual(code, 303)
        self.assertIn("Max-Age=0", hdrs.get("Set-Cookie", ""))


class LibraryFormatTests(unittest.TestCase):
    """Android has no ffmpeg, so the library must accept whatever container
    yt-dlp produced instead of assuming every track is an mp3."""

    @classmethod
    def setUpClass(cls):
        cls._lib = serve_web.LIB
        cls.tmp = tempfile.mkdtemp(prefix="kot-lib-")
        for name, data in (("abc.m4a", b"\0\1\2\3"), ("def.mp3", b"\0\1")):
            with open(os.path.join(cls.tmp, name), "wb") as f:
                f.write(data)
        serve_web.LIB = cls.tmp
        cls.srv = serve_web.make_server("127.0.0.1", 0)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        serve_web.LIB = cls._lib
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def req(self, path):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        c.request("GET", path)
        r = c.getresponse()
        data = r.read()
        hdrs = dict(r.getheaders())
        c.close()
        return r.status, hdrs, data

    def test_m4a_and_mp3_are_listed(self):
        code, _, body = self.req("/api/library")
        self.assertEqual(code, 200)
        names = {e["name"] for e in json.loads(body)["library"]}
        self.assertEqual(names, {"abc", "def"})

    def test_m4a_served_as_mp4(self):
        code, hdrs, body = self.req("/lib/abc.m4a")
        self.assertEqual(code, 200)
        self.assertEqual(hdrs["Content-Type"], "audio/mp4")
        self.assertEqual(body, b"\0\1\2\3")

    def test_track_path_finds_any_container(self):
        self.assertTrue(serve_web.track_path("abc").endswith("abc.m4a"))
        self.assertTrue(serve_web.track_path("def").endswith("def.mp3"))
        self.assertIsNone(serve_web.track_path("missing"))

    def test_preview_redirects_when_ffmpeg_is_missing(self):
        # Without ffmpeg the player must still start: the preview URL is a
        # redirect to the real track, not a 404.
        saved = serve_web.FFMPEG
        serve_web.FFMPEG = None
        try:
            code, hdrs, _ = self.req("/lib/abc_preview.mp3")
            self.assertEqual(code, 302)
            self.assertEqual(hdrs["Location"], "/lib/abc.m4a")
        finally:
            serve_web.FFMPEG = saved

    def test_previews_are_not_tracks(self):
        self.assertIsNone(serve_web.track_name("abc_preview.mp3"))
        self.assertIsNone(serve_web.track_name(".yt_abc.m4a"))
        self.assertIsNone(serve_web.track_name("links.json"))
        self.assertEqual(serve_web.track_name("abc.m4a"), "abc")


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg")
class DashRemuxTests(unittest.TestCase):
    """yt-dlp keeps YouTube's fragmented DASH .m4a when its ffmpeg fixup cannot
    run. macOS's WebView times that file at twice its length and plays it as
    constant crackle, so the server rewrites it as a plain MP4."""

    def test_dash_download_becomes_plain_mp4(self):
        import subprocess
        tmp = tempfile.mkdtemp(prefix="kot-dash-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        dash = os.path.join(tmp, "vid.m4a")
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=f=440:d=3",
                        "-c:a", "aac", "-brand", "dash",
                        "-movflags", "frag_keyframe+empty_moov+default_base_moof",
                        "-frag_duration", "500000", "-f", "mp4", dash], check=True)
        self.assertTrue(serve_web._is_dash(dash))
        saved = serve_web.FFMPEG
        serve_web.FFMPEG = shutil.which("ffmpeg")
        try:
            self.assertTrue(serve_web._remux_dash(dash))
            self.assertFalse(serve_web._remux_dash(dash))  # already plain: no-op
        finally:
            serve_web.FFMPEG = saved
        self.assertFalse(serve_web._is_dash(dash))
        self.assertEqual(os.listdir(tmp), ["vid.m4a"])  # no temp file left
        dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                    "-of", "csv=p=0", dash], capture_output=True, text=True,
                                   check=True).stdout)
        self.assertAlmostEqual(dur, 3.0, delta=0.1)


class BaseDirTests(unittest.TestCase):
    def test_env_override_wins(self):
        saved = os.environ.get("KOTASSIUM_BASE")
        os.environ["KOTASSIUM_BASE"] = "/tmp/kotassium-android"
        try:
            self.assertEqual(serve_web._base_dir(), "/tmp/kotassium-android")
        finally:
            if saved is None:
                os.environ.pop("KOTASSIUM_BASE", None)
            else:
                os.environ["KOTASSIUM_BASE"] = saved


class AddToPlaylistTests(unittest.TestCase):
    """The playback bar's save button drives these two routes."""

    @classmethod
    def setUpClass(cls):
        cls.srv = serve_web.make_server("127.0.0.1", 0)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.saved_links = serve_web.LINKS
        serve_web.LINKS = os.path.join(self.tmp, "links.json")
        with open(serve_web.LINKS, "w") as fh:
            json.dump([{"url": "u-road", "name": "Road Trip", "count": 1,
                        "tracks": [{"t": "A", "a": "B", "ms": 1000}]},
                       {"url": "u-focus", "name": "Focus", "count": 0,
                        "tracks": []}], fh)

    def tearDown(self):
        serve_web.LINKS = self.saved_links
        shutil.rmtree(self.tmp, ignore_errors=True)

    def req(self, method, path, body=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        c.request(method, path, body=body,
                  headers={"Content-Type": "application/json"} if body else {})
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, (json.loads(data) if data else {})

    def test_contains_answers_for_every_playlist(self):
        code, body = self.req("GET", "/api/links/contains?t=A&a=B")
        self.assertEqual(code, 200)
        self.assertEqual(body["contains"], {"u-road": True, "u-focus": False})
        code, body = self.req("GET", "/api/links/contains?t=Missing&a=B")
        self.assertEqual(body["contains"], {"u-road": False, "u-focus": False})

    def test_add_remove_round_trip_updates_count_and_membership(self):
        track = {"t": "C", "a": "D", "ms": 2000}
        code, body = self.req("POST", "/api/links/track",
                              json.dumps({"url": "u-focus", "op": "add", "track": track}))
        self.assertEqual(code, 200)
        self.assertTrue(body["contains"])
        self.assertEqual(body["count"], 1)
        code, body = self.req("POST", "/api/links/track",
                              json.dumps({"url": "u-focus", "op": "add", "track": track}))
        self.assertEqual(body["count"], 1)  # adding twice must not duplicate
        code, body = self.req("GET", "/api/links/contains?t=C&a=D")
        self.assertTrue(body["contains"]["u-focus"])
        code, body = self.req("POST", "/api/links/track",
                              json.dumps({"url": "u-focus", "op": "remove", "track": track}))
        self.assertFalse(body["contains"])
        self.assertEqual(body["count"], 0)
        code, links = self.req("GET", "/api/links")
        focus = next(l for l in links["links"] if l["url"] == "u-focus")
        self.assertEqual(focus["count"], 0)

    def test_bad_requests_are_rejected(self):
        code, _ = self.req("POST", "/api/links/track",
                           json.dumps({"url": "", "op": "add", "track": {"t": "x"}}))
        self.assertEqual(code, 400)
        code, _ = self.req("POST", "/api/links/track",
                           json.dumps({"url": "u-missing", "op": "add", "track": {"t": "x"}}))
        self.assertEqual(code, 404)
        code, _ = self.req("POST", "/api/links/track", "not json")
        self.assertEqual(code, 400)


if __name__ == "__main__":
    unittest.main()


class RecommendTests(unittest.TestCase):
    """/api/recommend seeds Spotify's radio from the playing track's title and
    artist, and refuses a search hit that shares no word with them."""

    @classmethod
    def setUpClass(cls):
        cls.srv = serve_web.make_server("127.0.0.1", 0)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def get(self, query, hit):
        import spotify_get
        from unittest import mock
        rec = [{"title": "Loonboon", "artist": "Laura Shigihara", "dur": 107.0, "album": "PvZ", "cover": ""}]
        with mock.patch.object(spotify_get, "spotify_search", lambda p, q, n: hit), \
             mock.patch.object(spotify_get, "spotify_recommend", lambda p, uri, n, db=None: rec), \
             mock.patch.object(spotify_get.TokenProvider, "bearer", lambda self: "tok"):
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
            c.request("GET", "/api/recommend?" + query)
            body = json.loads(c.getresponse().read())
            c.close()
        return body

    def test_matching_seed_returns_its_radio(self):
        body = self.get("t=ASGORE&a=Toby%20Fox",
                        [{"title": "ASGORE", "artist": "Toby Fox", "uri": "spotify:track:X"}])
        self.assertEqual(body["results"], [{"title": "Loonboon", "artist": "Laura Shigihara",
                                            "dur": 107.0, "album": "PvZ", "cover": ""}])

    def test_unrelated_search_hit_is_not_a_seed(self):
        body = self.get("t=zzqqxx&a=", [{"title": "HOLLYWOOD", "artist": "1300SAINT", "uri": "spotify:track:Y"}])
        self.assertEqual(body["results"], [])
        self.assertIn("error", body)
