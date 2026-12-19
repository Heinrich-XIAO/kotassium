"""The Deezer lane plays a track's 30s preview. Its CDN URL is signed and
expires, so /api/play must resolve it from the track id, never reuse the URL a
playlist row saved when it was added. Nothing here touches the network."""
import http.client
import http.server
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import serve_web

MP3 = b"ID3fake-mp3-bytes"


class _Cdn(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        ok = self.path == "/fresh.mp3"
        self.send_response(200 if ok else 403)
        self.end_headers()
        self.wfile.write(MP3 if ok else b"expired")

    def log_message(self, *a):
        pass


class DeezerPlayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cdn = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Cdn)
        threading.Thread(target=cls.cdn.serve_forever, daemon=True).start()
        cls.srv = serve_web.make_server("127.0.0.1", 0)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        for s in (cls.srv, cls.cdn):
            s.shutdown()
            s.server_close()

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.saved = (serve_web.LIB, serve_web.follow)
        serve_web.LIB = self.tmp
        self.lookups = []

    def tearDown(self):
        serve_web.LIB, serve_web.follow = self.saved
        shutil.rmtree(self.tmp, ignore_errors=True)

    def api(self, answer):
        def follow(url):
            self.lookups.append(url)
            return 200, json.dumps(answer)
        serve_web.follow = follow

    def fetch(self, path):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("GET", path)
        r = c.getresponse()
        out = r.status, dict(r.getheaders()), r.read()
        c.close()
        return out

    def test_expired_saved_url_is_ignored(self):
        cdn = "http://127.0.0.1:%d" % self.cdn.server_address[1]
        self.api({"id": 830175152, "preview": cdn + "/fresh.mp3"})
        code, hdr, _ = self.fetch("/api/play?src=deezer&id=830175152&preview="
                                  + cdn + "/expired.mp3")
        self.assertEqual(code, 302)
        self.assertEqual(hdr.get("Location"), "/lib/830175152.mp3")
        self.assertEqual(self.lookups, ["https://api.deezer.com/track/830175152"])
        with open(os.path.join(self.tmp, "830175152.mp3"), "rb") as fh:
            self.assertEqual(fh.read(), MP3)

    def test_cached_preview_skips_the_lookup(self):
        with open(os.path.join(self.tmp, "5.mp3"), "wb") as fh:
            fh.write(MP3)
        self.api({})
        code, hdr, _ = self.fetch("/api/play?src=deezer&id=5")
        self.assertEqual(code, 302)
        self.assertEqual(self.lookups, [])

    def test_failure_explains_itself_and_leaves_no_file(self):
        self.api({"error": {"message": "no data"}})
        code, _, data = self.fetch("/api/play?src=deezer&id=7")
        self.assertEqual(code, 502)
        self.assertIn(b"no data", data)
        cdn = "http://127.0.0.1:%d" % self.cdn.server_address[1]
        self.api({"preview": cdn + "/gone.mp3"})
        code, _, _ = self.fetch("/api/play?src=deezer&id=7")
        self.assertEqual(code, 502)
        self.assertEqual(os.listdir(self.tmp), [])

    def test_id_must_be_numeric(self):
        code, _, _ = self.fetch("/api/play?src=deezer&id=../x")
        self.assertEqual(code, 502)


if __name__ == "__main__":
    unittest.main()
