"""Songs play while they download: /api/stream serves a file that is still
being written, and a near-certain pick is announced before it is checked."""
import http.client
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import serve_web
import matching

DATA = bytes(range(256)) * 1000


class StreamTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.lib, serve_web.LIB = serve_web.LIB, self.dir
        self.srv = serve_web.make_server("127.0.0.1", 0)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.raw = os.path.join(self.dir, ".yt_vid1.m4a")

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        serve_web.LIB = self.lib
        serve_web._streams.clear()
        shutil.rmtree(self.dir)

    def get(self, path="/api/stream?id=vid1", rng=None):
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_address[1], timeout=5)
        c.request("GET", path, headers={"Range": rng} if rng else {})
        self.addCleanup(c.close)
        return c.getresponse()

    def part(self, n):
        with open(self.raw + ".part", "wb") as f:
            f.write(DATA[:n])
        serve_web.stream_note("vid1", self.raw + ".part", n, len(DATA))

    def finish(self):
        with open(self.raw + ".part", "ab") as f:
            f.write(DATA[os.path.getsize(self.raw + ".part"):])
        os.replace(self.raw + ".part", self.raw)
        serve_web.stream_update("vid1", complete=True)

    def test_bytes_arrive_before_the_download_ends(self):
        self.part(5000)
        r = self.get(rng="bytes=0-")
        self.assertEqual(r.status, 206)
        self.assertEqual(r.getheader("Content-Range"), "bytes 0-%d/%d" % (len(DATA) - 1, len(DATA)))
        self.assertEqual(r.read(5000), DATA[:5000])
        self.finish()
        self.assertEqual(r.read(), DATA[5000:])

    def test_seek_past_the_downloaded_part_waits_for_it(self):
        self.part(5000)
        threading.Timer(0.3, self.finish).start()
        r = self.get(rng="bytes=200000-200099")
        self.assertEqual(r.read(), DATA[200000:200100])

    def test_failed_download_ends_the_stream(self):
        self.part(5000)
        r = self.get(rng="bytes=0-")
        threading.Timer(0.2, serve_web.stream_update, ["vid1"], {"failed": True}).start()
        with self.assertRaises(http.client.IncompleteRead):
            r.read()

    def dash(self, frames=(5, 300, 9), count=3):
        """A DASH AAC file (stereo, 44.1 kHz) whose fragments hold `frames`."""
        def box(kind, body):
            return (len(body) + 8).to_bytes(4, "big") + kind + body

        def u32(*n):
            return b"".join(v.to_bytes(4, "big") for v in n)
        config = bytes.fromhex("0327000100041f4015000000000000000000000005021210060102")
        moov = box(b"moov", box(b"esds", bytes(4) + config))
        frags = []
        for n in range(count):
            body = b"".join(bytes([n + 1]) * size for size in frames)
            tfdt = box(b"tfdt", u32(0, 1000 * n))
            size = 16 + 16 + 8 + 12 + 4 * len(frames) + 8     # headers up to the audio
            trun = box(b"trun", u32(0x201, len(frames), size) + u32(*frames))
            moof = box(b"moof", box(b"traf", tfdt + trun))
            self.assertEqual(len(moof) + 8, size)
            frags.append(moof + box(b"mdat", body))
        sidx = u32(0, 1, 44100, 0, 0) + bytes(2) + count.to_bytes(2, "big")
        for f in frags:
            sidx += u32(len(f), 1024 * len(frames), 0)
        return box(b"ftyp", b"dash") + moov + box(b"sidx", sidx), frags

    def test_apple_gets_the_running_download_as_hls(self):
        head, frags = self.dash()
        data = head + b"".join(frags)
        upto = len(head) + len(frags[0])
        with open(self.raw + ".part", "wb") as f:
            f.write(data[:upto])
        serve_web.stream_note("vid1", self.raw + ".part", upto, len(data))
        text = self.get("/api/hls/vid1.m3u8").read().decode()
        self.assertEqual(text.count("#EXTINF:0.069660,"), 3)    # all of it, already
        self.assertIn("#EXT-X-ENDLIST", text)
        seg = self.get("/api/hls/vid1/0.aac").read()
        self.assertEqual(seg[:3], b"ID3")
        adts = seg[10 + seg[9]:]
        for size in (5, 300, 9):
            self.assertEqual(adts[:3], b"\xff\xf1\x50")
            self.assertEqual((adts[3] & 3) << 11 | adts[4] << 3 | adts[5] >> 5, size + 7)
            self.assertEqual(adts[7:7 + size], b"\x01" * size)
            adts = adts[7 + size:]
        self.assertEqual(adts, b"")

        def rest():
            with open(self.raw + ".part", "ab") as f:
                f.write(data[upto:])
        threading.Timer(0.3, rest).start()
        late = self.get("/api/hls/vid1/2.aac").read()           # waits for its bytes
        self.assertEqual(int.from_bytes(late[10 + late[9] - 8:10 + late[9]], "big"),
                         round(2000 / 44100 * 90000))
        self.assertEqual(self.get("/api/hls/vid1/3.aac").status, 404)

    def test_no_hls_for_other_files(self):
        self.part(len(DATA))
        self.finish()
        self.assertEqual(self.get("/api/hls/vid1.m3u8").status, 404)
        self.assertEqual(self.get("/api/hls/nope.m3u8").status, 404)

    def test_unknown_stream_and_bad_range(self):
        self.assertEqual(self.get("/api/stream?id=nope").status, 404)
        self.assertEqual(self.get("/api/stream?id=../etc/passwd").status, 404)
        self.part(10)
        self.assertEqual(self.get(rng="bytes=999999999-").status, 416)

    def test_running_download_opened_without_a_range_plays_front_to_back(self):
        # WebKitGTK: given a size or ranges it waits for the whole file
        self.part(5000)
        r = self.get()
        self.assertEqual((r.status, r.getheader("Accept-Ranges"), r.getheader("Content-Length")),
                         (200, "none", None))
        self.finish()
        self.assertEqual(r.read(), DATA)
        r = self.get("/api/stream?id=vid1&whole=1")       # the page does this to seek
        self.assertEqual((r.getheader("Accept-Ranges"), r.getheader("Content-Length")),
                         ("bytes", str(len(DATA))))

    def test_last_progress_report_keeps_the_path(self):
        self.part(5000)
        serve_web.stream_note("vid1", "NA", len(DATA), len(DATA))
        self.assertEqual(serve_web.stream_get("vid1")["path"], self.raw)

    def job(self, jid, until):
        end, j = time.time() + 5, {}
        while not until(j) and time.time() < end:
            time.sleep(0.02)
            j = json.loads(self.get("/api/job?id=" + jid).read())
        return j

    def test_job_says_when_the_song_can_play(self):
        release, orig = threading.Event(), serve_web.ytdl

        def fake(vid, progress=None):
            self.part(5)
            release.wait(5)
            return vid + ".mp3"

        serve_web.ytdl = fake
        try:
            jid = json.loads(self.get("/api/ytdl?id=vid1").read())["job"]
            j = self.job(jid, lambda j: j.get("stream"))
            self.assertEqual((j["status"], j["stream"]), ("running", "vid1"))
        finally:
            release.set()
            serve_web.ytdl = orig
        self.job(jid, lambda j: j.get("status") == "done")

    def test_quick_client_first_then_the_default(self):
        calls, orig, errors = [], serve_web._ytdl_proc, {}

        def fake(vid, progress=None, lane=None, elsewhere=None):
            client = lane and ("quick" if "visitor_data" in lane else lane["player_client"][0])
            calls.append(client)
            return errors.get(client, "ERROR: HTTP Error 500")

        for name, value in (("_ytdl_proc", fake), ("YTDLP_INPROC", False), ("YTDLP", ["x"]), ("FFMPEG", "x")):
            self.addCleanup(setattr, serve_web, name, getattr(serve_web, name))
            setattr(serve_web, name, value)
        for err, want in (("ERROR: Requested format is not available", ["visionos", None]),
                          ("ERROR: HTTP Error 403: Forbidden", ["visionos", "visionos", None]),
                          ("ERROR: Please sign in. Use --cookies", ["visionos"]),
                          ("ERROR: HTTP Error 429: Too Many Requests", ["visionos"])):
            errors["visionos"] = err
            calls.clear()
            self.assertRaises(RuntimeError, serve_web.ytdl, "vid1")
            self.assertEqual(calls, want, err)
        # with a visitor id a shorter lane goes first; only a 429 ends it there
        self.addCleanup(serve_web._visitor.__setitem__, 0, serve_web._visitor[0])
        serve_web._visitor[0] = "abc"
        errors["visionos"] = "ERROR: This video is unavailable"
        for err, want in (("ERROR: Sign in to confirm you're not a bot", ["quick", "visionos"]),
                          ("ERROR: HTTP Error 429: Too Many Requests", ["quick"])):
            errors["quick"] = err
            calls.clear()
            self.assertRaises(RuntimeError, serve_web.ytdl, "vid1")
            self.assertEqual(calls, want, err)

    def test_first_searches_run_side_by_side_and_are_not_repeated(self):
        both, asked = threading.Barrier(2, timeout=3), []

        def search(lane, wait=True):
            def ask(q):
                asked.append((lane, q))
                if wait:
                    both.wait()         # fails unless the other one is running too
                return {"results": [{"id": lane, "title": "Song", "dur": 200, "source": "youtube",
                                     "artist": "Band", "author": "Band", "kind": "song", "album": "LP"}]}
            return ask
        for name in ("ytm_search", "yt_search"):
            self.addCleanup(setattr, serve_web, name, getattr(serve_web, name))
            setattr(serve_web, name, search(name))
        serve_web._searches.clear()
        self.addCleanup(serve_web._searches.clear)
        tr = {"t": "Song", "a": "Band, Other", "album": "LP", "ms": 200000}
        serve_web._search_ahead(tr)()
        first = [("yt_search", "Band, Other Song"), ("ytm_search", "Band Song LP")]
        self.assertEqual(sorted(asked), first)
        for name in ("ytm_search", "yt_search"):
            setattr(serve_web, name, search(name, wait=False))
        serve_web.song_candidates(tr)
        self.assertEqual([asked.count(q) for q in first], [1, 1])

    @unittest.skipUnless(serve_web.FFMPEG, "ffmpeg not installed")
    def test_finished_download_becomes_an_mp3(self):
        serve_web.run_proc([serve_web.FFMPEG, "-v", "error", "-f", "lavfi", "-i",
                            "sine=duration=6", self.raw], 30)
        saved, serve_web.YTDLP = serve_web.YTDLP, ["unused"]
        self.addCleanup(setattr, serve_web, "YTDLP", saved)
        self.assertEqual(serve_web.ytdl("vid1"), "vid1.mp3")
        self.assertTrue(os.path.exists(self.raw))      # a player may be on it
        self.assertEqual(self.get().status, 200)

    def test_only_a_near_certain_upload_plays_before_it_is_checked(self):
        tr = {"t": "Song", "a": "Band", "album": "LP", "ms": 200000, "explicit": False}
        c = {"source": "youtube", "kind": "song", "score": 13, "dur": 201, "explicit": False}
        self.assertTrue(matching.trusted(c, tr))
        for bad in ({"kind": "video"}, {"score": 9}, {"dur": 208}, {"explicit": True}, {"source": "soundcloud"}):
            self.assertFalse(matching.trusted(dict(c, **bad), tr), bad)

    def test_ranges(self):
        for h, want in (("", (0, 99)), ("bytes=0-1", (0, 1)), ("bytes=50-", (50, 99)),
                        ("bytes=-10", (90, 99)), ("bytes=90-500", (90, 99)), ("bytes=100-", None)):
            self.assertEqual(serve_web.byte_range(h, 100), want, h)

    def test_raw_file_goes_once_idle_but_not_before(self):
        self.part(5)
        self.finish()
        serve_web.stream_retire("vid1")
        self.assertTrue(os.path.exists(self.raw))
        serve_web.stream_update("vid1", used=time.time() - serve_web.STREAM_KEEP - 1)
        serve_web.stream_retire("vid1")
        self.assertFalse(os.path.exists(self.raw))
        self.assertIsNone(serve_web.stream_get("vid1"))

    def test_sweep_leaves_recent_files(self):
        old, new = os.path.join(self.dir, ".yt_old.m4a"), os.path.join(self.dir, ".yt_new.m4a")
        for p in (old, new):
            open(p, "w").close()
        os.utime(old, (1, 1))
        serve_web.sweep_raw()
        self.assertEqual((os.path.exists(old), os.path.exists(new)), (False, True))

    def test_pick_announces_the_sure_upload_before_downloading_it(self):
        info = {"t": "Song", "a": "Band", "album": "LP", "ms": 200000, "explicit": None, "sid": ""}
        rows = [dict(source="youtube", kind="song", id="sure", title="Song", artist="Band",
                     album="LP", dur=200, explicit=None, score=13)]
        for name, value in (("_search_ahead", lambda t: lambda: None), ("song_info", lambda t: info), ("song_candidates", lambda i: (rows, False, False)),
                            ("verify_upload", lambda v, i: {"match": None, "secs": 200})):
            self.addCleanup(setattr, serve_web, name, getattr(serve_web, name))
            setattr(serve_web, name, value)
        heard = []

        def fetch(vid):
            heard.append("fetch " + vid)
            return vid + ".mp3"

        serve_web.pick_song(info, fetch, early=lambda v: heard.append("early " + v))
        self.assertEqual(heard, ["early sure", "fetch sure"])
        rows[0]["score"] = 9
        heard.clear()
        serve_web.pick_song(info, fetch, early=lambda v: heard.append("early " + v))
        self.assertEqual(heard, ["fetch sure"])


if __name__ == "__main__":
    unittest.main()
