#!/usr/bin/env python3
"""Run the real upload picker over a list of songs and show what it chose.

    venv/bin/python tools/pick_check.py songs.txt out.json --lib /some/scratch

songs.txt has one song per line: a Spotify track link/id, or "title | artist".
Each result also gets evidence the picker does not use: the file's real length
and the distance to Deezer's preview, usually cut from another part of the song.
Keep --workers at 2: YouTube refuses addresses that ask faster.
"""
import argparse
import concurrent.futures as cf
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.parse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

def lookup(line):
    import spotify_get as g
    m = re.search(r"(?:track[/:])?([A-Za-z0-9]{22})(?:\?|$)", line)
    if m:
        t = g.resolve("https://open.spotify.com/track/" + m.group(1))[1][0]
        t["sid"] = m.group(1)
    else:
        title, _, artist = line.partition("|")
        t = g.spotify_search(g.TokenProvider(None), "%s %s" % (title.strip(), artist.strip()), 1)[0]
        t["sid"] = t["uri"].rpartition(":")[2]
    return {"t": t["title"], "a": t["artist"], "album": t["album"],
            "ms": int(round(t["dur"] * 1000)), "sid": t["sid"], "explicit": t.get("explicit")}


def deezer(s, tr):
    """Fingerprint of Deezer's preview of the same title/artist/length."""
    import audiomatch
    q = 'artist:"%s" track:"%s"' % (tr["a"].split(",")[0], tr["t"])
    try:
        d = json.loads(audiomatch._get("https://api.deezer.com/search?q=" + urllib.parse.quote(q)))
        for h in d.get("data", []):
            if h.get("preview") and abs(h["duration"] - tr["ms"] / 1000) <= 2:
                with tempfile.NamedTemporaryFile(suffix=".mp3") as f:
                    f.write(audiomatch._get(h["preview"]))
                    f.flush()
                    return audiomatch.fingerprint(s.FFMPEG, f.name, s.run_proc)
    except Exception:
        pass
    return b""


def evidence(s, r):
    import audiomatch
    tr, pick = r["track"], r.get("pick")
    if not pick:
        return r
    path = os.path.join(s.LIB, pick["file"])
    p = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of",
                        "csv=p=0", path], capture_output=True, text=True)
    r["file_secs"] = round(float(p.stdout.strip() or 0), 1)
    r["want_secs"] = round(tr["ms"] / 1000, 1)
    r["spotify_check"] = s.verify_upload(pick["id"], tr)
    ref = deezer(s, tr)
    r["deezer_distance"] = (round(audiomatch.distance(ref, audiomatch.fingerprint(
        s.FFMPEG, path, s.run_proc)), 3) if ref else None)
    r["picked"] = dict(pick["upload"], id=pick["id"])
    return r


def run(s, tr, rank_only):
    r, t0 = {"track": tr}, time.time()

    def fetch(vid):
        for n in range(3):
            try:
                return s.ytdl(vid)
            except Exception as e:
                if n == 2 or not s._PASSING_MARKS.search(str(e)):
                    raise
                time.sleep(2 * (n + 1))
    try:
        r["cands"], r["twin"], r["partial"] = s.song_candidates(tr)
        if not rank_only:
            r["pick"] = s.pick_song(tr, fetch)
    except Exception as e:
        r["error"] = str(e)[:200]
    r["secs"] = round(time.time() - t0)
    return r if rank_only else evidence(s, r)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("songs")
    ap.add_argument("out")
    ap.add_argument("--lib", required=True)
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--rank-only", action="store_true", help="show the top candidates, download nothing")
    a = ap.parse_args()
    os.makedirs(os.path.join(a.lib, "webstate"), exist_ok=True)
    os.environ["KOTASSIUM_LIB"] = os.path.abspath(a.lib)
    import functools
    import audiomatch
    import serve_web as s
    audiomatch.fingerprint = functools.lru_cache(maxsize=64)(audiomatch.fingerprint)
    lines = [x.strip() for x in open(a.songs, encoding="utf-8") if x.strip() and x[0] != "#"]
    tracks, results = [], []
    with cf.ThreadPoolExecutor(4) as ex:
        for line, fut in [(x, ex.submit(lookup, x)) for x in lines]:
            try:
                tracks.append(dict(fut.result(), asked=line))
            except Exception as e:
                print("LOOKUP FAILED %s: %s" % (line, e))
    s.song_info = lambda tr: dict(tr)     # the lookup above is exact
    with cf.ThreadPoolExecutor(a.workers) as ex:
        for f in cf.as_completed([ex.submit(run, s, t, a.rank_only) for t in tracks]):
            r = f.result()
            results.append(r)
            t, c, k = r["track"], r.get("picked") or {}, r.get("spotify_check") or {}
            flags = [n for n, on in (("CATALOGUE-DOWN", r.get("partial")),
                                     ("NOT-SURE", r.get("pick") and not r["pick"]["sure"]),
                                     ("ERROR " + r.get("error", ""), r.get("error"))) if on]
            print("%s - %s [%ss] -> %s | %s | %s [%ss] spotify=%s mix=%s deezer=%s %s" % (
                t["a"][:30], t["t"][:50], t["ms"] / 1000, c.get("id"), (c.get("title") or "")[:70],
                (c.get("artist") or "")[:25], r.get("file_secs"), k.get("distance"), k.get("mix"),
                r.get("deezer_distance"), " ".join(flags)), flush=True)
            if a.rank_only:
                for c in r.get("cands", [])[:3]:
                    print("   %6.2f %s %s | %s | %s [%ss]%s" % (
                        c["score"], c["id"], c["title"][:60], c["artist"][:25], c.get("album"),
                        c["dur"], " E" if c.get("explicit") else ""))
            json.dump(results, open(a.out, "w"), indent=1, ensure_ascii=False)
    s.stop_children()


if __name__ == "__main__":
    main()
