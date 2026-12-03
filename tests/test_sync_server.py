import http.client
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.parse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import playlist_sync

SPOTIFY = "https://open.spotify.com/playlist/ABC"
CODE_SHAPE = re.compile(r"[2-9A-HJ-NP-Z]{4}-[2-9A-HJ-NP-Z]{4}-[2-9A-HJ-NP-Z]{4}")


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def api(port, method, path, body=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    headers = {"Content-Type": "application/json"} if body is not None else {}
    conn.request(method, path, body=json.dumps(body) if body is not None else None,
                 headers=headers)
    r = conn.getresponse()
    data = r.read()
    conn.close()
    return r.status, (json.loads(data) if data else {})


def wait_until(check, timeout=15.0, what="condition"):
    deadline = time.time() + timeout
    while True:
        try:
            done, value = check()
        except Exception:
            done, value = False, None
        if done:
            return value
        if time.time() > deadline:
            raise AssertionError("timed out waiting for " + what)
        time.sleep(0.1)


class SyncServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.procs = []
        self.hub_port = free_port()
        # A's Share listener gets a known free port instead of the default 8422.
        self.a = self.start("a", [
            {"url": SPOTIFY + "?si=1", "name": "Road Trip", "count": 1, "total": 1,
             "tracks": [{"t": "Song One", "a": "Band", "ms": 1000}]}],
            sync_cfg={"hub": {"on": False, "code": "", "port": self.hub_port}, "peer": None})
        self.b = self.start("b", [
            {"url": SPOTIFY + "?si=2", "name": "Road Trip", "count": 1,
             "tracks": [{"t": "Song One", "a": "Band"}]},
            {"url": "u-focus", "name": "Focus", "count": 0, "tracks": []}])

    def tearDown(self):
        for p in self.procs:
            p.kill()
            p.wait(timeout=10)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def start(self, name, links, sync_cfg=None):
        lib = os.path.join(self.tmp, name)
        state = os.path.join(lib, "webstate")
        os.makedirs(state)
        with open(os.path.join(state, "links.json"), "w") as fh:
            json.dump(links, fh)
        if sync_cfg is not None:
            with open(os.path.join(state, "sync-config.json"), "w") as fh:
                json.dump(sync_cfg, fh)
        port = free_port()
        env = dict(os.environ, KOTASSIUM_LIB=lib, KOTASSIUM_SYNC_HOST="127.0.0.1")
        env.pop("KOTASSIUM_PASSWORD", None)
        log_path = os.path.join(self.tmp, name + ".log")
        with open(log_path, "w") as log:
            proc = subprocess.Popen(
                [sys.executable, os.path.join(ROOT, "serve_web.py"),
                 "--host", "127.0.0.1", "--port", str(port)],
                env=env, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT)
        self.procs.append(proc)

        def healthy():
            if proc.poll() is not None:
                raise AssertionError("server %s exited:\n%s" % (name, open(log_path).read()))
            status, _ = api(port, "GET", "/api/health")
            return status == 200, port
        return wait_until(healthy, what="server %s health" % name)

    def status(self, port):
        return api(port, "GET", "/api/sync")[1]

    def playlists(self, port):
        """ident -> (name, sorted track titles), read through the public API."""
        _, body = api(port, "GET", "/api/links")
        out = {}
        for link in body["links"]:
            _, pl = api(port, "GET", "/api/links/get?url=" + urllib.parse.quote(link["url"]))
            out[playlist_sync.ident(link["url"])] = (
                pl["name"], sorted(t["t"] for t in pl["tracks"]))
        return out

    def url_of(self, port, ident):
        _, body = api(port, "GET", "/api/links")
        return next(l["url"] for l in body["links"]
                    if playlist_sync.ident(l["url"]) == ident)

    def pair(self):
        _, hub = api(self.a, "POST", "/api/sync/hub", {"on": True})
        code = hub["hub"]["code"]
        status, joined = api(self.b, "POST", "/api/sync/peer", {
            "addr": "http://127.0.0.1:%d/" % self.hub_port, "code": code})
        self.assertEqual(status, 200)
        self.assertNotIn("error", joined, joined)
        return code

    def test_status_reports_hub_and_peer(self):
        status = self.status(self.a)
        self.assertEqual(status["hub"]["on"], False)
        self.assertEqual(status["hub"]["code"], "")
        self.assertIsNone(status["peer"])
        self.assertIsInstance(status["rev"], int)
        _, hub = api(self.a, "POST", "/api/sync/hub", {"on": True})
        self.assertRegex(hub["hub"]["code"], CODE_SHAPE)
        self.assertEqual(hub["hub"]["port"], self.hub_port)
        self.assertIsInstance(hub["hub"]["addrs"], list)
        self.assertIsNone(hub["hub"]["error"])

    def test_wrong_code_saves_nothing_and_right_code_pairs(self):
        _, hub = api(self.a, "POST", "/api/sync/hub", {"on": True})
        addr = "127.0.0.1:%d" % self.hub_port
        _, bad = api(self.b, "POST", "/api/sync/peer", {"addr": addr, "code": "AAAA-AAAA-AAAA"})
        self.assertIn("wrong pairing code", bad["error"])
        self.assertIsNone(self.status(self.b)["peer"])

        _, good = api(self.b, "POST", "/api/sync/peer", {"addr": addr, "code": hub["hub"]["code"]})
        self.assertNotIn("error", good)
        self.assertEqual(good["peer"]["addr"], addr)
        self.assertIsNone(good["peer"]["error"])

        self.assertEqual(self.playlists(self.a), self.playlists(self.b))
        merged = self.playlists(self.a)
        self.assertEqual(set(merged), {"spotify:playlist:ABC", "u-focus"})
        self.assertEqual(merged["spotify:playlist:ABC"], ("Road Trip", ["Song One"]))
        self.assertEqual(merged["u-focus"], ("Focus", []))

    def test_track_and_playlist_changes_propagate(self):
        self.pair()
        ident = "spotify:playlist:ABC"
        url_a = self.url_of(self.a, ident)
        rev_b = self.status(self.b)["rev"]

        status, added = api(self.a, "POST", "/api/links/track", {
            "url": url_a, "op": "add", "track": {"t": "New Song", "a": "Artist", "ms": 5000}})
        self.assertEqual(status, 200)
        self.assertEqual(added, {"ok": True, "count": 2, "contains": True})
        api(self.b, "POST", "/api/sync/now")
        url_b = self.url_of(self.b, ident)
        wait_until(lambda: (self.playlists(self.b)[ident][1] == ["New Song", "Song One"], None),
                   what="New Song on B")
        self.assertGreater(self.status(self.b)["rev"], rev_b)

        rev_a = self.status(self.a)["rev"]
        status, removed = api(self.b, "POST", "/api/links/track", {
            "url": url_b, "op": "remove", "track": {"t": "Song One", "a": "Band"}})
        self.assertEqual(removed, {"ok": True, "count": 1, "contains": False})
        api(self.b, "POST", "/api/sync/now")
        wait_until(lambda: (self.playlists(self.a)[ident][1] == ["New Song"], None),
                   what="Song One removed on A")
        self.assertGreater(self.status(self.a)["rev"], rev_a)

        rev_a = self.status(self.a)["rev"]
        status, _ = api(self.a, "POST", "/api/links/drop?url=" + urllib.parse.quote(url_a))
        self.assertEqual(status, 200)
        self.assertGreater(self.status(self.a)["rev"], rev_a)
        api(self.b, "POST", "/api/sync/now")
        wait_until(lambda: (ident not in self.playlists(self.b), None),
                   what="dropped playlist gone on B")
        self.assertNotIn(ident, self.playlists(self.a))

    def test_concurrent_edits_both_survive(self):
        self.pair()
        ident = "spotify:playlist:ABC"
        api(self.a, "POST", "/api/links/track", {
            "url": self.url_of(self.a, ident), "op": "add",
            "track": {"t": "Xray", "a": "X", "ms": 1}})
        api(self.b, "POST", "/api/links/track", {
            "url": self.url_of(self.b, ident), "op": "add",
            "track": {"t": "Yankee", "a": "Y", "ms": 1}})
        api(self.b, "POST", "/api/sync/now")
        for port in (self.a, self.b):
            wait_until(lambda port=port: (
                sorted(self.playlists(port)[ident][1]) == ["Song One", "Xray", "Yankee"], None),
                what="both edits on %d" % port)

    def test_new_code_revokes_the_old_one(self):
        code = self.pair()
        _, hub = api(self.a, "POST", "/api/sync/hub", {"on": True, "new_code": True})
        self.assertNotEqual(hub["hub"]["code"], code)
        api(self.b, "POST", "/api/sync/now")
        error = wait_until(lambda: (
            bool(self.status(self.b)["peer"]["error"]), self.status(self.b)["peer"]["error"]),
            what="revoked-code error on B")
        self.assertIn("wrong pairing code", error)


if __name__ == "__main__":
    unittest.main()
