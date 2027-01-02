"""Is this download the same recording as Spotify's 30s preview?

ffmpeg turns both files into a small log-frequency spectrogram; each frame
becomes 32 bits (does the energy step between neighbouring bands grow or
shrink), and the preview is slid along the full track to find the lowest share
of differing bits. Measured on real uploads: the same recording scores
0.13-0.35, while a live take, a cover or another song scores 0.48-0.5.
"""
import math
import re
import subprocess
import tempfile
import urllib.request
from array import array
from itertools import accumulate
from operator import add, gt, mul, sub

THRESHOLD = 0.40
FPS = 20
BANDS = 33
MIN_BYTES = 5 * FPS * 4
# A release can run a little faster or slower than every upload of it. At 1.2%
# off the same recording scores 0.48 like a stranger; put right, 0.38. Other
# songs stay above 0.47 at all of these speeds.
SPEEDS = tuple(1 + k * 0.004 for k in (1, -1, 2, -2, 3, -3, 4, -4, 5, -5))
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")


def _get(url, limit=4 << 20):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=10) as r:
        return r.read(limit)


def spotify_preview(sid):
    """The preview mp3 for a Spotify track id, or None if it has none.
    Spotify's API stopped handing these out; its public embed page has them."""
    if not re.fullmatch(r"[A-Za-z0-9]+", sid or ""):
        return None
    page = _get("https://open.spotify.com/embed/track/" + sid).decode("utf-8", "replace")
    m = re.search(r'"audioPreview":\{"url":"(https://p\.scdn\.co/[^"]+)"', page)
    return _get(m.group(1)) if m else None


def fingerprint(ffmpeg, path, run, speed=1):
    """4 bytes per frame; b"" if ffmpeg cannot do it. `run(cmd, timeout,
    **popen_args)` returns the exit code. `speed` plays the file faster or
    slower first, pitch included."""
    width = BANDS * 2 + 2
    vf = ("showcqt=s=%dx2:fps=%d:bar_h=0:axis_h=0:sono_h=2:basefreq=200:"
          "endfreq=4000:count=1:csp=bt709,format=gray" % (width, FPS))
    if speed != 1:
        vf = "aresample=44100,asetrate=%d,aresample=11025,%s" % (round(44100 * speed), vf)
    with tempfile.TemporaryFile() as out:
        code = run([ffmpeg, "-v", "error", "-nostdin", "-i", path, "-vn", "-t", "10800",
                    "-ac", "1", "-ar", "11025", "-lavfi", vf, "-f", "rawvideo", "-"],
                   180, stdout=out, stderr=subprocess.DEVNULL)
        if code:
            return b""
        out.seek(0)
        raw = out.read()
    # Work on whole columns with C-level map(): a Python loop per frame took
    # longer than ffmpeg itself.
    row = width * 2
    raw = raw[:len(raw) // row * row]
    col = [list(map(add, raw[2 * k::row], raw[2 * k + 1::row])) for k in range(BANDS)]
    n = len(col[0]) - 2
    if n < 1:
        return b""
    digits = bytearray(n * 32)
    for k in range(BANDS - 1):
        step = list(map(sub, col[k], col[k + 1]))
        digits[k::32] = bytes(map(gt, step[2:], step))
    digits = digits.translate(bytes([48, 49]) + bytes(254))
    return int(digits, 2).to_bytes(n * 4, "big")


def align(clip, full):
    """(share of differing bits, offset in seconds) at the best alignment.
    0 is the same audio, ~0.5 unrelated."""
    extra = (len(full) - len(clip)) // 4
    if not clip or extra < 0:
        return 1.0, 0.0
    a, size = int.from_bytes(clip, "big"), len(clip)
    bits, at = min((bin(int.from_bytes(full[4 * o:4 * o + size], "big") ^ a).count("1"), o)
                   for o in range(extra + 1))
    return bits / (8.0 * size), at / float(FPS)


def distance(clip, full):
    return align(clip, full)[0]


RATE = 1000         # Hz; the waveform check needs only the low end
WINDOW = 2          # seconds
SLACK = 0.12        # the fingerprint aligns to 1/20 s; search this far around it


def samples(ffmpeg, path, run, start=0.0, secs=None):
    """Mono 16-bit samples at RATE, or an empty array."""
    cut = ["-ss", "%.3f" % start] if start > 0 else []
    if secs:
        cut += ["-t", "%.3f" % secs]
    with tempfile.TemporaryFile() as out:
        code = run([ffmpeg, "-v", "error", "-nostdin", "-i", path, "-vn"] + cut +
                   ["-ac", "1", "-ar", str(RATE), "-f", "s16le", "-"],
                   60, stdout=out, stderr=subprocess.DEVNULL)
        out.seek(0)
        raw = b"" if code else out.read()
    a = array("h")
    a.frombytes(raw[:len(raw) // 2 * 2])
    return a


def same_mix(clip, full, lead):
    """Median waveform correlation of short windows, 0 to 1. `full` starts
    `lead` seconds before the point where the clip does. About 0.9 is the
    identical mix; another take, mix or language falls far below, even when its
    fingerprint passes. Windows are short so a small speed drift is forgiven."""
    n, slack, got = WINDOW * RATE, int(SLACK * RATE), []
    energy = [0]
    energy.extend(accumulate(map(mul, full, full)))
    for w in range(0, len(clip) - n + 1, 2 * n):
        a = clip[w:w + n]
        ea = sum(map(mul, a, a))
        base = w + int(lead * RATE)
        if ea < n * 100:        # silence says nothing
            continue
        best = 0.0
        for o in range(max(0, base - slack), min(len(full) - n, base + slack) + 1):
            dot = sum(map(mul, a, full[o:o + n]))
            if dot > 0:
                best = max(best, dot / math.sqrt(ea * (energy[o + n] - energy[o])))
        got.append(best)
    return sorted(got)[len(got) // 2] if len(got) >= 3 else None


ENV_STEP = 2   # seconds between loudness readings; the page has the same number


def loudness(ffmpeg, path, run):
    """(lufs, env): perceived loudness of the whole song (EBU R128 integrated,
    in LUFS; louder is closer to 0) and of the 3s around every ENV_STEP seconds.
    (None, []) if ffmpeg cannot tell. The first 10 minutes are enough."""
    with tempfile.TemporaryFile() as err, tempfile.TemporaryFile() as out:
        code = run([ffmpeg, "-hide_banner", "-nostats", "-nostdin", "-i", path, "-vn",
                    "-t", "600", "-af", "ebur128=framelog=quiet:metadata=1,"
                    "ametadata=print:key=lavfi.r128.S:file=-", "-f", "null", "-"],
                   120, stdout=out, stderr=err)
        err.seek(0)
        found = re.findall(rb"^\s+I:\s+(-?[\d.]+) LUFS", err.read(), re.M)
        out.seek(0)
        short = [float(x) for x in re.findall(rb"lavfi\.r128\.S=(-?[\d.]+)", out.read())]
    # ebur128 reports -70 for silence
    if code or not found or float(found[-1]) <= -60:
        return None, []
    # 10 readings a second, each covering the 3s before it: read 1.5s ahead
    last = len(short) - 1
    return float(found[-1]), [round(short[min(last, max(29, k + 15))], 1)
                              for k in range(0, len(short), 10 * ENV_STEP)] if last >= 29 else []
