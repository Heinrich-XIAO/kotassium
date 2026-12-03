import json
import os
import re
import shutil
import subprocess
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_JSX = os.path.join(ROOT, "web", "app.jsx")


def _extract_helpers():
    with open(APP_JSX, encoding="utf-8") as fh:
        src = fh.read()
    m = re.search(
        r"(const normSearch = [\s\S]+?const filterPlaylist = [\s\S]+?\n\};)",
        src,
    )
    if not m:
        raise AssertionError("normSearch / filterPlaylist not found in web/app.jsx")
    return m.group(1)


@unittest.skipUnless(shutil.which("node"), "node is required to run JS helper tests")
class PlaylistSearchTests(unittest.TestCase):
    def _run_filter(self, tracks, query):
        code = (
            _extract_helpers()
            + "\nconst indexed = indexPlaylist("
            + json.dumps(tracks)
            + ");\n"
            + "const res = filterPlaylist(indexed, "
            + json.dumps(query)
            + ").map((x) => ({ index: x.index, t: x.track.t }));\n"
            + "console.log(JSON.stringify(res));\n"
        )
        out = subprocess.check_output(["node", "-e", code], text=True)
        return json.loads(out)

    def test_matching_and_original_indices(self):
        tracks = [
            {"t": "Around the World", "a": "Daft Punk", "album": "Homework"},
            {"t": "Don’t Stop Me Now", "a": "Queen", "album": "Jazz"},
            {"t": "Café del Mar", "a": "Energy 52", "album": "Ibiza"},
            {"t": "Back in Black", "a": "AC/DC", "album": "Back in Black"},
            {"t": "Jóga", "a": "Björk", "album": "Homogenic"},
            {"t": "Straße", "a": "Kraftwerk", "album": "Autobahn"},
            {"t": "Łódź", "a": "Øresund", "album": "Æon"},
        ]

        # Empty / whitespace returns all with original indices
        self.assertEqual(len(self._run_filter(tracks, "")), len(tracks))
        self.assertEqual(len(self._run_filter(tracks, "   \t ")), len(tracks))

        # Multi-token across title + artist + album
        self.assertEqual(
            self._run_filter(tracks, "homework daft"),
            [{"index": 0, "t": "Around the World"}],
        )

        # Curly apostrophe & punctuation stripping
        self.assertEqual(
            self._run_filter(tracks, "dont queen"),
            [{"index": 1, "t": "Don’t Stop Me Now"}],
        )
        self.assertEqual(
            self._run_filter(tracks, "don't"),
            [{"index": 1, "t": "Don’t Stop Me Now"}],
        )
        self.assertEqual(
            self._run_filter(tracks, "ac dc"),
            [{"index": 3, "t": "Back in Black"}],
        )

        # Diacritics & special letters
        self.assertEqual(
            self._run_filter(tracks, "cafe"),
            [{"index": 2, "t": "Café del Mar"}],
        )
        self.assertEqual(
            self._run_filter(tracks, "joga bjork"),
            [{"index": 4, "t": "Jóga"}],
        )
        self.assertEqual(
            self._run_filter(tracks, "strasse"),
            [{"index": 5, "t": "Straße"}],
        )
        self.assertEqual(
            self._run_filter(tracks, "lodz oresund aeon"),
            [{"index": 6, "t": "Łódź"}],
        )

        # No match
        self.assertEqual(self._run_filter(tracks, "nonexistent xyz"), [])


if __name__ == "__main__":
    unittest.main()
