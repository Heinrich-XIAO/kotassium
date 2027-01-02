"""YouTube search results and saved tracks carry video thumbnails as covers."""
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import serve_web


def _fake_response(body):
    data = body.encode("utf-8") if isinstance(body, str) else body

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            self.close()

    return Resp(data)


class YouTubeCoverTests(unittest.TestCase):
    def test_yt_thumb_picks_widest_and_normalizes_scheme(self):
        v = {
            "thumbnail": {
                "thumbnails": [
                    {"url": "https://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg", "width": 360, "height": 202},
                    {"url": "//i.ytimg.com/vi/dQw4w9WgXcQ/hq720.jpg?sqp=abc", "width": 720, "height": 404},
                ]
            }
        }
        self.assertEqual(
            serve_web._yt_thumb(v, "dQw4w9WgXcQ"),
            "https://i.ytimg.com/vi/dQw4w9WgXcQ/hq720.jpg?sqp=abc",
        )

    def test_yt_thumb_falls_back_to_16x9_mqdefault(self):
        self.assertEqual(
            serve_web._yt_thumb({}, "dQw4w9WgXcQ"),
            "https://i.ytimg.com/vi/dQw4w9WgXcQ/mqdefault.jpg",
        )
        self.assertEqual(serve_web._yt_thumb({}, "ng-12345"), "")
        self.assertEqual(serve_web._yt_thumb({}, ""), "")

    def test_yt_search_returns_video_thumbnail_as_cover(self):
        payload = {
            "contents": {
                "videoRenderer": {
                    "videoId": "abcDEF123_-",
                    "title": {"runs": [{"text": "Two Days Into Belgium (FULL SONG)"}]},
                    "ownerText": {"runs": [{"text": "Polandball Official"}]},
                    "lengthText": {"simpleText": "2:14"},
                    "thumbnail": {
                        "thumbnails": [
                            {"url": "https://i.ytimg.com/vi/abcDEF123_-/hqdefault.jpg", "width": 360, "height": 202},
                            {"url": "https://i.ytimg.com/vi/abcDEF123_-/hq720.jpg", "width": 720, "height": 404},
                        ]
                    },
                }
            }
        }
        html = f"<script>var ytInitialData = {json.dumps(payload)};</script>"
        with mock.patch("urllib.request.urlopen", return_value=_fake_response(html)):
            res = serve_web.yt_search("Two Days Into Belgium")
        self.assertEqual(len(res["results"]), 1)
        row = res["results"][0]
        self.assertEqual(row["id"], "abcDEF123_-")
        self.assertEqual(row["cover"], "https://i.ytimg.com/vi/abcDEF123_-/hq720.jpg")

    def test_ytm_search_returns_thumbnail_as_cover(self):
        payload = {
            "contents": {
                "musicResponsiveListItemRenderer": {
                    "playlistItemData": {"videoId": "xyz12345678"},
                    "flexColumns": [
                        {"musicResponsiveListItemFlexColumnRenderer": {"text": {"runs": [{"text": "Track"}]}}},
                        {"musicResponsiveListItemFlexColumnRenderer": {"text": {"runs": [{"text": "Artist \u2022 Album \u2022 3:05"}]}}},
                    ],
                    "thumbnail": {
                        "musicThumbnailRenderer": {
                            "thumbnail": {
                                "thumbnails": [
                                    {"url": "https://lh3.googleusercontent.com/small", "width": 60, "height": 60},
                                    {"url": "https://lh3.googleusercontent.com/large", "width": 226, "height": 226},
                                ]
                            }
                        }
                    },
                }
            }
        }
        with mock.patch.object(serve_web, "_ytm_pause", 0), \
             mock.patch("urllib.request.urlopen", return_value=_fake_response(json.dumps(payload))):
            res = serve_web.ytm_search("Artist Track")
        self.assertEqual(len(res["results"]), 1)
        self.assertEqual(res["results"][0]["cover"], "https://lh3.googleusercontent.com/large")

    def test_links_get_backfills_youtube_cover_from_trackids(self):
        with tempfile.TemporaryDirectory() as tmp:
            links_file = os.path.join(tmp, "links.json")
            sync_file = os.path.join(tmp, "sync.json")
            trackids_file = os.path.join(tmp, "trackids.json")
            covers_json = os.path.join(tmp, "covers.json")
            cover_dir = os.path.join(tmp, "covers")
            os.makedirs(cover_dir, exist_ok=True)
            url = "https://open.spotify.com/playlist/test"
            with open(links_file, "w") as f:
                json.dump([{
                    "url": url,
                    "name": "Mix",
                    "count": 3,
                    "tracks": [
                        {"t": "Two Days Into Belgium (FULL SONG)", "a": "Polandball Official", "ms": 134000, "cover": ""},
                        {"t": "Has Art", "a": "Band", "ms": 200000, "cover": "https://i.scdn.co/image/keep"},
                        {"t": "NG Song", "a": "Author", "ms": 100000, "cover": ""},
                    ],
                }], f)
            with open(trackids_file, "w") as f:
                json.dump({
                    "Two Days Into Belgium (FULL SONG)|Polandball Official": "abcDEF123_-",
                    "Has Art|Band": "zzzzzzzzzzz",
                    "NG Song|Author": "ng-99999",
                }, f)

            with mock.patch.object(serve_web, "LINKS", links_file), \
                 mock.patch.object(serve_web, "TRACKIDS", trackids_file), \
                 mock.patch.object(serve_web, "COVERS_JSON", covers_json), \
                 mock.patch.object(serve_web, "COVER_DIR", cover_dir), \
                 mock.patch.dict(serve_web._covers_cache, {"key": None, "map": {}, "files": {}}):
                status, _, body, _, _ = serve_web.handle(
                    "/api/links/get", f"url={url}", {}
                )
            self.assertEqual(status, 200)
            tracks = json.loads(body)["tracks"]
            self.assertEqual(tracks[0]["cover"], "https://i.ytimg.com/vi/abcDEF123_-/mqdefault.jpg")
            self.assertEqual(tracks[1]["cover"], "https://i.scdn.co/image/keep")
            self.assertEqual(tracks[2]["cover"], "")


if __name__ == "__main__":
    unittest.main()
