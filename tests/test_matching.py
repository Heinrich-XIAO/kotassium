"""matching.py decides which upload a Spotify track plays; audiomatch.py checks
the audio. Candidates below are real search results. No network."""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import audiomatch
import matching

FFMPEG = shutil.which("ffmpeg")


def vid(i, title, artist, dur):
    return {"source": "youtube", "id": i, "title": title, "artist": artist, "dur": dur}


def song(i, title, artist, album, dur, explicit=False):
    return dict(vid(i, title, artist, dur), kind="song", album=album, explicit=explicit)


class RankTests(unittest.TestCase):
    def top(self, track, rows):
        return matching.rank(rows, track)[0]["id"]

    def test_soundtrack_beats_singalong_covers_and_countryballs(self):
        rows = [vid("sing", "Animaniacs SING-ALONG | Wakko\u2019s America | WB Kids", "WB Kids", 161),
                vid("chan", "Animaniacs Songs - Wakko\u2019s America", "The Animaniacs Channel", 135),
                vid("ball", "Wakko's America Multi-Language (Countryballs)", "ItzSerpi", 119),
                vid("ost", "Animaniacs Official Soundtrack | Wakko's America | WaterTower", "WaterTower Music", 115)]
        self.assertEqual(self.top({"t": "Wakko's America", "a": "Animaniacs", "ms": 114760}, rows), "ost")

    def test_music_box_is_another_track(self):
        rows = [vid("box", "013. Home (Music Box) (UNDERTALE Soundtrack) - Toby Fox", "Toby Fox", 128),
                vid("home", "012. Home (UNDERTALE Soundtrack) - Toby Fox", "Toby Fox", 128)]
        t = {"t": "Home", "a": "Toby Fox", "album": "UNDERTALE Soundtrack", "ms": 123000}
        self.assertEqual(self.top(t, rows), "home")
        self.assertEqual(self.top(dict(t, t="Home (Music Box)"), rows), "box")

    def test_clean_and_explicit_are_told_apart(self):
        rows = [song("dirty", "HUMBLE.", "Kendrick Lamar", "DAMN.", 177, True),
                song("clean", "HUMBLE.", "Kendrick Lamar", "DAMN.", 177)]
        t = {"t": "HUMBLE.", "a": "Kendrick Lamar", "album": "DAMN.", "ms": 177000}
        self.assertEqual(self.top(dict(t, explicit=False), rows), "clean")
        self.assertEqual(self.top(dict(t, explicit=True), rows), "dirty")
        self.assertTrue(matching.has_twin(rows, dict(t, explicit=False)))

    def test_album_picks_the_right_concert(self):
        rows = [song("other", "Hysteria (Live)", "Def Leppard", "Hysteria (Super Deluxe)", 421),
                song("mirror", "Hysteria (Live)", "Def Leppard", "Mirror Ball \u2013 Live & More", 381)]
        self.assertEqual(self.top({"t": "Hysteria - Live", "a": "Def Leppard",
                                   "album": "Mirror Ball - Live & More", "ms": 380900}, rows), "mirror")

    def test_requested_variant_is_kept(self):
        rows = [vid("orig", "Montagem Celestial Esperanza", "DJZRX", 95),
                vid("fast", "Montagem Celestial Esperanza (Sped Up)", "DJZRX", 72)]
        self.assertEqual(self.top({"t": "Montagem Celestial Esperanza - Speed Up", "a": "DJZRX", "ms": 72000}, rows), "fast")

    def test_mono_mix_is_not_the_stereo_one(self):
        album = "Pet Sounds (Original Mono & Stereo Mix)"
        rows = [song("mono", "God Only Knows (Mono)", "The Beach Boys", album, 174),
                song("stereo", "God Only Knows", "The Beach Boys", album, 175)]
        self.assertEqual(self.top({"t": "God Only Knows", "a": "The Beach Boys", "album": album, "ms": 174900}, rows), "stereo")

    def test_only_the_identical_mix_at_full_length_ends_the_search(self):
        c, t = dict(song("a", "x", "y", "z", 218), score=12), {"ms": 218000}

        def solid(**kw):
            return matching.judge(c, dict({"match": True, "distance": 0.2, "secs": 218, "mix": 0.95}, **kw), t, False)[1]
        self.assertTrue(solid())
        self.assertFalse(solid(secs=264), "46 extra seconds")
        self.assertFalse(solid(mix=0.79), "same performance, another mix")
        self.assertFalse(solid(match=False, mix=None))


@unittest.skipUnless(FFMPEG, "ffmpeg not installed")
class FingerprintTests(unittest.TestCase):
    def test_same_recording_matches_and_another_does_not(self):
        def run_cmd(cmd, timeout, **kw):
            return subprocess.run(cmd, timeout=timeout, **kw).returncode

        with tempfile.TemporaryDirectory() as d:
            def make(name, *args):
                out = os.path.join(d, name)
                subprocess.run([FFMPEG, "-v", "error", *args, out], check=True)
                return out

            def noise(seed):
                return ("-f", "lavfi", "-i", "anoisesrc=d=40:c=pink:r=44100:seed=%d" % seed)

            full = make("full.mp3", *noise(1), "-b:a", "128k")
            other = make("other.mp3", *noise(2), "-b:a", "128k")
            clip = make("clip.mp3", "-ss", "12.34", "-t", "15", "-i", full, "-b:a", "96k")
            slow = make("slow.mp3", "-i", clip, "-af", "asetrate=%d,aresample=44100" % round(44100 / 1.012))
            def wave(p, start=0.0, secs=None):
                return audiomatch.samples(FFMPEG, p, run_cmd, start, secs)
            same = audiomatch.same_mix(wave(clip), wave(full, 11.34, 18), 1.0)
            wrong = audiomatch.same_mix(wave(clip), wave(other, 11.34, 18), 1.0)
            fp = {p: audiomatch.fingerprint(FFMPEG, p, run_cmd) for p in (full, other, clip, slow)}
            # Spotify's "Classical VIP" runs 1.2% slower than every upload
            fixed = audiomatch.fingerprint(FFMPEG, slow, run_cmd, 1.012)
        self.assertIn(1.012, audiomatch.SPEEDS)
        self.assertGreater(audiomatch.distance(fp[slow], fp[full]), audiomatch.THRESHOLD)
        self.assertLess(audiomatch.distance(fixed, fp[full]), audiomatch.THRESHOLD)
        self.assertGreater(audiomatch.distance(fixed, fp[other]), audiomatch.THRESHOLD + 0.04)
        self.assertGreater(same, matching.SAME_MIX)
        self.assertLess(wrong, 0.5)
        self.assertGreater(len(fp[clip]), audiomatch.MIN_BYTES)
        self.assertLess(audiomatch.distance(fp[clip], fp[full]), audiomatch.THRESHOLD)
        self.assertGreater(audiomatch.distance(fp[clip], fp[other]), audiomatch.THRESHOLD + 0.04)


if __name__ == "__main__":
    unittest.main()
