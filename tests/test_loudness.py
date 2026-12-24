"""Songs play at an even loudness: audiomatch.loudness measures a file, the
server remembers it, and levelGain in the page turns it into a volume."""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import audiomatch
import serve_web

FFMPEG = shutil.which("ffmpeg")
NODE = shutil.which("node")


def app():
    with open(os.path.join(ROOT, "web", "app.jsx"), encoding="utf-8") as f:
        return f.read()


@unittest.skipUnless(FFMPEG, "ffmpeg not installed")
class MeasureTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        for name, value in (("LIB", self.tmp), ("FFMPEG", FFMPEG),
                            ("LOUDNESS", os.path.join(self.tmp, "loudness.json"))):
            self.addCleanup(setattr, serve_web, name, getattr(serve_web, name))
            setattr(serve_web, name, value)
        srv = serve_web.make_server("127.0.0.1", 0)
        self.port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

    def tone(self, name, secs, af):
        f = os.path.join(self.tmp, name + ".mp3")
        subprocess.run([FFMPEG, "-v", "error", "-f", "lavfi", "-i", "sine=d=%d" % secs,
                        "-af", af, f], check=True)
        return f

    def get(self, tid):
        with urllib.request.urlopen("http://127.0.0.1:%d/api/loudness?id=%s" % (self.port, tid), timeout=30) as r:
            return json.load(r)

    def test_measured_once(self):
        self.tone("loud", 5, "volume=0dB")
        self.tone("quiet", 5, "volume=-10dB")
        calls, measure = [], audiomatch.loudness
        self.addCleanup(setattr, audiomatch, "loudness", measure)
        audiomatch.loudness = lambda *a: calls.append(a) or measure(*a)
        loud, quiet, again = self.get("loud"), self.get("quiet"), self.get("loud")
        self.assertAlmostEqual(loud["lufs"] - quiet["lufs"], 10, delta=0.5)
        self.assertEqual(loud, again)
        self.assertEqual(len(calls), 2)

    def test_env_follows_the_song(self):
        self.tone("two", 20, "volume='if(lt(t,10),0.1,1)':eval=frame")
        env = self.get("two")["env"]
        self.assertAlmostEqual(len(env), 10, delta=1)
        self.assertAlmostEqual(env[8] - env[2], 20, delta=1)

    def test_unknown(self):
        with open(os.path.join(self.tmp, "junk.mp3"), "wb") as f:
            f.write(b"not audio")
        for tid in ("junk", "missing"):
            self.assertEqual(self.get(tid), {"lufs": None, "env": []})


@unittest.skipUnless(NODE, "node not installed")
class GainTests(unittest.TestCase):
    def db(self, loud, *times):
        src = app()
        code = src[src.index("const TARGET_LUFS"):src.index("const loudnessCache")]
        out = subprocess.run([NODE, "-e", code + "console.log(JSON.stringify(%s.map(t=>"
                              "+(20*Math.log10(levelGain(%s,t))).toFixed(2))))" % (list(times), json.dumps(loud))],
                             capture_output=True, text=True, check=True, timeout=30)
        return json.loads(out.stdout)

    def test_songs_reach_the_target(self):
        self.assertEqual(self.db({"lufs": -8, "env": []}, 0, 50), [-6, -6])
        self.assertEqual(self.db({"lufs": -20, "env": []}, 0), [6])
        self.assertEqual(self.db(None, 0), [0])

    def test_passages_move_partway(self):
        # 10 dB quiet, on level, 4 dB loud, near silence; past the end: no ride
        loud = {"lufs": -14, "env": [-24, -14, -10, -80]}
        self.assertEqual(self.db(loud, 0, 1, 2, 4, 6, 99), [3, 1.5, 0, -1.4, 3, 0])

    def test_page_and_server_agree_on_the_step(self):
        self.assertEqual(int(re.search(r"ENV_STEP = (\d+)", app()).group(1)), audiomatch.ENV_STEP)


if __name__ == "__main__":
    unittest.main()
