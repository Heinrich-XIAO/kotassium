#!/usr/bin/env python3
"""serve_web.py - Kotassium as a plain website for fast iteration."""
import argparse, base64, gzip, hashlib, hmac, html, http.cookiejar, http.cookies, ipaddress, json, math, os, re, shutil, signal, socket, subprocess, sys, tempfile, threading, time, urllib.error, urllib.parse, urllib.request, zlib

import audiomatch
import concurrent.futures
import matching
import playlist_sync
import updater
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

def _base_dir():
    """Project root. Inside a py2app bundle __file__ lives several levels down
    (Contents/Resources/lib/python3.x), so walk up until web/index.html is
    found. KOTASSIUM_BASE wins: on Android the page is unpacked into app
    storage, so __file__ (inside the APK) says nothing about where it is."""
    env = os.environ.get("KOTASSIUM_BASE")
    if env:
        return os.path.abspath(env)
    here = os.path.dirname(os.path.abspath(__file__))
    cand = here
    for _ in range(6):
        if os.path.isfile(os.path.join(cand, "web", "index.html")):
            return cand
        cand = os.path.dirname(cand)
    return here


BASE = _base_dir()
HOME = os.path.expanduser("~")
LIB = os.path.expanduser(os.environ.get("KOTASSIUM_LIB", "~/Music/Kotassium"))
if LIB.startswith("~"):
    # Android has no home directory in the Unix sense. The shell always passes
    # KOTASSIUM_LIB, but never create a directory literally called "~".
    LIB = os.path.join(tempfile.gettempdir(), "Kotassium")
STATE = os.path.join(LIB, "webstate")
os.makedirs(LIB, exist_ok=True)
os.makedirs(STATE, exist_ok=True)
COVER_DIR = os.path.join(STATE, "covers")
os.makedirs(COVER_DIR, exist_ok=True)
COVERS_JSON = os.path.join(STATE, "covers.json")
# Every radio the app plays, in the same store tools/radiolab crawls into.
RADIO_DB = os.path.join(STATE, "radio.db")
PORT = 8421
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36"

# --------------------------------------------------------------- audio files
# Desktop downloads are converted to mp3 by ffmpeg. Android has no ffmpeg, so
# it keeps whatever yt-dlp fetched (usually m4a). The library, the /lib/ route
# and the player all work off the extension rather than assuming mp3.
AUDIO_EXTS = (".mp3", ".m4a", ".webm", ".opus", ".ogg", ".aac", ".flac")
AUDIO_TYPES = {".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".webm": "audio/webm",
               ".opus": "audio/ogg", ".ogg": "audio/ogg", ".aac": "audio/aac",
               ".flac": "audio/flac"}

def audio_ext(path):
    return os.path.splitext(path)[1].lower()

def track_path(tid):
    """The file for a track id in any supported format, or None."""
    for ext in AUDIO_EXTS:
        p = os.path.join(LIB, tid + ext)
        if os.path.exists(p):
            return p
    return None

def track_name(path):
    """Track id for a library file, or None for previews and stray files."""
    base = os.path.basename(path)
    if base.startswith(".") or "_preview." in base:
        return None
    if audio_ext(base) not in AUDIO_EXTS:
        return None
    return os.path.splitext(base)[0]

def cache_files():
    """Every downloaded track and preview clip in the library folder.

    Dot-files are yt-dlp downloads still in flight; webstate/ is not audio."""
    out = []
    for f in os.listdir(LIB):
        if not f.startswith(".") and audio_ext(f) in AUDIO_EXTS:
            p = os.path.join(LIB, f)
            if os.path.isfile(p):
                out.append(p)
    return out

def cache_stats():
    files = cache_files()
    return {"tracks": sum(1 for p in files if track_name(p)),
            "bytes": sum(os.path.getsize(p) for p in files),
            "matches": len(read_trackids())}

def cache_clear(keep=()):
    """Delete the downloaded audio and forget which video each song was
    matched to, so the next play picks it again with today's rank_videos.
    Keeping the pairings brought a wrong match (a fan cover saved by an older
    picker) straight back after a clear. Playlists and covers stay.
    `keep` names track ids to spare (the one playing right now)."""
    keep = {str(k) for k in keep or ()}
    write_trackids({k: v for k, v in read_trackids().items() if v in keep})
    for p in cache_files():
        tid = os.path.splitext(os.path.basename(p))[0].split("_preview", 1)[0]
        if tid in keep:
            continue
        try:
            os.remove(p)
        except OSError:
            pass
    return cache_stats()

# ------------------------------------------------------------------ auth
# Off by default (the desktop app is loopback-only). Set KOTASSIUM_PASSWORD
# when the server is exposed through a tunnel: the public URL then needs a
# cookie from /login, and every API/audio route is closed without one.
PASSWORD = os.environ.get("KOTASSIUM_PASSWORD", "")
AUTH = bool(PASSWORD)
PUBLIC_PATHS = ("/login", "/api/health", "/manifest.webmanifest", "/sw.js",
                "/icons/")

def _session_token():
    """HMAC of the password and a salt kept next to the library state, so
    sessions survive restarts but die when the password changes."""
    if not AUTH:
        return ""
    salt_file = os.path.join(STATE, "auth.salt")
    try:
        with open(salt_file, "rb") as f:
            salt = f.read()
    except Exception:
        salt = os.urandom(16)
        fd = os.open(salt_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(salt)
    key = hashlib.sha256(b"kotassium:" + PASSWORD.encode() + b":" + salt).digest()
    return hmac.new(key, b"session-v1", hashlib.sha256).hexdigest()

SESSION = _session_token()

_fails = {}
_fail_lock = threading.Lock()

def login_blocked(ip):
    now = time.time()
    with _fail_lock:
        n, until = _fails.get(ip, (0, 0))
    return n >= 5 and now < until

def login_note(ip, ok):
    with _fail_lock:
        if ok:
            _fails.pop(ip, None)
            return
        n, until = _fails.get(ip, (0, 0))
        now = time.time()
        if now >= until:
            n = 0
        _fails[ip] = (n + 1, now + 60)


EXTRA_BIN = ["/opt/homebrew/bin", "/usr/local/bin", os.path.expanduser("~/.local/bin")]

def which(name):
    """shutil.which, plus the places a GUI-launched app's PATH usually misses."""
    found = shutil.which(name)
    if found:
        return found
    for d in EXTRA_BIN:
        p = os.path.join(d, name)
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return None

def find_ytdlp():
    """Locate a usable yt-dlp: explicit env, bundled copy, project venv, PATH,
    then the module."""
    env = os.environ.get("KOTASSIUM_YTDLP")
    if env and env != "inproc":
        return [env]
    # Inside Kotassium.app yt-dlp ships next to the web assets as the unpacked
    # yt_dlp_macos.zip build. The one-file yt-dlp_macos unpacks itself into a
    # fresh temp dir on every run, and macOS scans those new libraries each
    # time: 16s before every download even began. A plain file is still
    # accepted for a source checkout that drops one there.
    for rel in (("bin", "yt-dlp", "yt-dlp_macos"), ("bin", "yt-dlp"), ("yt-dlp",)):
        p = os.path.join(BASE, *rel)
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return [p]
    local = os.path.join(BASE, "venv", "bin", "yt-dlp")
    if os.path.exists(local):
        return [local]
    exe = which("yt-dlp")
    if exe:
        return [exe]
    try:
        # Locate the module without importing it: a full import costs ~50MB of
        # RSS at startup just to answer "can this install download?".
        import importlib.util
        if importlib.util.find_spec("yt_dlp") is not None:
            return [sys.executable, "-m", "yt_dlp"]
    except Exception:
        pass
    return None

YTDLP = find_ytdlp()
FFMPEG = which("ffmpeg")
# Android (Chaquopy) embeds CPython but cannot exec a yt-dlp binary, and has no
# ffmpeg. There the download runs in this process and keeps yt-dlp's own
# container. Desktops keep the subprocess + mp3 conversion path.
YTDLP_INPROC = (os.environ.get("KOTASSIUM_YTDLP") == "inproc"
                or (YTDLP is None and hasattr(sys, "getandroidapilevel")))
# m4a first: Android keeps the container as-is, and an HTTPS filtering proxy
# that inspects media can verify MP4 audio but answers 403 to yt-dlp's
# default WebM/Opus pick.
# The YouTube client that answers quickest. yt-dlp's own choice also asks one
# that needs a JavaScript puzzle solved, 6s per song; that is the second try.
YT_FAST = "visionos"
_visitor = [""]     # the anonymous visitor id of the newest search page

def yt_lanes():
    """yt-dlp's YouTube options to try in turn; None is its own choice. The
    first skips the video's web page (half of a start), which YouTube only
    lets a caller with a visitor id do."""
    plain = {"player_client": [YT_FAST]}
    quick = dict(plain, player_skip=["webpage", "configs", "initial_data"],
                 skip=["hls", "dash"], visitor_data=[_visitor[0]])
    return ([quick] if _visitor[0] else []) + [plain, plain, None]

YT_AUDIO_FORMAT = "bestaudio[ext=m4a]/bestaudio/best"
LINKS = os.path.join(STATE, "links.json")
TRACKIDS = os.path.join(STATE, "trackids.json")
SKIPS = os.path.join(STATE, "skips.json")
# A skip stops counting after this long: tastes drift back too.
SKIP_TTL = 90 * 86400
_lock = threading.RLock()

_procs = set()
_procs_lock = threading.Lock()

def _kill_proc(p):
    try:
        if os.name == "posix":
            os.killpg(os.getpgid(p.pid), signal.SIGKILL)
        else:
            p.kill()
    except Exception:
        try:
            p.kill()
        except Exception:
            pass

def run_proc(cmd, timeout, **kw):
    """Run a child process, tracking it so a window close can kill it."""
    if os.name == "posix":
        kw.setdefault("start_new_session", True)
    p = subprocess.Popen(cmd, **kw)
    with _procs_lock:
        _procs.add(p)
    try:
        return p.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_proc(p)
        raise
    finally:
        with _procs_lock:
            _procs.discard(p)

def stop_children():
    with _procs_lock:
        procs = list(_procs)
    for p in procs:
        _kill_proc(p)
        try:
            p.wait(timeout=2)
        except Exception:
            pass
        with _procs_lock:
            _procs.discard(p)

_jobs = {}
_jobs_lock = threading.Lock()
_job_seq = 0

# Optional hook, called with True when a download job starts and with False
# once none are left running. The Android shell holds a wake lock across a
# download through it; on every other platform it stays None.
JOB_HOOK = None

def jobs_active():
    """True while any download job is queued or running.

    The Android shell polls this to hold a wake lock: the downloads run in
    the same process, so Android freezes them with the screen off unless
    something keeps the CPU awake.
    """
    with _jobs_lock:
        return any(j["status"] in ("queued", "running") for j in _jobs.values())

def _job_hook_fire():
    if JOB_HOOK:
        try:
            JOB_HOOK(jobs_active())
        except Exception:
            pass

def job_new(label):
    global _job_seq
    now = time.time()
    with _jobs_lock:
        _job_seq += 1
        jid = str(_job_seq)
        _jobs[jid] = {"id": jid, "label": label, "status": "queued", "pct": 0.0,
                      "file": None, "error": None, "ts": now}
        for k in [k for k, v in _jobs.items() if now - v["ts"] > 3600]:
            _jobs.pop(k, None)
    return jid

def job_update(jid, **kw):
    with _jobs_lock:
        j = _jobs.get(jid)
        if j:
            j.update(kw)
            j["ts"] = time.time()

def job_get(jid):
    with _jobs_lock:
        j = _jobs.get(jid)
        return dict(j) if j else None

def job_running(label):
    with _jobs_lock:
        for j in _jobs.values():
            if j["label"] == label and j["status"] in ("queued", "running"):
                return j["id"]
    return None

def job_start_ytdl(vid):
    vid = re.sub(r"[^A-Za-z0-9_-]", "", vid or "")
    if not vid:
        raise RuntimeError("bad id")
    existing = job_running(vid)
    if existing:
        return existing
    jid = job_new(vid)
    _job_hook_fire()

    def work():
        try:
            job_update(jid, status="running")
            f = ytdl(vid, lambda p: job_update(jid, pct=round(p, 1)))
            job_update(jid, status="done", pct=100.0, file=f)
        except Exception as e:
            stream_update(vid, failed=True)
            job_update(jid, status="error", error=str(e)[:200])
        finally:
            _job_hook_fire()

    threading.Thread(target=work, daemon=True).start()
    return jid

# ------------------------------------------------------------------ streaming
# A song plays while it downloads. yt-dlp writes the upload's own container to
# .yt_<id>.<ext>; /api/stream hands those bytes out as they arrive, under the
# full size YouTube announced, so the page can seek and knows the length. The
# mp3 for the library is made from that file afterwards. A player keeps asking
# for byte ranges of the file it started with, so the raw file outlives the
# conversion and goes once nobody has read it for STREAM_KEEP seconds.
STREAM_KEEP = 1800
STREAM_STALL = 60      # seconds without a new byte before a reader gives up
_streams = {}          # id -> {path, total, complete, failed, used}
_streams_lock = threading.Lock()

def stream_update(vid, **kw):
    with _streams_lock:
        if "path" in kw:
            _streams.setdefault(vid, {"path": "", "total": 0, "complete": False,
                                      "failed": False, "used": time.time()})
        if vid in _streams:
            _streams[vid].update(kw)

def stream_get(vid):
    with _streams_lock:
        e = _streams.get(vid)
        return dict(e) if e else None

def stream_note(vid, tmpfile, got, total):
    """Called while yt-dlp downloads. Without an exact size there is nothing
    to promise the player, so the song waits for the whole file instead."""
    if os.path.isabs(tmpfile or "") and got and total and ".mp4" not in tmpfile[-10:]:    # the last report says "NA"
        path = tmpfile[:-len(".part")] if tmpfile.endswith(".part") else tmpfile
        stream_update(vid, path=path, total=int(total), failed=False)

def stream_open(e):
    for p in (e["path"] + ".part", e["path"]):     # yt-dlp renames when done
        try:
            return open(p, "rb")
        except FileNotFoundError:
            pass
    return None

def stream_retire(vid):
    """Delete the raw file once it has been left alone for a while."""
    e = stream_get(vid)
    if not e:
        return
    left = e["used"] + STREAM_KEEP - time.time()
    if left <= 0:
        with _streams_lock:
            _streams.pop(vid, None)
        try:
            os.remove(e["path"])
        except OSError:
            pass
        return
    t = threading.Timer(left + 1, stream_retire, [vid])
    t.daemon = True
    t.start()

def sweep_raw():
    """Raw files a closed server never got to delete. Another server may share
    the library, so only ones nobody can still be using."""
    for f in os.listdir(LIB):
        if f.startswith((".yt_", ".conv_")):
            p = os.path.join(LIB, f)
            try:
                if time.time() - os.path.getmtime(p) > 86400:
                    os.remove(p)
            except OSError:
                pass

def byte_range(header, size):
    """(start, end) inclusive, or None when it lies outside the file."""
    m = re.match(r"bytes=(\d*)-(\d*)$", (header or "").strip())
    if not m or not (m.group(1) or m.group(2)):
        return 0, size - 1
    if not m.group(1):
        return max(0, size - int(m.group(2))), size - 1
    start, end = int(m.group(1)), min(int(m.group(2) or size - 1), size - 1)
    return (start, end) if start <= end else None

# Apple's player hears YouTube's DASH m4a as crackle (_remux_dash), so Macs and
# iPhones get the same download as HLS. The file opens with an index (sidx) of
# its ~10s fragments, so the whole playlist is known at once: the length is
# right from the start and a jump ahead only waits for that fragment. Each one
# is sent as plain ADTS frames, which needs no ffmpeg and no re-encoding.
def mp4_boxes(b, pos=0, end=None):
    """(type, body start, box end) of each box in b[pos:end]."""
    end = len(b) if end is None else end
    while pos + 8 <= end:
        size = int.from_bytes(b[pos:pos + 4], "big")
        if size < 8:
            return
        yield b[pos + 4:pos + 8], pos + 8, pos + size
        pos += size

def dash_index(head):
    """{"adts": (object type, rate index, channels), "scale": ticks per second,
    "parts": [(offset, size, seconds)]} from the first bytes of a DASH AAC file. None: they do not reach
    the end of the index yet. {}: not such a file."""
    asc = None
    for kind, a, z in mp4_boxes(head):
        if z > len(head) and kind in (b"ftyp", b"moov", b"sidx"):
            return None
        if kind == b"moov":
            i = head.find(b"esds", a, z)
            # DecoderSpecificInfo: tag 5, a length of 1 to 4 bytes, the config
            m = i > 0 and re.search(rb"\x05(?:\x80{0,3})[\x02-\x20](..)", head[i + 8 + 20:z], re.S)
            if m:
                v = int.from_bytes(m.group(1), "big")
                asc = (v >> 11, v >> 7 & 15, v >> 3 & 15)
        elif kind == b"sidx":
            wide = 8 if head[a] else 4
            scale = int.from_bytes(head[a + 8:a + 12], "big")
            first = int.from_bytes(head[a + 12 + wide:a + 12 + 2 * wide], "big")
            p = a + 12 + 2 * wide + 4
            count, at, parts = int.from_bytes(head[p - 2:p], "big"), z + first, []
            for n in range(count):
                size, dur = (int.from_bytes(head[p + o:p + o + 4], "big") for o in (0, 4))
                if size >> 31 or not scale:
                    return {}
                parts.append((at, size, dur / scale))
                at, p = at + size, p + 12
            # ADTS has no room for other object types or spelled-out rates
            good = asc and 1 <= asc[0] <= 4 and asc[1] < 13 and 1 <= asc[2] <= 7 and parts
            return {"adts": asc, "scale": scale, "parts": parts} if good else {}
        elif kind in (b"moof", b"mdat"):
            return {}
    return None

def dash_to_adts(frag, adts, scale, seconds):
    """One moof+mdat as the AAC segment HLS wants: an ID3 tag with its start
    time, then every frame behind an ADTS header. The fragment's own clock
    (tfdt) is exact; `seconds`, added up from the index, can be a frame or two
    off and only stands in for it. None when it is not such a fragment."""
    sizes, data = [], 0
    for kind, a, z in mp4_boxes(frag):
        if kind != b"moof":
            continue
        for k, ta, tz in mp4_boxes(frag, a, z):
            for k2, b, _ in mp4_boxes(frag, ta, tz) if k == b"traf" else ():
                if k2 == b"tfdt":
                    wide = 8 if frag[b] else 4
                    seconds = int.from_bytes(frag[b + 4:b + 4 + wide], "big") / scale
                if k2 != b"trun":
                    continue
                flags = int.from_bytes(frag[b + 1:b + 4], "big")
                if sizes or not flags & 1 or not flags & 0x200:
                    return None
                n = int.from_bytes(frag[b + 4:b + 8], "big")
                data = a - 8 + int.from_bytes(frag[b + 8:b + 12], "big")
                p = b + 12 + (4 if flags & 4 else 0)
                step = 4 * bin(flags & 0xF00).count("1")
                p += 4 if flags & 0x100 else 0
                sizes = [int.from_bytes(frag[p + i * step:p + i * step + 4], "big") for i in range(n)]
    if not sizes or data + sum(sizes) > len(frag):
        return None
    kind, rate, ch = adts
    priv = b"com.apple.streaming.transportStreamTimestamp\0" \
        + (round(seconds * 90000) & (1 << 33) - 1).to_bytes(8, "big")
    out = [b"ID3\4\0\0\0\0\0", bytes([len(priv) + 10]), b"PRIV\0\0\0", bytes([len(priv)]), b"\0\0", priv]
    for size in sizes:
        n = size + 7
        out.append(bytes([0xFF, 0xF1, kind - 1 << 6 | rate << 2 | ch >> 2, (ch & 3) << 6 | n >> 11,
                          n >> 3 & 255, (n & 7) << 5 | 31, 0xFC]))
        out.append(frag[data:data + size])
        data += size
    return b"".join(out)

def stream_read(vid, start, size):
    """Bytes of a running download, waiting for them. None: they never came."""
    last, seen = time.time(), -1
    while True:
        e = stream_get(vid)
        fh = stream_open(e) if e else None
        if not fh:
            return None
        with fh:
            have = os.fstat(fh.fileno()).st_size
            if have >= start + size:
                fh.seek(start)
                data = fh.read(size)
                stream_update(vid, used=time.time())
                return data
        if have != seen:
            last, seen = time.time(), have
        if e["complete"] or e["failed"] or time.time() - last > STREAM_STALL:
            return None
        time.sleep(0.05)

def hls_index(vid):
    e = stream_get(vid)
    if not e:
        return {}
    total, known = e.get("hls") or (0, None)
    if total != e["total"]:         # not read yet, or a retry fetched another file
        index, size = None, 256
        while index is None and size <= 1 << 20:
            head = stream_read(vid, 0, min(size, e["total"]))
            if head is None:
                return {}
            index, size = dash_index(head), size + 256
        known = index or {}
        stream_update(vid, hls=(e["total"], known))
    return known

def hls_playlist(vid):
    parts = hls_index(vid).get("parts")
    if not parts:
        return None
    rows = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-PLAYLIST-TYPE:VOD", "#EXT-X-MEDIA-SEQUENCE:0",
            "#EXT-X-TARGETDURATION:%d" % math.ceil(max(p[2] for p in parts))]
    for n, p in enumerate(parts):
        rows += ["#EXTINF:%.6f," % p[2], "%s/%d.aac" % (vid, n)]
    return "\n".join(rows + ["#EXT-X-ENDLIST", ""]).encode()

def hls_segment(vid, n):
    index = hls_index(vid)
    parts = index.get("parts") or []
    if n >= len(parts):
        return None
    frag = stream_read(vid, parts[n][0], parts[n][1])
    return frag and dash_to_adts(frag, index["adts"], index["scale"], sum(p[2] for p in parts[:n]))

LOUDNESS = os.path.join(STATE, "loudness.json")
_loud_slots = threading.Semaphore(2)   # apart from _fp_slots: playback waits for this

def read_loudness():
    try:
        with open(LOUDNESS) as f:
            return json.load(f)
    except Exception:
        return {}

def track_loudness(tid):
    """{"lufs", "env"} of a library track (audiomatch.loudness), measured once
    and remembered; lufs None = unknown."""
    f = track_path(tid)
    if not f or not FFMPEG:
        return {"lufs": None, "env": []}
    name, size = os.path.basename(f), os.path.getsize(f)

    def known():
        e = read_loudness().get(name)
        return e if e and e.get("size") == size and "env" in e else None

    with _loud_slots:
        e = known()
        if not e:
            lufs, env = audiomatch.loudness(FFMPEG, f, run_proc)
            e = {"size": size, "lufs": lufs, "env": env}
            with _lock:
                data = read_loudness()
                data[name] = e
                with open(LOUDNESS + ".tmp", "w") as out:
                    json.dump(data, out)
                os.replace(LOUDNESS + ".tmp", LOUDNESS)
    return {"lufs": e["lufs"], "env": e["env"]}

_now_lock = threading.Lock()
_now = {"t": "", "a": "", "album": "", "cover": "", "ms": 0, "pos": 0,
        "state": "stopped", "notify_track_changes": True, "ts": 0}

def set_now(d):
    with _now_lock:
        for k in ("t", "a", "album", "cover", "ms", "pos", "state", "notify_track_changes"):
            if k in d:
                _now[k] = d[k]
        _now["ts"] = int(time.time())

def get_now():
    with _now_lock:
        return dict(_now)

LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", ""}

# Public names this server answers to when it sits behind a tunnel or
# `tailscale serve` (comma separated, e.g. "fedora-1.tail8e937f.ts.net").
# The guard still rejects every other hostname, so DNS rebinding stays dead.
EXTRA_HOSTS = tuple(h.strip().lower()
                    for h in os.environ.get("KOTASSIUM_HOSTS", "").split(",")
                    if h.strip())
def _hostname(host_header):
    try:
        return (urllib.parse.urlsplit("//" + (host_header or "").strip()).hostname or "").lower()
    except Exception:
        return ""

def host_allowed(host_header):
    """Allow loopback names, IP literals and the configured tunnel names;
    reject every other hostname (DNS rebinding)."""
    h = _hostname(host_header)
    if h in LOCAL_HOSTS or h in EXTRA_HOSTS:
        return True
    try:
        ipaddress.ip_address(h)
        return True
    except ValueError:
        return False

def origin_allowed(origin, host_header):
    """Same-origin only. Requests without an Origin (curl, tests) are allowed."""
    if not origin:
        return True
    try:
        o = urllib.parse.urlsplit(origin)
    except Exception:
        return False
    if o.scheme not in ("http", "https"):
        return False
    return o.netloc.lower() == (host_header or "").lower()

def read_links():
    with _lock:
        try:
            return json.load(open(LINKS))
        except Exception:
            return []

def _write_json(path, data, mode=0o644):
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
    os.replace(tmp, path)

def _read_json(path):
    try:
        with open(path) as fh:
            return json.load(fh)
    except Exception:
        return None

def now_ms():
    return int(time.time() * 1000)

# Playlist state is a CRDT (playlist_sync.py). links.json is only the view of
# it that the rest of the app reads; the deletion and removal stamps live in
# sync.json beside it. Every write goes through mutate().
_sync_rev = 0
_sync_wake = threading.Event()

def _sync_side_path():
    return os.path.join(os.path.dirname(LINKS), "sync.json")

def load_state():
    with _lock:
        return playlist_sync.from_links(read_links(), _read_json(_sync_side_path()))

def store_state(state):
    global _sync_rev
    links, side = playlist_sync.split(state)
    with _lock:
        before = playlist_sync.digest(load_state())
        _write_json(_sync_side_path(), side)
        _write_json(LINKS, links)
        if playlist_sync.digest(state) != before:
            _sync_rev += 1
            _sync_wake.set()

def mutate(fn):
    """Apply fn(state) -> delta (or None) under the lock and store the merge."""
    with _lock:
        s = load_state()
        delta = fn(s)
        if delta is None:
            return s
        m = playlist_sync.merge(s, delta)
        if m != s:
            store_state(m)
        return m

def find_link(url):
    want = playlist_sync.ident(url)
    for e in read_links():
        if playlist_sync.ident(e.get("url") or "") == want:
            return e
    return None


def read_trackids():
    """Durable "title|artist" -> track id map (see /api/trackids).

    The page used to keep this only in localStorage, so clearing web data, a
    second device, or a track whose title/artist changed sent a song that was
    already on disk back through a fresh YouTube search - and the search can
    pick a different video, which downloads a second copy under its id. The
    pairing lives here instead, next to the library it describes.
    """
    with _lock:
        try:
            m = json.load(open(TRACKIDS))
        except Exception:
            return {}
    return m if isinstance(m, dict) else {}


def write_trackids(data):
    with _lock:
        tmp = TRACKIDS + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f, separators=(",", ":"))
        os.replace(tmp, TRACKIDS)


def read_skips():
    """Songs skipped early, "title|artist" -> {"n": times, "at": last epoch s}.

    Smart shuffle keeps these out of its picks and never seeds from them, so a
    song rejected yesterday does not come back today. Kept next to the library
    rather than in localStorage for the same reason as trackids.json.
    """
    with _lock:
        try:
            m = json.load(open(SKIPS))
        except Exception:
            return {}
    return m if isinstance(m, dict) else {}


def note_skip(key, finished, now=None):
    """Record an early skip of `key`, or forget its skips once it was played
    to the end. Expired entries are dropped on every write."""
    now = time.time() if now is None else now
    with _lock:
        m = {k: v for k, v in read_skips().items()
             if isinstance(v, dict) and now - float(v.get("at") or 0) < SKIP_TTL}
        if finished:
            m.pop(key, None)
        else:
            e = m.get(key) or {}
            m[key] = {"n": int(e.get("n") or 0) + 1, "at": int(now)}
        tmp = SKIPS + ".tmp"
        with open(tmp, "w") as f:
            json.dump(m, f, separators=(",", ":"))
        os.replace(tmp, SKIPS)


def library_ids():
    """Ids that have a file in the library right now."""
    try:
        names = os.listdir(LIB)
    except OSError:
        return set()
    return {os.path.splitext(n)[0] for n in names if track_name(n)}

def save_link(url, jr):
    entry = _cover_remote_in(dict(jr))
    entry["tracks"] = [_cover_remote_in(t) for t in entry.get("tracks") or []]
    mutate(lambda s: playlist_sync.op_save(s, url, entry, now_ms()))

def drop_link(url):
    mutate(lambda s: playlist_sync.op_drop(s, url, now_ms()))

def follow(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.status, r.read().decode("utf-8", "replace")

class RateLimited(RuntimeError):
    """YouTube refused us: a 429, or a bot check in place of results."""

_YT_ID = re.compile(r"[A-Za-z0-9_-]{11}")

def _yt_thumb(v, vid=""):
    """Pick the largest thumbnail URL from a YouTube renderer, falling back to
    the 16:9 mqdefault URL (no 4:3 letterbox bars) when only a video id is known."""
    thumbs = [t for t in (((v or {}).get("thumbnail") or {}).get("thumbnails") or [])
              if isinstance(t, dict) and t.get("url")]
    if thumbs:
        thumbs.sort(key=lambda t: int(t.get("width") or 0))
        url = str(thumbs[-1]["url"])
        return "https:" + url if url.startswith("//") else url
    if vid and _YT_ID.fullmatch(str(vid)):
        return "https://i.ytimg.com/vi/%s/mqdefault.jpg" % vid
    return ""

def yt_search(q):
    """Scrape YouTube's public results page for video ids (no API key).

    A refusal raises instead of answering {"results": []}: /api/search records
    it per lane, and the background cache backs off instead of marking every
    song "no source" while YouTube is rate-limiting us."""
    UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
    req = urllib.request.Request(
        "https://www.youtube.com/results?search_query=" + urllib.parse.quote(q) + "&hl=en&gl=US",
        headers={"User-Agent": UA, "Accept-Language": "en"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            html = r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        if e.code == 429:
            raise RateLimited("youtube search: HTTP 429") from None
        raise
    m = re.search(r'"visitorData":"([A-Za-z0-9_%=-]+)"', html)
    if m:
        _visitor[0] = m.group(1)
    m = re.search(r"var ytInitialData = (\{.*?\});</script>", html, re.S)
    if not m:
        raise RateLimited("youtube search: no results page (bot check)")
    try:
        d = json.loads(m.group(1))
        out = []

        def walk(o):
            if isinstance(o, dict):
                v = o.get("videoRenderer")
                if isinstance(v, dict) and v.get("videoId"):
                    title = ""
                    tit = v.get("title") or {}
                    runs = tit.get("runs") or []
                    if runs and isinstance(runs[0], dict):
                        title = runs[0].get("text", "")
                    if not title:
                        title = tit.get("simpleText") or ""
                    if title:
                        dur = 0
                        parts = ((v.get("lengthText") or {}).get("simpleText") or "").split(":")
                        try:
                            if len(parts) == 3: dur = int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
                            elif len(parts) == 2: dur = int(parts[0]) * 60 + int(parts[1])
                        except Exception:
                            dur = 0
                        author = ""
                        orr = (v.get("ownerText") or {}).get("runs") or []
                        if orr and isinstance(orr[0], dict):
                            author = orr[0].get("text", "YouTube")
                        vid = v.get("videoId")
                        out.append({"source": "youtube", "title": title, "artist": author,
                                    "dur": dur, "id": vid, "full": True,
                                    "cover": _yt_thumb(v, vid)})
                for x in o.values():
                    walk(x)
            elif isinstance(o, list):
                for x in o:
                    walk(x)

        walk(d)
        return {"results": out[:12]}
    except Exception:
        return {"results": []}

def dz_search(q):
    try:
        url = "https://api.deezer.com/search?q=" + urllib.parse.quote(q) + "&limit=25"
        _, body = follow(url)
        j = json.loads(body)
        out = []
        for tk in (j.get("data") or []):
            out.append({"source": "deezer", "title": tk.get("title", ""),
                        "artist": tk.get("artist", {}).get("name", ""), "dur": tk.get("duration", 0),
                        "id": str(tk.get("id", "")), "preview": tk.get("preview", ""),
                        "full": False, "cover": tk.get("album", {}).get("cover", "")})
        return {"results": out}
    except Exception:
        return {"results": []}

# ----------------------------------------------------------- soundcloud lane
# api-v2 needs the public client_id that ships inside SoundCloud's own JS
# bundles. It rotates with their app releases, so we scrape it on demand and
# drop the cached copy the moment the API answers 401 - never hardcode one.
_SC_HOME = "https://soundcloud.com/"
_SC_API = "https://api-v2.soundcloud.com"
_SC_CID = re.compile(r'client_id[=:]["\']?([0-9a-zA-Z]{20,60})["\']?')
_SC_ASSET = re.compile(r'src="(https://a-v2\.sndcdn\.com/assets/[^"]+\.js)"')
_sc = {"cid": ""}
_sc_lock = threading.Lock()

def _sc_page(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode("utf-8", "replace")

def _sc_client_id(force=False):
    with _sc_lock:
        if _sc["cid"] and not force:
            return _sc["cid"]
    for src in _SC_ASSET.findall(_sc_page(_SC_HOME))[:12]:
        m = _SC_CID.search(_sc_page(src))
        if m:
            with _sc_lock:
                _sc["cid"] = m.group(1)
            return m.group(1)
    raise RuntimeError("soundcloud client_id not found")

def _sc_json(url, tries=2):
    """GET an api-v2 URL with the client_id attached. A 401/403 means the id
    we scraped has rotated, so re-scrape it once instead of failing the lane."""
    err = None
    for i in range(tries):
        cid = _sc_client_id(force=bool(i))
        sep = "&" if "?" in url else "?"
        req = urllib.request.Request(url + sep + "client_id=" + cid,
                                     headers={"User-Agent": UA,
                                              "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            err = e
            if e.code not in (401, 403):
                raise
    raise RuntimeError("soundcloud HTTP %s" % (getattr(err, "code", "?")))

def sc_search(q):
    """SoundCloud lane. It raises on a transport failure so /api/search can
    record the reason in `errors` - a silent empty list made this lane look
    like "no results" even while the API was refusing us."""
    j = _sc_json(_SC_API + "/search/tracks?limit=25&q=" + urllib.parse.quote(q or ""))
    out = []
    for tk in (j.get("collection") or []):
        if not tk.get("id"):
            continue
        out.append({"source": "soundcloud", "id": "sc-" + str(tk["id"]),
                    "title": tk.get("title") or "",
                    "artist": (tk.get("user") or {}).get("username") or "",
                    "dur": int(tk.get("duration") or 0) // 1000,  # api-v2 counts ms
                    "cover": tk.get("artwork_url") or "",
                    "full": True})
    return {"results": out}

def sc_track(tid):
    mid = re.sub(r"\D", "", tid[3:] if str(tid).startswith("sc-") else str(tid))
    if not mid:
        raise RuntimeError("bad soundcloud id")
    return _sc_json(_SC_API + "/tracks/" + mid)

def sc_media(tid):
    """(url, protocol) for a track. SoundCloud serves most of the catalogue as
    HLS and some as progressive mp3; both resolve through the API to a signed
    URL that must never be cached in the track cache - always resolve anew."""
    tcs = ((sc_track(tid).get("media") or {}).get("transcodings")) or []
    def pick(proto):
        return next((x for x in tcs
                     if (x.get("format") or {}).get("protocol") == proto), None)
    tc = pick("progressive") or pick("hls")
    if not tc:
        raise RuntimeError("soundcloud has no downloadable stream")
    return _sc_json(tc["url"]).get("url") or "", \
           (tc.get("format") or {}).get("protocol") or ""

def _sc_copy(url, out, progress=None):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=60) as r:
        total = int(r.headers.get("Content-Length") or 0)
        got = 0
        while True:
            chunk = r.read(1 << 16)
            if not chunk:
                break
            out.write(chunk)
            got += len(chunk)
            if progress and total:
                progress(min(99.0, got * 100.0 / total))

def _sc_hls(m3u8_url, tmp, progress=None):
    """Assemble an fMP4 playlist into one file: init segment plus every
    fragment, concatenated. The fragments are self-contained fMP4, so this
    needs neither ffmpeg nor yt-dlp - the bytes come out identical to yt-dlp's
    native HLS downloader."""
    req = urllib.request.Request(m3u8_url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        text = r.read().decode("utf-8", "replace")
    init, segs = None, []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#EXT-X-MAP:"):
            m = re.search(r'URI="([^"]+)"', line)
            if m:
                init = m.group(1)
        elif line and not line.startswith("#"):
            segs.append(line)
    if not segs:
        raise RuntimeError("soundcloud playlist has no segments")
    def absu(u):
        return u if u.startswith("http") else urllib.parse.urljoin(m3u8_url, u)
    try:
        with open(tmp, "wb") as out:
            if init:
                _sc_copy(absu(init), out)
            for i, s in enumerate(segs):
                _sc_copy(absu(s), out)
                if progress:
                    progress(min(99.0, (i + 1) * 100.0 / len(segs)))
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise

def sc_fetch(vid, progress=None):
    """Download an `sc-<id>` library entry. SoundCloud hands out HLS (or a
    progressive mp3), never a ready-made file, so this never touches yt-dlp or
    ffmpeg - _take_download names and registers the result like any other
    track, and the page plays .m4a straight from /lib/."""
    if not str(vid).startswith("sc-"):
        raise RuntimeError("bad soundcloud id")
    url, proto = sc_media(vid)
    tmp = os.path.join(LIB, ".yt_" + vid +
                       (".mp3" if proto == "progressive" else ".m4a"))
    try:
        if proto == "progressive":
            with open(tmp, "wb") as out:
                _sc_copy(url, out, progress)
        else:
            _sc_hls(url, tmp, progress)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    name = _take_download(vid, progress)
    if not name:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise RuntimeError("soundcloud download failed")
    return name

def ia_search(q):
    return {"results": []}

# ----------------------------------------------------------- newgrounds lane
# Newgrounds' Audio Portal hands out direct mp3s, but its HTML pages sit
# behind "NG Guard": a 403 carrying a proof-of-work challenge (argon2id in
# practice) whose solution earns a short-lived verification for our address.
# We answer it exactly like the site's own script does. The file itself
# (audio.ngfiles.com, or the official /audio/download/<id>) needs none of that.
NG_ORIGIN = "https://www.newgrounds.com"
_NG_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
_NG_HDRS = {
    "User-Agent": _NG_UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "sec-ch-ua": '"Chromium";v="124", "Google Chrome";v="124", "Not-A.Brand";v="99"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"macOS"',
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
}
_NG_JAR = http.cookiejar.CookieJar()
_NG_OPENER = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(_NG_JAR))
_NG_LOCK = threading.Lock()   # one proof-of-work at a time, not one per thread

def _ng_call(url, data=None, referer=None, accept=None, xhr=False):
    """A single browser-shaped request. Newgrounds gzips whether or not we
    ask for it, and urllib will not decompress that on its own."""
    h = dict(_NG_HDRS)
    if accept:
        h["Accept"] = accept
    if referer:
        h["Referer"] = referer
    if xhr:
        h["X-Requested-With"] = "XMLHttpRequest"
    if data is not None:
        h["Content-Type"] = "application/json"
        data = json.dumps(data).encode()
    req = urllib.request.Request(url, data=data, headers=h)
    try:
        with _NG_OPENER.open(req, timeout=30) as r:
            code, body, hdrs = r.status, r.read(), dict(r.headers)
    except urllib.error.HTTPError as e:
        code, body, hdrs = e.code, e.read(), dict(e.headers)
    if (hdrs.get("Content-Encoding") or "").lower() == "gzip" or body[:2] == b"\x1f\x8b":
        try:
            body = gzip.decompress(body)
        except Exception:
            pass
    return code, body

def _ng_zero_bits(b):
    n = 0
    for x in b:
        if x == 0:
            n += 8
            continue
        n += 8 - x.bit_length()
        break
    return n

def _ng_pow(chal):
    """Solve an NG Guard challenge. sha256 is stdlib; argon2id (what the site
    actually sends) needs argon2-cffi - without it this raises, so the lane
    records the miss instead of taking the other sources down with it."""
    payload = base64.urlsafe_b64decode(chal["payload"] + "=" * (-len(chal["payload"]) % 4))
    bits, algo = int(chal["bits"]), chal.get("algo") or "sha256"
    t0, nonce = time.time(), 0
    if algo == "sha256":
        def digest(n):
            return hashlib.sha256(payload + b":" + str(n).encode()).digest()
    elif algo == "argon2id":
        try:
            from argon2 import Type, low_level
        except Exception:
            raise RuntimeError("newgrounds needs argon2-cffi (venv/bin/pip install argon2-cffi)")
        p = chal.get("params") or {}
        # The challenge carries no salt and a zero-salt solve is what
        # /verify accepts, so Newgrounds hashes from zeros too.
        def digest(n):
            return low_level.hash_secret_raw(
                secret=payload + b":" + str(n).encode(), salt=b"\x00" * 8,
                time_cost=int(p.get("iterations", 1)),
                memory_cost=int(p.get("memorySize", 19456)),
                parallelism=int(p.get("parallelism", 1)),
                hash_len=int(p.get("hashLength", 32)), type=Type.ID, version=0x13)
    else:
        raise RuntimeError("unsupported newgrounds guard: " + str(algo))
    while _ng_zero_bits(digest(nonce)) < bits:
        nonce += 1
        if time.time() - t0 > 60:
            raise RuntimeError("newgrounds guard solve timed out")
    out = {"algo": algo, "bits": chal["bits"], "demo": False, "nonce": str(nonce),
           "payload": chal["payload"], "sig": chal["sig"],
           "solveTimeMs": int((time.time() - t0) * 1000)}
    if algo == "argon2id":
        out["params"] = chal.get("params")
    return out

def _ng_fetch(url, referer=None, accept=None, xhr=False, tries=3):
    """GET a newgrounds.com page, solving NG Guard when it 403s. The
    verification is remembered server-side, so one solve usually covers every
    later request; the lock stops a burst of search threads from each paying
    for their own proof-of-work."""
    code, body = 403, b""
    for attempt in range(tries):
        code, body = _ng_call(url, referer=referer or url, accept=accept, xhr=xhr)
        if code != 403 or attempt == tries - 1:
            return code, body
        with _NG_LOCK:
            # GET, not POST: the endpoint validates action/formNonce on a
            # body and answers a bare {} with 400.
            st, raw = _ng_call(NG_ORIGIN + "/_guard/api/v1/challenge",
                               accept="application/json", referer=url)
            if st != 200:
                continue
            try:
                chal = json.loads(raw)
            except Exception:
                continue
            if not isinstance(chal, dict) or not chal.get("payload"):
                continue
            ver = _ng_pow(chal)   # raises when argon2-cffi is missing
            _ng_call(NG_ORIGIN + "/_guard/api/v1/verify", data=ver,
                     accept="application/json", referer=url, xhr=True)
    return code, body

def _ng_attr(tag, name):
    m = re.search(r'\b' + name + r'="([^"]*)"', tag)
    return html.unescape(m.group(1)) if m else ""

def _ng_cards(page):
    """Result cards from an Audio Portal search: id/title live on the anchor,
    artist/duration/cover in the card around it (the anchor closes before the
    PLAY control, so each window runs to the next listen link)."""
    marks = list(re.finditer(r'<a\s+([^>]*?/audio/listen/(\d+)[^>]*)>', page))
    out = []
    for i, m in enumerate(marks):
        tag = m.group(1)
        if "item-audiosubmission" not in tag:
            continue   # breadcrumb/sidebar link, not a result
        win = page[m.end(): marks[i + 1].start() if i + 1 < len(marks) else m.end() + 4000]
        title = _ng_attr(tag, "title")
        if not title:
            h4 = re.search(r"<h4[^>]*>(.*?)</h4>", win, re.S)
            title = re.sub(r"<[^>]+>", "", h4.group(1)) if h4 else ""
        artist = re.search(r"<span>\s*by\s*<strong>([^<]+)</strong>", win, re.S)
        dur = re.search(r'data-audio-duration="(\d+)"', win)
        cover = re.search(r'src="(https://aicon\.ngfiles\.com/[^"]+)"', win)
        out.append({"id": m.group(2), "title": html.unescape(title).strip(),
                    "artist": html.unescape(artist.group(1)).strip() if artist else "",
                    "dur": int(dur.group(1)) if dur else 0,
                    "cover": cover.group(1) if cover else ""})
    return out

def _ng_search_page(terms):
    # c=3 is the Audio category of newgrounds.com's top search form.
    url = NG_ORIGIN + "/search/conduct/audio?c=3&terms=" + urllib.parse.quote(terms)
    code, body = _ng_fetch(url, referer=NG_ORIGIN + "/audio/")
    if code != 200:
        raise RuntimeError("newgrounds search HTTP %s" % code)
    return body.decode("utf-8", "replace")

def _ng_tokens(s):
    return set(re.findall(r"[a-z0-9]+", (s or "").lower()))

def _ng_norm(s):
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()

_NG_FLUFF = re.compile(r"\b(?:remix|re-?creation|re-?make|cover|tribute|replica|"
                       r"karaoke|instrumental|edit)\b", re.I)

def ng_search(q, t="", a=""):
    """Newgrounds Audio Portal lane.

    The portal ANDs whole terms across a record, so "artist title" often only
    matches remakes that quote the artist in their title while the original
    drops out of the results entirely. Searching the bare title as well, then
    ranking by title/artist coverage (and against remix markers), brings the
    original back to the top. t/a are hints the page already knows.
    """
    q, t, a = (q or "").strip(), (t or "").strip(), (a or "").strip()
    terms = []
    if t:
        terms.append(t)
    if q and q.lower() not in [x.lower() for x in terms]:
        terms.append(q)
    if not terms:
        return {"results": []}
    found = {}
    for i, term in enumerate(terms):
        try:
            cards = _ng_cards(_ng_search_page(term))
        except Exception:
            if not found:
                raise    # nothing to rank: let the lane record the reason
            continue
        for rank, c in enumerate(cards):
            found.setdefault(c["id"], (i, rank, c))
    want = _ng_tokens(t or q) | _ng_tokens(a)
    want_t = _ng_norm(t)

    def key(item):
        i, rank, c = item
        have = _ng_tokens(c["title"]) | _ng_tokens(c["artist"])
        cover = len(want & have) / float(len(want)) if want else 0.0
        ct = _ng_norm(c["title"])
        exact = int(bool(want_t) and (ct == want_t or ct.endswith(" - " + want_t)
                                      or ct.startswith(want_t + " - ")))
        return (exact, cover, -int(bool(_NG_FLUFF.search(c["title"]))), -i, -rank)

    out = []
    for _, _, c in sorted(found.values(), key=key, reverse=True)[:12]:
        out.append({"source": "newgrounds", "id": "ng-" + c["id"],
                    "title": c["title"], "artist": c["artist"], "dur": c["dur"],
                    "cover": c["cover"], "full": True})
    return {"results": out}

# Markers that mean "this is somebody's take on the song", not the song. A
# parody, a lyrics animation or a 1-hour loop of the fight theme can sit within
# a few seconds of the original's length, so length alone cannot tell them
# apart - the title and the channel can.
_YT_TAKE = re.compile(r"\b(?:parody|cover(?:ed)?|remix|nightcore|karaoke|instrumental|"
                      r"8-?bit|chiptune|midi|re-?animated|animation|animated|lyrics?|"
                      r"extended|slowed|speed\s?up|sped\s?up|mashup|live|concert|"
                      r"symphon(?:y|ic)|orchestra(?:l)?|performance|rehearsal|soundcheck|"
                      r"reaction|tutorial|"
                      r"ver|version|mix|re-?edit|"
                      r"remake|re-?creation|replica|tribute|medley|meme|"
                      r"\d+\s?hours?)\b", re.I)

_YT_TOPIC = re.compile(r"\s*-\s*topic$", re.I)

# "(UNDERTALE Soundtrack)", "[Official Music Video]": album and format notes
# that uploaders put in brackets and that say nothing about which recording it
# is. Stripped from the raw title, before `_ng_norm` eats the brackets.
_YT_BRACKETS = re.compile(r"\([^)]*\)|\[[^\]]*\]|\{[^}]*\}")

# Words a title may add without changing what the recording is. Anything else
# it adds - "(From the Basement)", "Grammys rehearsal", "with lyrics" - makes
# it a different take on the song, so the string that is just the track wins.
_YT_PLAIN = set("""official audio video music hd hq 4k 8k lyrics lyric visualizer mv
                   remaster remastered explicit clean full song soundtrack ost
                   original from the a an of and by with feat ft featuring prod
                   excerpt clip""".split())

def _score_video(v, pos, ntitle, nartist, want_t, dur):
    raw_title = v.get("title") or ""
    ct = _ng_norm(raw_title)
    ca = _ng_norm(v.get("artist") or "")
    # Brackets are where uploaders put album metadata, so their words
    # are not evidence of a different take; the markers below still
    # catch "(with lyrics)" and friends. Strip them from the raw title:
    # `_ng_norm` turns "(" into a space, so doing it afterwards matches
    # nothing and every soundtrack upload was paying for "DELTARUNE
    # Chapter 2 Soundtrack" as five extra words.
    words = _ng_norm(_YT_BRACKETS.sub(" ", raw_title)).split()
    core = " ".join(words)
    s = 0.0
    in_core = bool(want_t and any(w in core for w in want_t))
    if want_t and not any(w in ct for w in want_t):
        # Not the song at all: the artist's channel alone must not lift a
        # different track above candidates that name this one.
        s -= 2.5
    elif want_t and not in_core:
        # The requested title only appears inside brackets, e.g.
        # "Mili - Hero (Limbus Company Canto VII Boss Theme)" when searching
        # for "Boss Theme": that is a different song with a parenthetical tag.
        s -= 3.5
    if want_t:
        # Coverage, not substring: "asgore" appears in every candidate here,
        # so what separates them is the rest of the title.
        s += 3.0 * sum(1 for w in want_t if w in ct) / len(want_t)
        if in_core and (ct == ntitle or ct.endswith(" " + ntitle) or ct.startswith(ntitle + " ")):
            s += 1.0        # "077. ASGORE (UNDERTALE Soundtrack)" style uploads
    if nartist and ca:
        # The artist's own channel is the strongest single signal, but a
        # channel that merely mentions the artist ("Kendrick Lamar
        # Spotlight") is a fan page, not the artist.
        if ca == nartist or _YT_TOPIC.sub("", ca).strip() == nartist:
            s += 2.5
        elif ca in nartist:
            s += 1.5        # "toby fox" for a track credited "Toby Fox, X"
        elif nartist in ca:
            s += 1.2
        if _YT_TOPIC.search(v.get("artist") or ""):
            s += 0.4        # "X - Topic": the label's own auto-upload, but not "X"
    for field in (ct, ca):
        if _YT_TAKE.search(field):
            s -= 2.0
            break
    if want_t:
        known = set(want_t) | set(nartist.split()) | _YT_PLAIN
        extra = [w for w in words if w not in known]
        # Two words are how official uploads carry album metadata - "077.",
        # the game's name - so only the third one starts to look like a
        # different take on the song.
        s -= min(2.5, 0.55 * max(0, len(extra) - 2))
        # Words *before* the title mean a longer title, which is how the
        # next song in a soundtrack looks: "Field of Hopes and Dreams" is
        # not "Hopes and Dreams". Album numbers and the artist's name in
        # front of its own title ("077. ...", "Daft Punk - Get Lucky") are
        # not that.
        first = next((i for i, w in enumerate(words) if w in want_t), None)
        if first:
            s -= 0.9 * len([w for w in words[:first]
                            if w not in known and not w.isdigit()])
    d = v.get("dur") or 0
    if dur and d:
        # Graded, not a threshold: a few seconds of slack costs little, a
        # different cut costs the whole 2.2, and it saturates there so the
        # 2.5 for the artist's own channel still outranks it. Saturating at
        # 40% off keeps the penalty proportional to what a tracklist can be
        # wrong by without turning a 2h DJ set into a reason to play it.
        off = abs(d - dur) / float(max(dur, 1))
        s -= 2.2 * min(1.0, off / 0.4)
    s -= 0.03 * pos         # YouTube's own order breaks the ties
    return s

def _names_this_recording(v, ntitle, artist, dur):
    """Whether a fallback-lane candidate carries evidence that it is this
    recording, not just a song whose title shares its words.

    SoundCloud is searched only when YouTube found nothing, and its search
    answers a generic title with anything containing it: "Boss Theme" by
    LouisF (Balatro) came back as "Mili - Hero (Limbus Company Canto VII Boss
    Theme)" and "Ronova Boss Theme" by Muriozz, both within the length
    tolerance. Score cannot tell those from the real thing, so ask for the
    identity directly: one of the credited artists in the uploader or the
    title, or else exactly the track's title (bracket notes aside) at a length
    within the page's own 20% check - "Partyt Är Igång!" on a channel spelled
    "BᛝSSFIGHT" still passes on that."""
    raw = v.get("title") or ""
    hay = " %s %s " % (_ng_norm(raw), _ng_norm(v.get("artist") or ""))
    for name in re.split(r",|&|\bfeat\.?|\bft\.?|\bx\b", artist or "", flags=re.I):
        n = _ng_norm(name)
        if n and " %s " % n in hay:
            return True
    if not ntitle or _ng_norm(_YT_BRACKETS.sub(" ", raw)) != ntitle:
        return False
    d = v.get("dur") or 0
    return not (dur and d) or abs(d - dur) <= max(8, dur * 0.2)

def rank_videos(videos, title, artist="", dur=0, fallback=False):
    """Order candidates for a track whose title/artist/length we know.

    The page used to sort these by |duration - expected| and play the closest,
    which throws away everything YouTube's own ranking and the track know
    about the song: searching ASGORE, where the official upload is the first
    result, played a concert recording or a "VS CHAOS KING" animation because
    one of them ran two seconds nearer the expected length.

    So the evidence is weighed the right way round. Agreement on the title and
    on the channel are what identify the recording; the length then decides
    between candidates that describe it equally well - "HUMBLE." at the
    tracklist's 177s over "Kendrick Lamar - HUMBLE." at 184s, both on the
    artist's channel - and counts against one that is clearly a different cut.
    `dur` is a hint (a tracklist can time a different master) and a length
    alone never picks a candidate the title rejects, so its penalty saturates
    just below the channel bonus: a stranger's exact-length reupload still
    loses to the artist's own upload of a longer master.

    `fallback` is for the SoundCloud lane: it keeps only candidates that
    `_names_this_recording` and that score at least 0.5, and an empty answer
    is better than another song.
    """
    ntitle, nartist = _ng_norm(title), _ng_norm(artist)
    want_t = [w for w in ntitle.split() if len(w) > 1]
    scored = []
    for pos, v in enumerate(videos):
        s = _score_video(v, pos, ntitle, nartist, want_t, dur)
        if fallback and (s < 0.5 or not _names_this_recording(v, ntitle, artist, dur)):
            continue
        scored.append((s, pos, v))
    scored.sort(key=lambda t: (-t[0], t[1]))
    return [v for _, _, v in scored]

# ------------------------------------------------ picking the right upload
_ytm_pause = 0.0        # YouTube Music refused us: leave it alone until then
YTM_COOLDOWN = 600
_searches = {}          # (lane, query) -> (time, rows)
_refs = {}              # Spotify id -> (fingerprint, samples) of its preview
_speed_refs = {}        # Spotify id -> its preview's fingerprint at each audiomatch.SPEEDS
_fp_slots = threading.Semaphore(2)   # decoding is CPU work; leave playback some
TRACKMETA = os.path.join(STATE, "trackmeta.json")   # song -> Spotify id, explicit, ms
MATCHED = os.path.join(STATE, "matched.json")       # song -> id last checked, and how
_refilled = set()
NO_MATCH = "no upload matches this recording"
REFUSED = "youtube is refusing downloads (429), try again later"    # 429: see _RATE_MARKS

def ytm_search(q):
    """Songs from YouTube Music's catalogue: the label's own recordings, with
    album, length and an explicit flag. Playable as ordinary YouTube ids."""
    body = {"context": {"client": {"clientName": "WEB_REMIX", "hl": "en", "gl": "US",
                                   "clientVersion": "1.20250310.01.00"}},
            "query": q, "params": "EgWKAQIIAWoKEAkQBRAKEAMQBA=="}

    def fetch():
        global _ytm_pause
        if time.time() < _ytm_pause:
            raise RateLimited("youtube music: still refused")
        req = urllib.request.Request(
            "https://music.youtube.com/youtubei/v1/search?prettyPrint=false",
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json", "User-Agent": audiomatch.UA,
                     "Origin": "https://music.youtube.com"})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code in (403, 429):
                _ytm_pause = time.time() + YTM_COOLDOWN
                raise RateLimited("youtube music: HTTP %d" % e.code) from None
            raise

    out = []

    def item(v):
        vid = (v.get("playlistItemData") or {}).get("videoId")
        cols = [(c.get("musicResponsiveListItemFlexColumnRenderer") or {}).get("text") or {}
                for c in v.get("flexColumns") or []]
        text = ["".join(r.get("text", "") for r in c.get("runs") or []) for c in cols]
        if not vid or len(text) < 2:
            return
        parts = text[1].split(" \u2022 ")
        dur = 0
        if re.fullmatch(r"\d+(:\d\d)+", parts[-1]):
            for n in parts.pop().split(":"):
                dur = dur * 60 + int(n)
        out.append({"source": "youtube", "kind": "song", "id": vid, "title": text[0],
                    "artist": parts[0].strip(), "album": parts[1] if len(parts) > 1 else "",
                    "dur": dur, "explicit": "MUSIC_EXPLICIT_BADGE" in json.dumps(v.get("badges") or ""),
                    "full": True,
                    "cover": _yt_thumb((v.get("thumbnail") or {}).get("musicThumbnailRenderer"), vid)})

    def walk(o):
        if isinstance(o, dict):
            if "musicResponsiveListItemRenderer" in o:
                item(o["musicResponsiveListItemRenderer"])
            else:
                for x in o.values():
                    walk(x)
        elif isinstance(o, list):
            for x in o:
                walk(x)

    walk(fetch())
    return {"results": out}

# ----------------------------------------------- places other than YouTube
# Asked only when YouTube has no upload that passes the audio check. An id is
# prefix + what the site calls the track; every prefix is long enough that no
# 11-character YouTube id can start with it and be mistaken for one.
ELSEWHERE = {"dailymotion-": "https://www.dailymotion.com/video/%s",
             "bandcamp-": "https://%s.bandcamp.com/track/%s",
             "archiveorg-": "https://archive.org/details/%s"}

def _elsewhere_url(vid):
    """The page yt-dlp downloads `vid` from, or None for any other id."""
    for prefix, url in ELSEWHERE.items():
        if vid.startswith(prefix):
            name = vid[len(prefix):]
            if prefix == "bandcamp-":       # a subdomain holds no underscore
                band, _, slug = name.partition("_")
                return url % (band, slug) if band and slug else None
            return url % name if name else None
    return None

def _get_json(url, body=None):
    req = urllib.request.Request(url, data=json.dumps(body).encode() if body else None,
                                 headers={"User-Agent": UA, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode("utf-8", "replace"))

def _elsewhere_row(prefix, name, title, artist, dur=0, album=""):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,150}", name or ""):
        return []       # the library's file names allow nothing else
    text = lambda v: " ".join(map(str, v)) if isinstance(v, list) else str(v or "")
    return [{"source": "elsewhere", "id": prefix + name, "title": text(title),
             "artist": text(artist), "album": text(album), "dur": int(dur or 0)}]

def dailymotion_search(q):
    j = _get_json("https://api.dailymotion.com/videos?limit=20&fields=id,title,duration,"
                  "owner.screenname&search=" + urllib.parse.quote(q))
    return {"results": [r for v in j.get("list") or [] for r in _elsewhere_row(
        "dailymotion-", v.get("id"), v.get("title"), v.get("owner.screenname"), v.get("duration"))]}

def bandcamp_search(q):
    j = _get_json("https://bandcamp.com/api/bcsearch_public_api/1/autocomplete_elastic",
                  {"search_text": q, "search_filter": "t", "full_page": False, "fan_id": None})
    out = []
    for v in (j.get("auto") or {}).get("results") or []:
        m = re.match(r"https://([\w-]+)\.bandcamp\.com/track/([\w-]+)$", v.get("item_url_path") or "")
        if m:
            out += _elsewhere_row("bandcamp-", "%s_%s" % m.groups(), v.get("name"),
                                  v.get("band_name"), album=v.get("album_name"))
    return {"results": out}

def archive_search(q):
    ask = "title:(%s) AND mediatype:audio" % " ".join(matching.words(q))
    j = _get_json("https://archive.org/advancedsearch.php?fl[]=identifier&fl[]=title&fl[]=creator"
                  "&rows=10&output=json&q=" + urllib.parse.quote(ask))
    return {"results": [r for v in (j.get("response") or {}).get("docs") or [] for r in _elsewhere_row(
        "archiveorg-", v.get("identifier"), v.get("title"), v.get("creator"))]}

def elsewhere_candidates(info):
    """Uploads on other sites. Only the audio check can vouch for them, so
    without ffmpeg or a Spotify id to compare with there is nothing to offer."""
    if not FFMPEG or not info.get("sid"):
        return []
    t, a, album = (info.get(k) or "" for k in ("t", "a", "album"))
    names = [n.strip() for n in a.split(",") if n.strip()] or [""]
    # "Kinderszenen, Op. 15: VII. Traumerei - Live": people name the last part.
    short = re.sub(r"^\s*[IVXLC]+\.\s*", "", re.split(r"\s-\s", t)[0].rpartition(":")[2]).strip() or t
    asks = list(dict.fromkeys("%s %s" % (n, x) for n in dict.fromkeys((names[0], names[-1]))
                              for x in (t, short)))
    rows = []
    for lane, fn in (("dailymotion", dailymotion_search), ("bandcamp", bandcamp_search),
                     ("archive", archive_search)):
        for q in asks:
            try:
                rows += _search_rows(lane, fn, q)
            except Exception:
                break
    want = (info.get("ms") or 0) / 1000.0
    title = matching.words(short)
    return matching.rank([c for c in rows if matching.coverage(title, matching.words(c["title"])) >= 0.5
                          and not (want and c["dur"] and abs(c["dur"] - want) > 15)],
                         info, limit=12)

def _search_rows(lane, fn, q):
    """The same question gets the same answer for an hour: YouTube refuses
    addresses that ask too often."""
    hit = _searches.get((lane, q))
    if hit and time.time() - hit[0] < 3600:
        return hit[1]
    rows = fn(q).get("results") or []
    if rows:
        if len(_searches) > 500:
            _searches.clear()
        _searches[(lane, q)] = (time.time(), rows)
    return rows

def _json_map(path):
    m = _read_json(path)
    return m if isinstance(m, dict) else {}

def _update_map(path, rows):
    with _lock:
        m = _json_map(path)
        m.update(rows)
        _write_json(path, m)

def _meta_key(t, a, album):
    return "|".join((t or "", a or "", album or ""))

def note_track_meta(tracks):
    """Keep what a Spotify resolve knows beyond the playlist row. It lives in a
    side file, not in the row: rows are merged between devices, and an extra
    field would make the same song look different on two versions."""
    rows = {}
    for t in tracks:
        sid = (t.get("uri") or "").rpartition(":")[2]
        if sid:
            rows.setdefault(_meta_key(t["title"], t["artist"], t.get("album")), {
                "sid": sid, "explicit": t.get("explicit"), "ms": int(round(t.get("dur", 0) * 1000))})
    if rows:
        _update_map(TRACKMETA, rows)

def song_info(track):
    """The track with its Spotify id, explicit flag and real length. The page's
    own `ms` cannot be trusted: it is overwritten with the length of whatever
    file was loaded, wrong ones included."""
    import spotify_get
    out = {k: track.get(k) for k in ("t", "a", "album", "ms")}
    key = _meta_key(out["t"], out["a"], out["album"])
    meta = _json_map(TRACKMETA).get(key)
    if not meta:
        want = playlist_sync.track_key(track)
        for e in playlist_sync.materialize(load_state()):
            row = next((r for r in e.get("tracks") or [] if playlist_sync.track_key(r) == want
                        and (r.get("album") or "") == (out["album"] or "")), None)
            if not row:
                continue
            out["ms"] = row.get("ms") or out["ms"]
            url = e.get("url") or ""
            if "spotify" in url and url not in _refilled:
                _refilled.add(url)      # a playlist saved before ids were kept
                try:
                    note_track_meta(spotify_get.resolve(url)[1])
                except Exception as ex:
                    print("[kotassium-web] track ids: %s" % str(ex)[:160], flush=True)
                meta = _json_map(TRACKMETA).get(key)
            break
    if not meta:
        try:
            hit = spotify_get.find_track(out["t"] or "", out["a"] or "", out["album"] or "",
                                         (out["ms"] or 0) / 1000.0)
        except Exception:
            hit = None
        if hit:
            meta = {"sid": hit["uri"].rpartition(":")[2], "explicit": hit.get("explicit"),
                    "ms": int(round(hit["dur"] * 1000))}
            _update_map(TRACKMETA, {key: meta})
    return dict(out, **(meta or {}))

def _preview_ref(sid):
    if sid not in _refs:
        clip, err = None, None
        for n in range(3):
            try:
                clip = audiomatch.spotify_preview(sid)
                break
            except Exception as e:
                err = e
                time.sleep(1 + n)
        else:
            raise err
        ref = (b"", None)
        if clip:
            with tempfile.TemporaryDirectory() as d:
                p = os.path.join(d, "preview.mp3")
                with open(p, "wb") as f:
                    f.write(clip)
                ref = (audiomatch.fingerprint(FFMPEG, p, run_proc),
                       audiomatch.samples(FFMPEG, p, run_proc))
        if len(_refs) > 200:
            _refs.clear()
        _refs[sid] = ref
    return _refs[sid]

def _preview_speeds(sid):
    """The preview's fingerprint at each of audiomatch.SPEEDS. Made only for a
    song whose upload did not match at the normal speed."""
    if sid not in _speed_refs:
        refs, clip = [], audiomatch.spotify_preview(sid)
        if clip:
            with tempfile.TemporaryDirectory() as d:
                p = os.path.join(d, "preview.mp3")
                with open(p, "wb") as f:
                    f.write(clip)
                with _fp_slots:
                    refs = [(s, audiomatch.fingerprint(FFMPEG, p, run_proc, s))
                            for s in audiomatch.SPEEDS]
        if len(_speed_refs) > 200:
            _speed_refs.clear()
        _speed_refs[sid] = refs
    return _speed_refs[sid]

def verify_upload(vid, info):
    """Compare a downloaded file with Spotify's preview of the song. `match`
    None = cannot tell (no preview, or no ffmpeg on Android); `retry` = for a
    reason that will pass. `speed`: it matches once the preview is played that
    much faster; there is no `mix` then, the waveforms cannot line up."""
    f = track_path(vid)
    if not f or not FFMPEG:
        return {"match": None}
    try:
        ref, clip = _preview_ref(info["sid"]) if info.get("sid") else (b"", None)
        with _fp_slots:
            full = audiomatch.fingerprint(FFMPEG, f, run_proc)
    except Exception as e:
        print("[kotassium-web] preview check: %s" % str(e)[:160], flush=True)
        return {"match": None, "retry": True}
    secs = round(len(full) / 4.0 / audiomatch.FPS, 1)
    if min(len(ref), len(full)) < audiomatch.MIN_BYTES:
        return {"match": None, "secs": secs}
    d, at = audiomatch.align(ref, full)
    out = {"match": d < audiomatch.THRESHOLD, "distance": round(d, 3), "secs": secs}
    if out["match"]:
        lead = min(1.0, at)
        with _fp_slots:
            part = audiomatch.samples(FFMPEG, f, run_proc, at - lead, len(clip) / audiomatch.RATE + 2)
        out["mix"] = audiomatch.same_mix(clip, part, lead)
        return out
    try:
        tries = [(audiomatch.distance(r, full), s) for s, r in _preview_speeds(info["sid"])
                 if len(r) >= audiomatch.MIN_BYTES]
    except Exception as e:
        print("[kotassium-web] preview speeds: %s" % str(e)[:160], flush=True)
        return dict(out, retry=True)
    d, speed = min(tries, default=(1.0, 1))
    if d < audiomatch.THRESHOLD:
        out.update(match=True, distance=round(d, 3), speed=round(speed, 3))
    return out

def _first_queries(info):
    t, a, album = info.get("t") or "", info.get("a") or "", info.get("album") or ""
    return (" ".join(("%s %s %s" % (a.split(",")[0], t, album)).split()),
            " ".join((a + " " + t).split()))

def _search_ahead(track):
    """Ask the two questions song_candidates always starts with side by side,
    while song_info is still asking Spotify. Returns a function that waits for
    them; _search_rows keeps the answers, and an error shows up there again."""
    music, video = _first_queries(track)

    def ask(*args):
        try:
            _search_rows(*args)
        except Exception:
            pass
    threads = [threading.Thread(target=ask, args=args, daemon=True)
               for args in (("ytmusic", ytm_search, music), ("youtube", yt_search, video))]
    for th in threads:
        th.start()
    return lambda: [th.join() for th in threads]

def song_candidates(info):
    """(ranked candidates, twin, partial). `partial`: the catalogue refused, so
    the ranking lacks its best evidence. A refusal by YouTube search itself
    raises RateLimited, unless the catalogue already answered."""
    t, a, album = info.get("t") or "", info.get("a") or "", info.get("album") or ""
    first, partial = a.split(",")[0], [False]

    def songs(q):
        if partial[0]:
            return []
        try:
            return _search_rows("ytmusic", ytm_search, " ".join(q.split()))
        except Exception:
            partial[0] = True
            return []

    def videos(q, needed=False):
        try:
            return _search_rows("youtube", yt_search, " ".join(q.split()))
        except Exception:
            if needed:
                raise
            return []

    def sure(rows):
        return any(matching.score(c, info) >= matching.SURE for c in rows)

    music, video = _first_queries(info)
    cat = list(songs(music))
    if not sure(cat):
        cat += songs(first + " " + t)
        if first != a:      # classical, collaborations: the performer is not first
            cat += songs(a + " " + t)
    vids = list(videos(video, needed=not cat))
    if not sure(cat) and album and album != t:
        vids += videos("%s %s %s" % (first, t, album))
    twin = matching.has_twin(cat, info)
    if (twin and not sure(cat)) or (partial[0] and info.get("explicit") is False):
        word = " explicit" if info["explicit"] else " clean"
        vids += videos(a + " " + t + word)
        cat += songs(first + " " + t + word)
    return matching.rank(cat + vids, info), twin, partial[0]

def deeper_candidates(info):
    """A second look when nothing found was the recording: ask by performer and
    by album. A classical row is credited to the composer first, and a label
    may file the track under a compilation."""
    t, a, album = (info.get(k) or "" for k in ("t", "a", "album"))
    names = [n.strip() for n in a.split(",") if n.strip()]
    rows = []
    try:
        for q in ["%s %s %s" % (n, t, album) for n in names[-2:]] + [
                "%s %s" % (names[-1] if names else "", t), "%s %s" % (t, album)]:
            rows += _search_rows("ytmusic", ytm_search, " ".join(q.split()))
    except Exception:
        pass
    try:
        for n in names[1:3]:
            rows += _search_rows("youtube", yt_search, "%s %s" % (n, t))
        rows += _search_rows("youtube", yt_search, "%s %s" % (t, album))
    except Exception:
        pass
    try:        # some recordings are only there; the audio check vets them too
        rows += _search_rows("soundcloud", sc_search, "%s %s" % (names[0] if names else "", t))[:8]
    except Exception:
        pass
    return matching.rank(rows, info, limit=20)

_held = {}      # upload id -> picks using its file right now; under _lock

def _drop_rejects(mine, keep):
    """Delete the uploads a pick downloaded and did not choose. A file another
    pick is using, or that a song is saved under, stays."""
    with _lock:
        saved = set(read_trackids().values())
        for vid in mine:
            _held[vid] = _held.get(vid, 1) - 1
            if _held[vid] > 0 or vid == keep or vid in saved:
                continue
            del _held[vid]
            f = track_path(vid)
            for p in (f, f and os.path.join(LIB, vid + "_preview" + audio_ext(f))):
                try:
                    os.remove(p or "")
                except OSError:
                    pass

def pick_song(track, fetch, stop=(), patience=None, early=None):
    """Choose, download and check an upload. Returns {id, file, sure}; `sure`
    is False when something passing got in the way or nothing matched, so the
    background cache looks again later. An error from `fetch` that matches
    `stop` ends the search instead of settling for a worse upload. With
    `patience`, a doubtful match is accepted after that many seconds. `early`
    hears the id of a near-certain upload before it is downloaded and checked,
    so that it can play meanwhile."""
    mine, keep = set(), None

    def get(c):
        with _lock:
            new = not track_path(c["id"])
            if new or c["id"] in _held:
                mine.add(c["id"])
                _held[c["id"]] = _held.get(c["id"], 0) + 1
        return fetch(c["id"])

    # A second download runs while the first is being checked, but only once
    # the favourite has failed: most songs need just the one.
    ex = concurrent.futures.ThreadPoolExecutor(2)
    try:
        pick = _pick_song(track, lambda c: ex.submit(get, c), stop, patience, early)
        keep = pick["id"]
        with _lock:     # remember_pick saves it a moment from now
            _held[keep] = _held.get(keep, 0) + 1
        return pick
    finally:
        def tidy():     # a spare download may still be running: nobody waits for it
            ex.shutdown(cancel_futures=True)
            _drop_rejects(mine, keep)
        threading.Thread(target=tidy, daemon=True).start()

def _pick_song(track, start, stop, patience, early=None):
    began, ahead = time.time(), {}
    searched = _search_ahead(track)
    info = song_info(track)
    searched()
    cands, twin, partial = song_candidates(info)
    best, seen, failed, last, tried, refused = None, set(), [], "", 0, False

    def attempt(c):
        """True when the search is over."""
        nonlocal best, last, tried, refused
        seen.add(c["id"])
        if refused and c.get("source") == "youtube":
            return False    # it refuses the address, not the video: stop asking
        if early and not best and matching.trusted(c, info):
            early(c["id"])
        try:
            name = (ahead.pop(c["id"], None) or start(c)).result()
        except Exception as e:
            last = str(e)[:160]
            # Only YouTube's refusals are a reason to wait: the other sites are
            # a second choice, and their errors say nothing about YouTube.
            if c.get("source") == "youtube" and any(p.search(last) for p in stop):
                raise RuntimeError(last) from None
            refused = refused or bool(c.get("source") == "youtube" and _RATE_MARKS.search(last))
            failed.append(c)
            return False
        tried += 1
        check = verify_upload(c["id"], info)
        if c.get("source") != "youtube" and (check["match"] is not True
                                             or (check.get("mix") or 0) < 0.7):
            return False    # covers and edits of the same song reach 0.5
        q, solid = matching.judge(c, check, info, twin)
        got = {"id": c["id"], "file": name, "score": c["score"], "q": q, "match": check["match"],
               "retry": bool(check.get("retry")), "distance": check.get("distance"),
               "mix": check.get("mix"), "solid": solid, "secs": check.get("secs"),
               "speed": check.get("speed"),
               "upload": {k: c.get(k) for k in ("title", "artist", "album", "dur", "kind", "explicit")}}
        if c.get("source") == "elsewhere" and best and best["match"] and q <= best["q"]:
            return False    # a stranger's copy has to be the better one
        if not best or solid or q > best["q"]:
            best = got
        # Nothing to compare with: the ranking is all we have.
        return solid or (check["match"] is None and not check.get("retry"))

    def sweep(rows, limit, gap=5):
        before = tried
        rows = [c for c in rows if c["id"] not in seen]
        for i, c in enumerate(rows):
            if hurried():
                return True
            if tried - before >= limit or (best and best["match"] and c["score"] < best["score"] - gap):
                return False
            if seen:
                for n in rows[i:i + 2]:
                    if n["id"] not in ahead and not refused and tried - before + rows.index(n) - i < limit:
                        ahead[n["id"]] = start(n)
            if attempt(c):
                return True
        return False

    def settled():
        """The catalogue's own entry, at the right length, and close enough
        that only another master could be closer."""
        return bool(best and best["match"] and best["score"] >= matching.SURE
                    and (best["mix"] is None or best["mix"] >= 0.8)
                    and not (info.get("ms") and best["secs"]
                             and abs(best["secs"] - info["ms"] / 1000.0) > 3))

    def hurried():
        if not (patience and best and best["match"]):
            return False
        # The right song at a slightly other speed: play it now. Whether a
        # closer upload exists is for the background recheck to find out.
        near = best["speed"] and not (info.get("ms") and best["secs"]
                                      and abs(best["secs"] - info["ms"] / 1000.0) > 5)
        return bool(near or time.time() - began > patience)

    done = sweep(cands, 5)
    done = done or settled()
    if not done:
        done = sweep(deeper_candidates(info), 6)
    if not done:
        # These sites name things loosely, so a low score is no reason to skip.
        done = sweep(elsewhere_candidates(info), 5, gap=9)
    if refused and not (best and (best["solid"] or settled())):
        # The right upload may be one YouTube would not hand over. Neither a
        # stand-in nor "nothing matches" would be true.
        raise RateLimited(REFUSED)
    if not done and failed:
        # A stand-in is about to win only because a better one would not load.
        again = [c for c in failed if (not best or c["score"] > best["score"] - 2
                                                                  or not best["match"])][:2]
        for c in again:
            if attempt(c):
                break
    if not best:
        raise RuntimeError(last or "no source found")
    if best["match"] is False:
        # Every upload was compared and none is this recording: silence beats
        # another song under this title.
        raise RuntimeError(NO_MATCH)
    fits = not (info.get("ms") and best["secs"]) or abs(best["secs"] - info["ms"] / 1000.0) <= 10
    best["sure"] = (not best["retry"] and not partial and (best["solid"] or not failed)
                    and fits and (best["mix"] is None or best["mix"] >= 0.5))
    if hurried() and not best["solid"]:
        best["sure"], best["hurried"] = False, True
    return best

def remember_pick(key, pick):
    with _lock:
        m = read_trackids()
        m[key] = pick["id"]
        write_trackids(m)
    _update_map(MATCHED, {key: {"id": pick["id"], "sure": bool(pick["sure"]),
                                "at": 0 if pick.get("hurried") else int(time.time())}})

def job_start_pick(track):
    """The page's way to pick_song: a job, because it downloads."""
    key = playlist_sync.track_key(track)
    label = "pick:" + key
    existing = job_running(label)
    if existing:
        return existing
    jid = job_new(label)
    _job_hook_fire()
    tried = set()

    def fetch(vid):
        tried.add(vid)
        job_update(jid, tries=len(tried))
        for n in range(3):      # one-off 403s are common; a stand-in is worse
            try:
                return ytdl(vid, lambda p: job_update(jid, pct=round(p, 1)))
            except Exception as e:
                if n == 2 or not _PASSING_MARKS.search(str(e)):
                    stream_update(vid, failed=True)
                    raise
                time.sleep(2 * (n + 1))

    def work():
        try:
            job_update(jid, status="running")
            pick = pick_song(track, fetch, patience=90,     # someone is waiting
                             early=lambda vid: job_update(jid, early=vid))
            remember_pick(key, pick)
            job_update(jid, status="done", pct=100.0, file=pick["file"], vid=pick["id"])
        except Exception as e:
            job_update(jid, status="error", error=str(e)[:200])
        finally:
            _job_hook_fire()

    threading.Thread(target=work, daemon=True).start()
    return jid

def ng_resolve(mid):
    """The CDN mp3 for a Newgrounds audio id, plus what the page knows."""
    mid = re.sub(r"\D", "", str(mid or ""))
    if not mid:
        raise RuntimeError("bad newgrounds id")
    code, body = _ng_fetch(NG_ORIGIN + "/audio/listen/" + mid,
                           referer=NG_ORIGIN + "/audio/")
    if code != 200:
        raise RuntimeError("newgrounds listen page HTTP %s" % code)
    txt = body.decode("utf-8", "replace").replace("\\/", "/")
    m = re.search(r"[\"']url[\"']\s*:\s*[\"']([^\"']+\.mp3[^\"']*)[\"']", txt)
    if not m:
        m = re.search(r"https://audio\.ngfiles\.com/[^\s\"']+\.mp3[^\s\"']*", txt)
    if not m:
        raise RuntimeError("no mp3 url in newgrounds page")
    out = {"id": mid, "url": html.unescape(m.group(1))}
    for name, pat in (("title", r"[\"']title[\"']\s*:\s*[\"']([^\"']*)[\"']"),
                      ("artist", r"[\"']author[\"']\s*:\s*[\"']([^\"']*)[\"']"),
                      ("dur", r"[\"']duration[\"']\s*:\s*(\d+)")):
        mm = re.search(pat, txt)
        if mm:
            out[name] = int(mm.group(1)) if name == "dur" else mm.group(1)
    return out

def _ng_looks_audio(b):
    return (b[:3] == b"ID3" or b[:4] == b"OggS" or b[:4] == b"fLaC"
            or (len(b) > 1 and b[0] == 0xff and b[1] & 0xe0 == 0xe0))

def _ng_stream_to(url, path, progress=None):
    req = urllib.request.Request(url, headers={"User-Agent": _NG_UA})
    try:
        with urllib.request.urlopen(req, timeout=60) as r, open(path, "wb") as out:
            total = int(r.headers.get("Content-Length") or 0)
            got = 0
            while True:
                chunk = r.read(1 << 16)
                if not chunk:
                    break
                out.write(chunk)
                got += len(chunk)
                if progress and total:
                    progress(min(99.0, got * 100.0 / total))
    except Exception:
        try:
            os.remove(path)
        except OSError:
            pass
        raise

def ng_fetch(vid, progress=None):
    """Download an `ng-<id>` library entry. Newgrounds serves the mp3 itself,
    so this never touches yt-dlp or ffmpeg - the file lands as .mp3 directly
    and _take_download names/registers it like any other track."""
    if not vid.startswith("ng-"):
        raise RuntimeError("bad newgrounds id")
    mid = re.sub(r"\D", "", vid[3:])
    if not mid:
        raise RuntimeError("bad newgrounds id")
    tmp = os.path.join(LIB, ".yt_" + vid + ".mp3")
    try:
        _ng_stream_to(ng_resolve(mid)["url"], tmp, progress)
    except Exception as first:
        # The listen page may have changed shape; the portal's own "Download
        # this song" route still hands the mp3 over (guard-aware like every
        # other page fetch on this host).
        try:
            code, body = _ng_fetch(NG_ORIGIN + "/audio/download/" + mid,
                                   referer=NG_ORIGIN + "/audio/listen/" + mid)
            if code != 200 or not _ng_looks_audio(body):
                raise RuntimeError("newgrounds download route HTTP %s" % code)
            with open(tmp, "wb") as out:
                out.write(body)
            if progress:
                progress(99.0)
        except Exception:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise first
    name = _take_download(vid, progress)
    if not name:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise RuntimeError("newgrounds download failed")
    return name

def dz_fetch(tid):
    """Cache a Deezer track's 30s preview in the library as <id>.mp3 and
    return its file name. The preview's CDN URL is signed and expires within
    weeks, so it is looked up from the track id on every fetch - never taken
    from the URL a playlist saved when the track was added, which is what made
    an old Deezer row fail with a bare "Playback could not start"."""
    if not re.fullmatch(r"\d+", tid or ""):
        raise ValueError("bad deezer id")
    name = tid + ".mp3"
    f = os.path.join(LIB, name)
    if os.path.exists(f):
        return name
    _, body = follow("https://api.deezer.com/track/" + tid)
    j = json.loads(body)
    if j.get("error"):
        raise RuntimeError("deezer: " + str(j["error"].get("message") or j["error"]))
    url = j.get("preview")
    if not url:
        raise RuntimeError("deezer has no preview for this track")
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    tmp = f + ".part"
    try:
        with urllib.request.urlopen(req, timeout=60) as r, open(tmp, "wb") as out:
            shutil.copyfileobj(r, out)
        os.replace(tmp, f)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    return name

def _make_preview(out, vid):
    """A 5s clip so playback starts instantly. Needs ffmpeg; without it the
    /lib/ route redirects the preview to the full track instead. The clip is
    a stream copy, so it keeps the source container - an .m4a preview must not
    be written out as .mp3."""
    if not FFMPEG:
        return
    prev = os.path.join(LIB, vid + "_preview" + (audio_ext(out) or ".mp3"))
    try:
        run_proc([FFMPEG, "-y", "-i", out, "-t", "5", "-c", "copy", prev],
                 timeout=60, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass

def _is_dash(path):
    """True for a fragmented DASH MP4 (ftyp major brand 'dash'), which is what
    YouTube serves and yt-dlp keeps when its ffmpeg fixup cannot run."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(12)
    except OSError:
        return False
    return head[4:8] == b"ftyp" and head[8:12] == b"dash"

def _remux_dash(path):
    """Rewrite a DASH .m4a as a plain MP4, losslessly. AVFoundation (so the
    macOS WKWebView) times each packet of a DASH file at twice its length -
    a 192s song reports 384s - and plays it as constant crackle; the samples
    themselves decode identically. Returns True when the file was rewritten."""
    if not FFMPEG or not _is_dash(path):
        return False
    tmp = os.path.join(os.path.dirname(path), ".remux_" + os.path.basename(path))
    try:
        rc = run_proc([FFMPEG, "-y", "-i", path, "-c", "copy", "-movflags", "+faststart",
                       "-f", "mp4", tmp],
                      timeout=120, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if rc == 0 and os.path.getsize(tmp) > 0:
            os.replace(tmp, path)
            return True
    except Exception:
        pass
    try:
        os.remove(tmp)
    except OSError:
        pass
    return False

def repair_dash_library():
    """Remux DASH .m4a files already in the library (downloads made while
    yt-dlp could not find ffmpeg). Runs once at launch, in the background."""
    def run():
        try:
            names = os.listdir(LIB)
        except OSError:
            return
        for f in names:
            if not f.startswith(".") and audio_ext(f) == ".m4a":
                _remux_dash(os.path.join(LIB, f))
    if FFMPEG:
        threading.Thread(target=run, daemon=True).start()

def _take_download(vid, progress=None):
    """Move the finished .yt_<id>.<ext> into place and return its basename."""
    for f in sorted(os.listdir(LIB)):
        if f.startswith(".yt_" + vid + "."):
            src = os.path.join(LIB, f)
            if os.path.exists(src):
                out = os.path.join(LIB, vid + audio_ext(f))
                os.replace(src, out)
                _remux_dash(out)
                _make_preview(out, vid)
                if progress:
                    progress(100.0)
                return os.path.basename(out)
    return None

def _keep_audio(vid):
    """Turn a finished .yt_<id>.<anything> into .yt_<id>.mp3, or remove it."""
    for f in os.listdir(LIB):
        if f.startswith(".yt_" + vid + "."):
            src, out = os.path.join(LIB, f), os.path.join(LIB, ".out_" + vid + ".mp3")
            try:
                if not f.endswith(".part"):
                    rc = run_proc([FFMPEG, "-y", "-v", "error", "-nostdin", "-i", src, "-map", "0:a:0",
                                   "-vn", "-b:a", "128k", out], timeout=180,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    if rc == 0 and os.path.getsize(out) > 0:
                        os.replace(out, os.path.join(LIB, ".yt_" + vid + ".mp3"))
            finally:
                for p in {src, out} - {os.path.join(LIB, ".yt_" + vid + ".mp3")}:
                    if os.path.exists(p):
                        os.remove(p)

def _raw_download(vid):
    """yt-dlp's finished .yt_<id>.<ext>, or None."""
    for f in sorted(os.listdir(LIB)):
        if f.startswith(".yt_" + vid + ".") and audio_ext(f) in AUDIO_EXTS + (".mp4",):
            return os.path.join(LIB, f)
    return None

def _finish_youtube(vid, progress=None):
    """Put a finished YouTube download in the library: an mp3 with ffmpeg,
    the file as it came without (Android). A player may still be reading the
    raw file, so it is converted into a new one and deleted later."""
    raw = _raw_download(vid)
    if not raw:
        return None
    audio = audio_ext(raw) in AUDIO_EXTS    # else a whole video: no good to stream
    if audio:
        stream_update(vid, path=raw, total=os.path.getsize(raw), complete=True, failed=False)
    if not FFMPEG or audio_ext(raw) == ".mp3":
        out = os.path.join(LIB, vid + audio_ext(raw).replace(".mp4", ".m4a"))
        os.replace(raw, out)
        if audio:
            stream_update(vid, path=out)
    else:
        out, tmp = os.path.join(LIB, vid + ".mp3"), os.path.join(LIB, ".conv_" + vid + ".mp3")
        try:
            code = run_proc([FFMPEG, "-y", "-v", "error", "-nostdin", "-i", raw, "-map", "0:a:0",
                             "-vn", "-b:a", "128k", tmp], timeout=900,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if code or not os.path.exists(tmp):
                os.remove(raw)      # broken: a retry must fetch it again
                raise RuntimeError("could not convert the download to mp3")
            os.replace(tmp, out)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
        if audio:
            stream_retire(vid)
        else:
            os.remove(raw)
    _make_preview(out, vid)
    if progress:
        progress(100.0)
    return os.path.basename(out)

def _ytdl_inproc(vid, progress=None, lane=None):
    """Download without a subprocess (Android). Returns the error, if any."""
    import yt_dlp

    last = [0.0]

    def hook(d):
        if d.get("status") == "downloading":
            stream_note(vid, d.get("tmpfilename"), d.get("downloaded_bytes"),
                        (d.get("info_dict") or {}).get("filesize"))
        if not progress:
            return
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            got = d.get("downloaded_bytes") or 0
            if total:
                last[0] = max(last[0], min(99.0, got * 100.0 / total))
                progress(round(last[0], 1))
        elif d.get("status") == "finished":
            progress(99.0)

    opts = {
        "outtmpl": os.path.join(LIB, ".yt_" + vid + ".%(ext)s"),
        "format": YT_AUDIO_FORMAT,
        "fixup": "never",       # rewriting the file would pull it from under a player
        "noplaylist": True,
        "nooverwrites": True,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "progress_hooks": [hook],
        "socket_timeout": 30,
        "retries": 3,
    }
    if lane:
        opts["extractor_args"] = {"youtube": lane}
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download(["https://www.youtube.com/watch?v=" + vid])
    except yt_dlp.utils.DownloadError as e:
        return str(e)
    return ""

_MACOS_CA_LOCK = threading.Lock()
_MACOS_CA_PATH = None
_MACOS_CA_CHECKED = False

def _macos_ca_bundle():
    """Export macOS Keychain CAs once so subprocess yt-dlp trusts local/corporate
    HTTPS proxies just like the parent Python process does via truststore."""
    global _MACOS_CA_PATH, _MACOS_CA_CHECKED
    if sys.platform != "darwin":
        return None
    if _MACOS_CA_CHECKED:
        return _MACOS_CA_PATH
    with _MACOS_CA_LOCK:
        if _MACOS_CA_CHECKED:
            return _MACOS_CA_PATH
        _MACOS_CA_CHECKED = True
        res = os.environ.get("RESOURCEPATH") or ""
        ca_dir = os.path.join(res, "openssl.ca") if res else ""
        existing = os.environ.get("SSL_CERT_FILE") or ""
        if existing and (not ca_dir or not existing.startswith(ca_dir)) and os.path.isfile(existing):
            _MACOS_CA_PATH = existing
            return _MACOS_CA_PATH
        chunks = []
        for kc in (["/System/Library/Keychains/SystemRootCertificates.keychain"],
                   ["/Library/Keychains/System.keychain"],
                   []):
            try:
                r = subprocess.run(["security", "find-certificate", "-a", "-p"] + kc,
                                   capture_output=True, text=True, timeout=10)
                if r.returncode == 0 and "BEGIN CERTIFICATE" in r.stdout:
                    chunks.append(r.stdout)
            except Exception:
                pass
        if not chunks:
            return None
        try:
            os.makedirs(STATE, exist_ok=True)
            dest = os.path.join(STATE, "macos_ca.pem")
            tmp = dest + ".tmp"
            with open(tmp, "w") as f:
                f.write("\n".join(chunks))
            os.replace(tmp, dest)
            _MACOS_CA_PATH = dest
        except Exception:
            _MACOS_CA_PATH = None
        return _MACOS_CA_PATH

def ytdl(vid, progress=None):
    vid = re.sub(r"[^A-Za-z0-9_-]", "", vid or "")
    existing = track_path(vid)
    if existing:
        if progress:
            progress(100.0)
        return os.path.basename(existing)
    if vid.startswith("ng-"):
        return ng_fetch(vid, progress)  # Newgrounds hands out the mp3 itself
    if vid.startswith("sc-"):
        return sc_fetch(vid, progress)  # SoundCloud assembles its own HLS
    elsewhere = _elsewhere_url(vid)
    if YTDLP_INPROC:
        if elsewhere:
            raise RuntimeError("this upload needs ffmpeg")
    elif not YTDLP:
        raise RuntimeError("yt-dlp not found")
    elif not FFMPEG:
        raise RuntimeError("ffmpeg not found - needed to convert downloads to mp3")
    if elsewhere:
        err = _ytdl_proc(vid, progress, elsewhere=elsewhere)
        _keep_audio(vid)
        name = _take_download(vid, progress)
    else:
        err, fetch = "", _ytdl_inproc if YTDLP_INPROC else _ytdl_proc
        # A lone 403 is common, and asking the quick client again settles most.
        # An error of the first, shortest lane says nothing about the video.
        for lane in yt_lanes():
            if _raw_download(vid) or _HOPELESS.search(err) or _RATE_MARKS.search(err):
                break
            if err and lane and "HTTP Error 403" not in err:
                continue
            err = fetch(vid, progress, lane) or ""
            if lane and "visitor_data" in lane and "429" not in err:
                err = ""
        name = _finish_youtube(vid, progress)
    if not name:
        raise RuntimeError(err or "yt-dlp failed")
    return name

# No client gets these, so the second try would only keep the listener waiting.
_HOPELESS = re.compile(r"please sign in|private video|video (?:is )?unavailable|has been removed|"
                       r"members-only|confirm your age", re.I)

def _ytdl_proc(vid, progress=None, lane=None, elsewhere=None):
    """Download with the yt-dlp program; returns its error line, if any."""
    tmp = os.path.join(LIB, ".yt_" + vid + ".%(ext)s")
    # --ffmpeg-location: an app opened from Finder runs with PATH
    # /usr/bin:/bin:/usr/sbin:/sbin, so yt-dlp could not find the Homebrew
    # ffmpeg that which() located. --fixup never: the song may be playing from
    # this very file; _finish_youtube makes the mp3.
    cmd = YTDLP + ["-f", YT_AUDIO_FORMAT, "--fixup", "never", "--no-playlist",
                   "--ffmpeg-location", FFMPEG, "--no-overwrites", "--newline",
                   "--progress-template", "download:KOT %(progress.downloaded_bytes)s "
                   "%(info.filesize)s %(progress._percent_str)s %(progress.tmpfilename)s", "-o", tmp]
    if lane:
        cmd += ["--extractor-args", "youtube:" + ";".join(
            "%s=%s" % (k, ",".join(v)) for k, v in lane.items())]
    if elsewhere:
        # Often video only. -x needs an ffprobe that can read the picture, so
        # the file is taken as it comes and _keep_audio drops the picture.
        cmd = YTDLP + ["-f", "bestaudio/best[height<=480]/best", "--fixup", "never",
                       "--playlist-items", "1", "--max-filesize", "300M",
                       "--ffmpeg-location", FFMPEG, "--no-overwrites", "--newline", "-o", tmp]
    env = None
    ca = _macos_ca_bundle()
    if ca:
        # yt-dlp hardcodes certifi.where() unless no-certifi is set, which
        # ignores macOS Keychain CAs and breaks behind local/corporate proxies.
        cmd += ["--compat-options", "no-certifi"]
        env = dict(os.environ)
        env["SSL_CERT_FILE"] = ca
        env.pop("SSL_CERT_DIR", None)
    cmd.append(elsewhere or "https://www.youtube.com/watch?v=" + vid)
    popen_kw = dict(stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, bufsize=1, env=env)
    if os.name == "posix":
        popen_kw["start_new_session"] = True
    p = subprocess.Popen(cmd, **popen_kw)
    with _procs_lock:
        _procs.add(p)
    watchdog = threading.Timer(300, _kill_proc, [p])
    watchdog.start()
    last_err = ""
    try:
        for line in p.stdout:
            if "ERROR:" in line:
                last_err = line.strip()
            m = re.match(r"KOT (\d+) (\S+)\s+(?:([\d.]+)%|\S+) (.+)", line)
            if m:
                if m.group(2).isdigit():
                    stream_note(vid, m.group(4).strip(), int(m.group(1)), int(m.group(2)))
                if progress and m.group(3):
                    progress(min(99.0, float(m.group(3))))
            elif progress:
                m = re.search(r"\[download\]\s+(\d+(?:\.\d+)?)%", line)
                if m:
                    progress(float(m.group(1)))
        p.wait()
    finally:
        watchdog.cancel()
        with _procs_lock:
            _procs.discard(p)
    return last_err

_covers_cache = {"key": None, "map": {}, "files": {}}

def _covers_map(by_file=False):
    """COVERS_JSON as url -> file name (or file name -> url), reread only when
    the file changes. The result is shared: callers must not modify it."""
    try:
        st = os.stat(COVERS_JSON)
        key = (COVERS_JSON, st.st_mtime_ns, st.st_size)
    except OSError:
        key = (COVERS_JSON, None, None)
    if _covers_cache["key"] != key:
        m = _read_json(COVERS_JSON)
        m = m if isinstance(m, dict) else {}
        _covers_cache.update(key=key, map=m, files={f: u for u, f in m.items()})
    return _covers_cache["files" if by_file else "map"]

def cover_local(url):
    if not url or url.startswith("/cover/"):
        return url
    m = _covers_map()
    if url in m:
        return "/cover/" + m[url]
    return url

def cover_remote(c):
    """The original image URL for a /cover/<file> path, so state never names
    one device's cache. Unknown paths are returned unchanged."""
    if not isinstance(c, str) or not c.startswith("/cover/"):
        return c
    return _covers_map(by_file=True).get(c[len("/cover/"):], c)

def _cover_remote_in(row):
    if isinstance(row, dict) and "cover" in row:
        return {**row, "cover": cover_remote(row["cover"])}
    return row

_cover_lock = threading.Lock()

def cover_store(url, b):
    """Write cover bytes into the cache and remember url -> file.

    Returns the filename. Shared by the page's /api/cover/cache posts and the
    add-time warmer, so the map read-modify-write stays under one lock."""
    if not url or not b:
        raise ValueError("missing")
    ext = "jpg"
    low = url.lower()
    if ".png" in low or b.startswith(b"\x89PNG"):
        ext = "png"
    elif ".webp" in low or b.startswith(b"RIFF"):
        ext = "webp"
    elif ".gif" in low or b.startswith(b"GIF"):
        ext = "gif"
    elif ".jpg" in low or ".jpeg" in low or b.startswith(b"\xff\xd8"):
        ext = "jpg"
    key = hashlib.sha256(url.encode()).hexdigest()[:16]
    name = key + "." + ext
    with _cover_lock:
        with open(os.path.join(COVER_DIR, name), "wb") as f:
            f.write(b)
        try:
            m = json.load(open(COVERS_JSON))
        except Exception:
            m = {}
        m[url] = name
        with open(COVERS_JSON, "w") as f:
            json.dump(m, f)
    return name

def _cover_fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=15) as r:
        return r.read()

def warm_covers(urls, delay=0.12, fetch=None):
    """Fetch every not-yet-cached cover once so a freshly added playlist's
    artwork is served from disk like the rest of the library.

    Strictly sequential with a stagger between fetches: these hit the same
    image hosts the browser would, and a burst of parallel requests is how a
    lane gets itself throttled. Already-local, /cover/ and duplicate urls are
    skipped without a request; a failed fetch just leaves that one cover to
    the browser's HTTP cache and never stops the rest."""
    getter = fetch or _cover_fetch
    for url in dict.fromkeys(u for u in urls if u):
        if url.startswith("/cover/") or cover_local(url) != url:
            continue
        try:
            b = getter(url)
        except Exception as e:
            print("[kotassium-web] cover warm failed: %s" % str(e)[:120], flush=True)
            time.sleep(delay)
            continue
        try:
            if b:
                cover_store(url, b)
        except Exception as e:
            print("[kotassium-web] cover warm store failed: %s" % str(e)[:120], flush=True)
        time.sleep(delay)

# One warmer at a time: adding several playlists in a row queues them on this
# lock instead of fanning out into parallel bursts against the same hosts.
_warm_lock = threading.Lock()

def _warm_worker(urls):
    with _warm_lock:
        warm_covers(urls)

# ------------------------------------------------------------ playlist sync
# Two devices share playlists over the LAN. One turns on "Share this device"
# (the hub: POST /sync on its own port, guarded by a pairing code); the other
# stores that address and code and pushes and pulls with it. See AGENTS.md.
SYNC_PORT = 8422
WRONG_CODE = "wrong pairing code"
_SYNC_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"
_SYNC_MAX_WIRE = 16 * 1024 * 1024
_SYNC_MAX_BODY = 64 * 1024 * 1024
_sync_run_lock = threading.Lock()
_sync_cfg_lock = threading.Lock()
_hub_server = None
_boot_lock = threading.Lock()
_booted = False

def _idle_peer():
    return {"name": None, "ok_at": None, "error": None, "busy": False}

_status = {"hub_error": None, "hub_last_peer": None, "peer_status": _idle_peer()}

def _sync_config_path():
    return os.path.join(STATE, "sync-config.json")

def _new_code():
    # 248 is the largest multiple of 31 below 256, so reject the rest and no
    # character is more likely than another.
    out = []
    while len(out) < 12:
        for b in os.urandom(16):
            if b < 248 and len(out) < 12:
                out.append(_SYNC_ALPHABET[b % len(_SYNC_ALPHABET)])
    return "".join(out)

def _norm_code(raw):
    return "".join(c for c in str(raw or "").upper() if c in _SYNC_ALPHABET)

def _show_code(code):
    return "-".join(code[i:i + 4] for i in range(0, len(code), 4))

def load_sync_config():
    cfg = {"hub": {"on": False, "code": "", "port": SYNC_PORT}, "peer": None}
    raw = _read_json(_sync_config_path())
    if not isinstance(raw, dict):
        return cfg
    hub = raw.get("hub")
    if isinstance(hub, dict):
        port = hub.get("port")
        cfg["hub"] = {"on": hub.get("on") is True, "code": _norm_code(hub.get("code")),
                      "port": port if type(port) is int and 0 < port < 65536 else SYNC_PORT}
    peer = raw.get("peer")
    if isinstance(peer, dict) and isinstance(peer.get("addr"), str) and peer["addr"]:
        cfg["peer"] = {"addr": peer["addr"], "code": _norm_code(peer.get("code"))}
    return cfg

def save_sync_config(cfg):
    _write_json(_sync_config_path(), cfg, mode=0o600)

def device_name():
    if hasattr(sys, "getandroidapilevel"):
        return "Android phone"
    try:
        name = socket.gethostname() or ""
    except OSError:
        name = ""
    # "Heinrichs-Air.ht.home": the router's DHCP domain is not part of the name.
    return name.split(".")[0] or "Kotassium"

_addrs_cache = {"at": 0.0, "addrs": []}

def lan_addrs():
    # getaddrinfo(gethostname()) can stall for seconds on macOS, and the page
    # polls /api/sync every few seconds.
    if time.time() - _addrs_cache["at"] < 30:
        return _addrs_cache["addrs"]
    out = []
    def add(a):
        if a and not a.startswith("127.") and a not in out:
            out.append(a)
    try:
        # connect() on UDP only picks the outgoing interface; nothing is sent.
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("10.255.255.255", 1))
            add(s.getsockname()[0])
        finally:
            s.close()
    except Exception:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            add(info[4][0])
    except Exception:
        pass
    _addrs_cache.update(at=time.time(), addrs=out)
    return out

def _inflate(raw, limit=_SYNC_MAX_BODY):
    d = zlib.decompressobj(16 + zlib.MAX_WBITS)
    out = d.decompress(raw, limit)
    if d.unconsumed_tail or (len(out) == limit and not d.eof):
        raise OverflowError("too large")
    return out

def _warm_missing(state):
    have = _covers_map()
    urls = []
    for pl in state["lists"].values():
        rows = list(pl["tracks"].values()) + ([pl["meta"]] if pl["meta"] is not None else [])
        urls += [r.get("cover") for r in rows if isinstance(r.get("cover"), str)]
    urls = [u for u in dict.fromkeys(urls)
            if u.startswith(("http://", "https://")) and u not in have]
    if urls:
        threading.Thread(target=_warm_worker, args=(urls,), daemon=True).start()

class _SyncHandler(BaseHTTPRequestHandler):
    """The Share-this-device listener. It answers POST /sync and nothing else,
    and its only credential is the pairing code."""
    server_version = "KotassiumSync"

    def log_message(self, fmt, *a):
        pass

    def _reply(self, code, obj):
        body = gzip.compress(json.dumps(obj).encode("utf-8"))
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._reply(404, {"error": "not_found"})

    def do_POST(self):
        if urllib.parse.urlsplit(self.path).path != "/sync":
            return self._reply(404, {"error": "not_found"})
        ip = self.client_address[0]
        if login_blocked(ip):
            return self._reply(429, {"error": "too_many_attempts"})
        auth = self.headers.get("Authorization") or ""
        given = _norm_code(auth[len("Bearer "):]) if auth.startswith("Bearer ") else ""
        want = load_sync_config()["hub"]["code"]
        if not want or not given or not hmac.compare_digest(given.encode(), want.encode()):
            login_note(ip, False)
            return self._reply(401, {"error": "bad_code"})
        login_note(ip, True)
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return self._reply(400, {"error": "bad_request"})
        if n > _SYNC_MAX_WIRE:
            return self._reply(413, {"error": "too_large"})
        raw = self.rfile.read(n) if n else b""
        if (self.headers.get("Content-Encoding") or "").lower() == "gzip":
            try:
                raw = _inflate(raw)
            except OverflowError:
                return self._reply(413, {"error": "too_large"})
            except zlib.error:
                return self._reply(400, {"error": "bad_gzip"})
        try:
            body = json.loads(raw.decode("utf-8"))
        except ValueError:
            return self._reply(400, {"error": "bad_json"})
        if not isinstance(body, dict):
            return self._reply(400, {"error": "bad_json"})
        _status["hub_last_peer"] = {"name": str(body.get("name") or "")[:60], "at": now_ms()}
        if "state" not in body:
            d = playlist_sync.digest(load_state())
            return self._reply(200, {"name": device_name(), "digest": d,
                                     "same": d == body.get("digest")})
        try:
            remote = playlist_sync.parse(body["state"])
        except (ValueError, TypeError, AttributeError):
            return self._reply(400, {"error": "bad_state"})
        m = mutate(lambda s: remote)
        _warm_missing(remote)
        self._reply(200, {"name": device_name(), "digest": playlist_sync.digest(m), "state": m})

def hub_start(port):
    global _hub_server
    hub_stop()
    host = os.environ.get("KOTASSIUM_SYNC_HOST", "0.0.0.0")
    try:
        srv = ThreadingHTTPServer((host, port), _SyncHandler)
    except OSError as e:
        _status["hub_error"] = "could not listen on port %d: %s" % (port, e)
        return
    _status["hub_error"] = None
    _hub_server = srv
    threading.Thread(target=srv.serve_forever, daemon=True).start()

def hub_stop():
    global _hub_server
    srv, _hub_server = _hub_server, None
    if srv is not None:
        srv.shutdown()
        srv.server_close()

def _sync_call(addr, code, payload):
    req = urllib.request.Request(
        "http://%s/sync" % addr, method="POST",
        data=gzip.compress(json.dumps(payload).encode("utf-8")),
        headers={"Content-Type": "application/json", "Content-Encoding": "gzip",
                 "Authorization": "Bearer " + code, "User-Agent": "Kotassium"})
    # LAN addresses must not go through a system proxy.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=10) as r:
            raw = r.read(_SYNC_MAX_WIRE + 1)
    except urllib.error.HTTPError as e:
        if e.code == 401:
            raise RuntimeError(WRONG_CODE) from None
        if e.code == 429:
            raise RuntimeError("too many wrong codes, wait a minute") from None
        raise RuntimeError("%s answered with HTTP %d" % (addr, e.code)) from None
    except (urllib.error.URLError, OSError) as e:
        raise RuntimeError("could not reach %s: %s" % (addr, getattr(e, "reason", e))) from None
    try:
        if len(raw) > _SYNC_MAX_WIRE:
            raise OverflowError
        reply = json.loads(_inflate(raw).decode("utf-8"))
    except (ValueError, zlib.error, OverflowError):
        raise RuntimeError("bad reply from %s" % addr) from None
    if not isinstance(reply, dict):
        raise RuntimeError("bad reply from %s" % addr)
    return reply

def _reply_state(addr, reply):
    if not isinstance(reply.get("state"), dict):
        raise RuntimeError("bad reply from %s" % addr)
    try:
        return playlist_sync.parse(reply["state"])
    except (ValueError, TypeError, AttributeError):
        raise RuntimeError("bad reply from %s" % addr) from None

def sync_once(addr, code):
    """One round trip with the hub at addr. Returns the hub's name."""
    with _sync_run_lock:
        name = device_name()
        s = load_state()
        reply = _sync_call(addr, code, {"name": name, "digest": playlist_sync.digest(s)})
        if reply.get("same") is not True:
            reply = _sync_call(addr, code, {"name": name, "digest": playlist_sync.digest(s), "state": s})
            remote = _reply_state(addr, reply)
            m = mutate(lambda cur: remote)
            _warm_missing(remote)
            if playlist_sync.digest(m) != reply.get("digest"):
                # Something changed here while the round trip was running.
                _sync_wake.set()
        return str(reply.get("name") or addr)[:60]

def _run_peer(addr, code):
    ps = _status["peer_status"]
    ps["busy"] = True
    try:
        ps.update(name=sync_once(addr, code), ok_at=now_ms(), error=None)
    except Exception as e:
        ps["error"] = str(e)[:300]
    finally:
        ps["busy"] = False

def _spoke_loop():
    while True:
        _sync_wake.wait(15)
        _sync_wake.clear()
        peer = load_sync_config()["peer"]
        # Retrying a revoked code every 15 s keeps the hub's lockout for this
        # address running forever, so even the new code would get a 429.
        if peer and _status["peer_status"]["error"] != WRONG_CODE:
            _run_peer(peer["addr"], peer["code"])

def _migrate_covers():
    """Once per library: stored playlists named covers by /cover/<file>, which
    only means something on the device that cached it. Store the original URL."""
    with _lock:
        state = load_state()
        changed = False
        for pl in state["lists"].values():
            rows = list(pl["tracks"].values()) + ([pl["meta"]] if pl["meta"] is not None else [])
            for row in rows:
                c = row.get("cover")
                if isinstance(c, str) and c.startswith("/cover/") and cover_remote(c) != c:
                    row["cover"] = cover_remote(c)
                    changed = True
        if changed:
            store_state(state)

def sync_boot():
    global _booted
    with _boot_lock:
        if _booted:
            return
        _booted = True
    try:
        _migrate_covers()
    except Exception as e:
        print("[kotassium-web] cover migration failed: %s" % str(e)[:120], flush=True)
    threading.Thread(target=_spoke_loop, daemon=True).start()
    if BG_CACHE:
        threading.Thread(target=_bg_loop, daemon=True).start()
    cfg = load_sync_config()
    if cfg["hub"]["on"]:
        hub_start(cfg["hub"]["port"])

def _norm_addr(raw):
    """host:port for a typed address, "" to disconnect, None when invalid."""
    a = str(raw or "").strip()
    if a[:7].lower() == "http://":
        a = a[7:]
    a = a.rstrip("/")
    if not a:
        return ""
    if not re.fullmatch(r"[A-Za-z0-9.\-:\[\]]+", a):
        return None
    if a.count(":") > 1 and not a.startswith("["):
        a = "[%s]" % a
    has_port = ("]:" in a) if a.startswith("[") else a.count(":") == 1
    return a if has_port else a + ":%d" % SYNC_PORT

def sync_status():
    cfg = load_sync_config()
    hub, peer = cfg["hub"], None
    if cfg["peer"]:
        ps = _status["peer_status"]
        peer = {"addr": cfg["peer"]["addr"], "name": ps["name"], "ok_at": ps["ok_at"],
                "error": ps["error"], "busy": ps["busy"]}
    return {"name": device_name(), "rev": _sync_rev,
            "hub": {"on": hub["on"], "code": _show_code(hub["code"]) if hub["on"] and hub["code"] else "",
                    "port": hub["port"], "addrs": lan_addrs() if hub["on"] else [],
                    "last_peer": _status["hub_last_peer"], "error": _status["hub_error"]},
            "peer": peer}

def sync_hub_set(j):
    with _sync_cfg_lock:
        cfg = load_sync_config()
        hub = cfg["hub"]
        on = j.get("on") is True
        if j.get("new_code") is True or (on and not hub["code"]):
            hub["code"] = _new_code()
        hub["on"] = on
        save_sync_config(cfg)
    if on:
        if _hub_server is None:
            hub_start(hub["port"])
    else:
        hub_stop()
        _status["hub_error"] = None
    return sync_status()

def sync_peer_set(j):
    addr = _norm_addr(j.get("addr"))
    if addr is None:
        return {"error": "bad address"}
    if not addr:
        with _sync_cfg_lock:
            cfg = load_sync_config()
            cfg["peer"] = None
            save_sync_config(cfg)
        _status["peer_status"].update(_idle_peer())
        return sync_status()
    code = _norm_code(j.get("code"))
    try:
        name = sync_once(addr, code)
    except RuntimeError as e:
        return {"error": str(e)}
    with _sync_cfg_lock:
        cfg = load_sync_config()
        cfg["peer"] = {"addr": addr, "code": code}
        save_sync_config(cfg)
    _status["peer_status"].update(_idle_peer(), name=name, ok_at=now_ms())
    return sync_status()

def _sync_body(raw):
    try:
        j = json.loads(raw.decode("utf-8", "replace") or "{}")
    except ValueError:
        return None
    return j if isinstance(j, dict) else None

def _ok_json(obj):
    return 200, "application/json", json.dumps(obj).encode(), None, False

def handle_post(path, params, raw, hdr):
    pp = urllib.parse.parse_qs(params, keep_blank_values=True)
    if path == "/api/links/drop":
        drop_link(pp.get("url", [""])[0])
        return 200, "application/json", b'{"ok":true}', None, False
    if path == "/api/nowplaying":
        try:
            payload = json.loads(raw.decode("utf-8", "replace") or "{}")
            set_now(payload)
        except Exception:
            pass
        return 200, "application/json", b'{"ok":true}', None, False
    if path == "/api/update":
        try:
            st = updater.start_install()
        except Exception as e:
            st = dict(updater.status(), error=str(e)[:200])
        return 200, "application/json", json.dumps(st).encode(), None, False
    if path == "/api/update/rollback":
        try:
            st = updater.rollback()
        except Exception as e:
            st = dict(updater.status(), error=str(e)[:200])
        return 200, "application/json", json.dumps(st).encode(), None, False
    if path == "/api/update/check":
        # Manual "check for updates": re-queries GitHub now instead of at the
        # next launch. Returns immediately with state=checking; the page polls
        # /api/update until it settles.
        return 200, "application/json", json.dumps(updater.check_async()).encode(), None, False
    if path == "/api/pick":
        try:
            j = json.loads(raw.decode("utf-8", "replace") or "{}")
            track = {"t": str(j["t"])[:300], "a": str(j.get("a") or "")[:300],
                     "album": str(j.get("album") or "")[:300], "ms": int(j.get("ms") or 0)}
        except Exception:
            return 400, "application/json", b'{"error":"bad_request"}', None, False
        _interactive_at[0] = time.time()
        return 200, "application/json", json.dumps({"job": job_start_pick(track)}).encode(), None, False
    if path == "/api/trackids":
        # Merge what the page learned (a track played -> the id that was
        # downloaded for it). An empty id forgets the pairing, which is what
        # the page does when a candidate turns out to be the wrong track.
        try:
            j = json.loads(raw.decode("utf-8", "replace") or "{}")
        except Exception:
            return 400, "application/json", b'{"error":"bad_json"}', None, False
        ids = j.get("ids") if isinstance(j, dict) else None
        if not isinstance(ids, dict):
            return 400, "application/json", b'{"error":"bad_request"}', None, False
        # `check` is the page handing over the pairings only its own
        # localStorage holds, on load: keep those whose file is here (so an
        # old browser-only pairing still saves a download) and name the rest
        # `gone`, which the page then forgets. Without that a pairing outlived
        # its file - deleting a wrong match's audio just downloaded the same
        # wrong upload again from the page's copy.
        check = bool(j.get("check"))
        have = library_ids() if check else None
        gone = []
        with _lock:
            m = read_trackids()
            for key, tid in list(ids.items())[:500]:
                key = str(key or "")[:400]
                tid = str(tid or "")
                if not key.strip() or len(key) < 2:
                    continue
                if not tid:
                    m.pop(key, None)
                elif check and tid not in have:
                    gone.append(key)
                elif re.fullmatch(r"[A-Za-z0-9_-]{3,64}", tid):
                    m[key] = tid
            write_trackids(m)
        return 200, "application/json", json.dumps({"ok": True, "gone": gone}).encode(), None, False
    if path == "/api/skips":
        try:
            j = json.loads(raw.decode("utf-8", "replace") or "{}")
        except Exception:
            return 400, "application/json", b'{"error":"bad_json"}', None, False
        key = str(j.get("key") or "")[:400] if isinstance(j, dict) else ""
        if "|" not in key or len(key) < 3:
            return 400, "application/json", b'{"error":"bad_request"}', None, False
        note_skip(key, bool(j.get("finished")))
        return 200, "application/json", b'{"ok":true}', None, False
    if path == "/api/cache/clear":
        j = _sync_body(raw) or {}
        keep = j.get("keep") if isinstance(j.get("keep"), list) else []
        with _lock:
            st = cache_clear(keep)
        return _ok_json(st)
    if path == "/api/cover/cache":
        try:
            j = json.loads(raw.decode("utf-8", "replace"))
            url = j.get("url") or ""
            data = j.get("data") or ""
            if not url or not data:
                return 400, "application/json", b'{"error":"missing"}', None, False
            name = cover_store(url, base64.b64decode(data.split(",")[-1]))
            return 200, "application/json", json.dumps({"ok": True, "key": name.rsplit(".", 1)[0], "file": name}).encode(), None, False
        except Exception as e:
            return 400, "application/json", json.dumps({"error": str(e)[:200]}).encode(), None, False
    if path == "/api/links/track":
        # Add or drop the playing track in one playlist. Track identity is the
        # same "title|artist" key the page uses, so membership round-trips.
        try:
            j = json.loads(raw.decode("utf-8", "replace") or "{}")
        except Exception:
            return 400, "application/json", b'{"error":"bad_json"}', None, False
        url = str(j.get("url") or "")
        op = j.get("op")
        track = j.get("track")
        if not url or op not in ("add", "remove") or not isinstance(track, dict) \
                or not str(track.get("t") or "").strip():
            return 400, "application/json", b'{"error":"bad_request"}', None, False
        track = _cover_remote_in(track)
        i = playlist_sync.ident(url)
        now = now_ms()
        with _lock:
            if not playlist_sync.alive(load_state(), i):
                return 404, "application/json", b'{"error":"not_found"}', None, False
            if op == "add":
                state = mutate(lambda s: playlist_sync.op_add(s, url, track, now))
            else:
                key = playlist_sync.track_key(track)
                state = mutate(lambda s: playlist_sync.op_remove(s, url, key, now))
            count = len(playlist_sync.visible_tracks(state, i))
        if op == "add" and track.get("cover"):
            threading.Thread(target=_warm_worker, args=([track["cover"]],), daemon=True).start()
        return 200, "application/json", json.dumps(
            {"ok": True, "count": count, "contains": op == "add"}).encode(), None, False
    if path == "/api/sync/hub":
        j = _sync_body(raw)
        if j is None:
            return 400, "application/json", b'{"error":"bad_json"}', None, False
        return _ok_json(sync_hub_set(j))
    if path == "/api/sync/peer":
        j = _sync_body(raw)
        if j is None:
            return 400, "application/json", b'{"error":"bad_json"}', None, False
        return _ok_json(sync_peer_set(j))
    if path == "/api/sync/now":
        _sync_wake.set()
        return _ok_json(sync_status())
    return 404, "text/plain", b"nope", None, False

def handle(path, params, hdr):
    pp = urllib.parse.parse_qs(params, keep_blank_values=True)
    def one(k, d=""):
        return pp.get(k, [d])[0]
    if path.startswith("/cover/"):
        name = os.path.basename(urllib.parse.unquote(path[len("/cover/"):]))
        f = os.path.join(COVER_DIR, name)
        if os.path.exists(f):
            ext = name.rsplit(".", 1)[-1].lower()
            ctype = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
                     "webp": "image/webp", "gif": "image/gif"}.get(ext, "image/jpeg")
            return 200, ctype, open(f, "rb").read(), None, False
        return 404, "text/plain", b"nope", None, False
    if path == "/login":
        q = urllib.parse.parse_qs(params)
        nxt = safe_next((q.get("next") or ["/"])[0])
        return 200, "text/html; charset=utf-8", login_page(next_url=nxt).encode(), None, False
    if path == "/manifest.webmanifest":
        return 200, "application/manifest+json", open(os.path.join(BASE, "web", "manifest.webmanifest"), "rb").read(), None, False
    if path == "/sw.js":
        return 200, "application/javascript", open(os.path.join(BASE, "web", "sw.js"), "rb").read(), {"Cache-Control": "no-cache"}, False
    if path == "/app.js":
        return 200, "application/javascript", open(os.path.join(BASE, "web", "app.js"), "rb").read(), {"Cache-Control": "no-cache"}, False
    if path.startswith("/icons/"):
        name = os.path.basename(path)
        f = os.path.join(BASE, "web", "icons", name)
        if os.path.isfile(f) and name.lower().endswith(".png"):
            return 200, "image/png", open(f, "rb").read(), {"Cache-Control": "max-age=86400"}, False
        return 404, "text/plain", b"nope", None, False
    if path in ("/", "/index.html"):
        html = open(os.path.join(BASE, "web", "index.html"), "rb").read().decode("utf-8", "replace")
        rollback_available = updater.rollback_available()
        rollback_panel = ("""<aside id="recovery" role="alert" aria-label="App recovery">
<style>
#recovery{position:fixed;right:18px;bottom:18px;z-index:99999;width:min(370px,calc(100vw - 36px));padding:16px;border:1px solid #ffffff24;border-radius:14px;background:#191919;color:#f4f4f4;font:13px/1.45 system-ui,sans-serif;box-shadow:0 18px 60px #000c;display:none}
#recovery.visible{display:block}#recovery strong{display:block;font-size:14px;margin-bottom:4px}#recovery p{margin:0 0 12px;color:#aaa}#recovery button{border:0;border-radius:18px;background:#1ed760;color:#07140a;font:700 12px system-ui,sans-serif;padding:9px 14px;cursor:pointer}#recovery button:disabled{opacity:.55;cursor:wait}#recovery .close{float:right;background:transparent;color:#aaa;padding:2px 6px;font-size:18px}
</style><button class="close" aria-label="Dismiss recovery panel" onclick="this.parentNode.classList.remove('visible')">×</button><strong>Kotassium didn’t load</strong><p>The player interface failed to start. Reload it, or use the recovery button to restore the previous app version if available.</p><button id="recovery-reload" onclick="location.reload()">Reload player</button><button id="recovery-rollback""" + ("" if rollback_available else " disabled") + ">Restore previous version</button></aside>""")
        recovery_script = """<script>(function(){var panel=document.getElementById('recovery'),roll=document.getElementById('recovery-rollback'),ready=false;window.__kotRollbackAvailable=""" + ("true" if rollback_available else "false") + """;function show(){panel.classList.add('visible')}window.__kotReactReady=function(){ready=true;panel.classList.remove('visible')};window.__kotShowRecovery=show;setTimeout(function(){if(!ready)show()},5000);roll.addEventListener('click',function(){if(roll.disabled)return;roll.disabled=true;roll.textContent='Restoring previous version…';fetch('/api/update/rollback',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'}).then(function(r){return r.json()}).then(function(s){panel.querySelector('p').textContent=s.error||'No recovery instructions were returned.';roll.disabled=false;roll.textContent='Recovery instructions'}).catch(function(){roll.disabled=false;roll.textContent='Restore previous version';panel.querySelector('p').textContent='Could not start rollback. Close and reopen the app, then try again.'})})})();</script>"""
        return 200, "text/html; charset=utf-8", (html + rollback_panel + recovery_script).encode(), None, False
    if path == "/api/search":
        q, src = one("q"), one("src", "all")
        # pick=1 means "I am asking for one known track, give me the original":
        # t/a/d are the page's title, artist and length hints, and the YouTube
        # lane ranks on them instead of leaving the page to sort by duration.
        pick = one("pick") == "1"
        _interactive_at[0] = time.time()
        try:
            want_dur = float(one("d") or 0)
        except ValueError:
            want_dur = 0.0
        out, errs = [], {}
        lanes = []
        if src not in ("deezer", "archive", "newgrounds", "soundcloud"):
            lanes.append(("youtube", yt_search))
        if src not in ("youtube", "archive", "newgrounds", "soundcloud"):
            lanes.append(("deezer", dz_search))
        if src in ("all", "soundcloud"):
            lanes.append(("soundcloud", sc_search))
        if src in ("all", "archive"):
            lanes.append(("archive", ia_search))
        if src in ("all", "newgrounds"):
            # t/a are the page's track/artist hints: the Audio Portal matches
            # whole terms, so the bare title is what finds the original while
            # artist+title often only matches remakes quoting the artist.
            lanes.append(("newgrounds", lambda qq: ng_search(qq, one("t"), one("a"))))
        for name, fn in lanes:
            try:
                j = fn(q)
                out.extend(j.get("results", []))
            except Exception as e:
                errs[name] = str(e)[:90]
        if pick and one("t"):
            # Rank YouTube and SoundCloud candidates on the track hints.
            # SoundCloud is a fallback lane and its search happily returns
            # unrelated tracks sharing a generic word like "Boss Theme", so
            # drop low-scoring SoundCloud results instead of playing the wrong song.
            yt = [v for v in out if v.get("source") == "youtube"]
            sc = [v for v in out if v.get("source") == "soundcloud"]
            rest = [v for v in out if v.get("source") not in ("youtube", "soundcloud")]
            ranked = []
            if yt:
                ranked.extend(rank_videos(yt, one("t"), one("a"), want_dur))
            if sc:
                ranked.extend(rank_videos(sc, one("t"), one("a"), want_dur, fallback=True))
            ranked.extend(rest)
            out = ranked
        return 200, "application/json", json.dumps({"results": out, "errors": errs}).encode(), None, False
    if path == "/api/play":
        src, tid = one("src"), one("id")
        if src == "deezer":
            try:
                name = dz_fetch(tid)
            except Exception as e:
                return 502, "text/plain", str(e)[:200].encode(), None, False
            return 302, None, b"", {"Location": "/lib/" + urllib.parse.quote(name)}, False
        if src == "soundcloud":
            # HLS has no single URL to redirect to, so fetch into the library
            # first and hand the player /lib/ - which serves Range requests,
            # unlike streaming the body back through this route.
            try:
                name = sc_fetch(tid)
            except Exception as e:
                return 502, "text/plain", str(e)[:200].encode(), None, False
            return 302, None, b"", {"Location": "/lib/" + urllib.parse.quote(name)}, False
        if src == "archive":
            return 302, None, b"", {"Location": "https://archive.org/download/" + tid + "/" + tid + "_vbr.mp3"}, False
        if src == "newgrounds":
            try:
                url = ng_resolve(tid[3:] if tid.startswith("ng-") else tid)["url"]
            except Exception as e:
                # The page sits behind NG Guard; say why instead of the
                # blanket 502 do_GET would otherwise hand back.
                return 502, "text/plain", str(e)[:200].encode(), None, False
            return 302, None, b"", {"Location": url}, False
        return 400, "text/plain", b"bad src", None, False
    if path == "/api/download":
        src, tid = one("src"), one("id")
        return 200, "application/json", b'{"error":"youtube downloads need the extractor lane"}', None, False
    if path == "/api/recommend":
        try:
            import spotify_get
            provider = spotify_get.TokenProvider()
            query = f"{one('t')} {one('a')}".strip()
            seed = spotify_get.spotify_search(provider, query, 1) if query else []
            # Search always answers with something; a hit sharing no word with
            # the track would seed a radio for an unrelated song.
            words = lambda s: set(spotify_get.norm(s).split())
            if not seed or not words(query) & words(f"{seed[0]['title']} {seed[0]['artist']}"):
                raise RuntimeError("no spotify track to seed the radio")
            recs = spotify_get.spotify_recommend(provider, seed[0]["uri"], 50, db=RADIO_DB)
            results = [{"title": t["title"], "artist": t["artist"], "dur": t.get("dur", 0),
                        "album": t.get("album") or "", "cover": cover_local(t.get("cover") or "")}
                       for t in recs]
            threading.Thread(target=_warm_worker, args=([t["cover"] for t in recs if t.get("cover")],),
                             daemon=True).start()
            return 200, "application/json", json.dumps({"results": results}).encode(), None, False
        except Exception as e:
            return 200, "application/json", json.dumps({"results": [], "error": str(e)[:200]}).encode(), None, False
    if path == "/api/spot/resolve":
        link = one("url")
        try:
            if not re.match(r"(?i)https?://\S+", link or "") or len(link) > 2000:
                raise RuntimeError("need an http(s) link")
            # Only spotify hosts get this far: resolve() follows short links
            # (spotify.link/...) by fetching them, so a bare URL must not turn
            # the server into a fetch-any-URL proxy.
            if not re.search(r"(?i)spotify\.com/|spotify\.link/", link):
                raise RuntimeError("need a spotify playlist, album, or track link")
            import spotify_get
            m = re.search(r"(?:open\.)?spotify\.com/(?:intl-[a-z]{2}/)?(playlist|album|track)/([A-Za-z0-9]+)", link)
            name, tracks = spotify_get.resolve(link)
            note_track_meta(tracks)
            # A playlist's own square image lives on the playlist, not on any
            # of its tracks, so ask Spotify for it and keep the first track's
            # album art as the fallback when that extra call fails.
            playlist_cover = spotify_get.playlist_image(link) or next(
                (t.get("cover") for t in tracks if t.get("cover")), "")
            fmt = [{"t": t["title"], "a": t["artist"], "ms": int(round(t.get("dur", 0) * 1000)),
                    "album": t.get("album") or "", "cover": cover_local(t.get("cover") or "")} for t in tracks]
            # Short links (spotify.link/...) never match the regex above, so
            # fall back to a guess from the track count rather than crashing
            # on a resolve that actually succeeded.
            kind = m.group(1) if m else ("track" if len(fmt) == 1 else "playlist")
            jr = {"type": kind, "name": name, "tracks": fmt, "count": len(fmt),
                  "total": len(fmt), "truncated": False, "partial": False,
                  "cover": cover_local(playlist_cover)}
            save_link(link, jr)
            # Warm every stored cover url now (thread + single-flight lock, so
            # the response never waits on image hosts and adds never overlap):
            # after this the sidebar/home/tile art is local, not just the
            # header. /cover/ and already-cached urls are skipped inside.
            covers = [t.get("cover") for t in tracks if t.get("cover")]
            if playlist_cover:
                covers.append(playlist_cover)
            threading.Thread(target=_warm_worker, args=(covers,), daemon=True).start()
            return 200, "application/json", json.dumps(jr).encode(), None, False
        except Exception as e:
            return 200, "application/json", json.dumps({"error": "resolve_failed", "error_description": str(e)[:200]}).encode(), None, False
    if path == "/api/spot/playlist":
        return 200, "application/json", b'{"tracks":[]}', None, False
    if path == "/api/sync":
        return _ok_json(sync_status())
    if path == "/api/links":
        slim = []
        for e in read_links():
            o = {k: e[k] for k in ("url", "name", "count", "ts") if k in e}
            if "total" in e:
                o["total"] = e["total"]
            if e.get("cover"):
                o["cover"] = cover_local(e["cover"])
            o["partial"] = bool(e.get("partial"))
            slim.append(o)
        return 200, "application/json", json.dumps({"links": slim}).encode(), None, False
    if path == "/api/links/get":
        e = find_link(one("url"))
        if not e:
            return 200, "application/json", b'{"error":"not_found"}', None, False
        result = dict(e)
        if result.get("cover"):
            result["cover"] = cover_local(result["cover"])
        result["tracks"] = [dict(t) if isinstance(t, dict) else t for t in (result.get("tracks") or [])]
        tids = None
        for t in result["tracks"]:
            if not isinstance(t, dict):
                continue
            if t.get("cover"):
                t["cover"] = cover_local(t["cover"])
            else:
                if tids is None:
                    tids = read_trackids()
                vid = tids.get(f"{t.get('t') or ''}|{t.get('a') or ''}") or ""
                if _YT_ID.fullmatch(vid):
                    t["cover"] = cover_local("https://i.ytimg.com/vi/%s/mqdefault.jpg" % vid)
        return 200, "application/json", json.dumps(result).encode(), None, False
    if path == "/api/links/contains":
        # The playback bar's save button needs "which playlists hold this
        # track?" across the whole library at once - /api/links stays slim,
        # so answer it here in one pass over links.json.
        want = one("t") + "|" + one("a")
        contains = {}
        for e in read_links():
            key = e.get("url") or e.get("name") or ""
            contains[key] = any(isinstance(t, dict) and
                                (str(t.get("t") or "") + "|" + str(t.get("a") or "")) == want
                                for t in (e.get("tracks") or []))
        return 200, "application/json", json.dumps({"contains": contains}).encode(), None, False
    if path == "/api/health":
        return 200, "application/json", json.dumps({"ok": True, "app": "kotassium", "pid": os.getpid()}).encode(), None, False
    if path == "/api/ytdl":
        _interactive_at[0] = time.time()
        try:
            return 200, "application/json", json.dumps({"job": job_start_ytdl(one("id"))}).encode(), None, False
        except Exception as e:
            return 200, "application/json", json.dumps({"error": str(e)[:200]}).encode(), None, False
    if path == "/api/loudness":
        try:
            loud = track_loudness(re.sub(r"[^A-Za-z0-9_-]", "", one("id") or ""))
        except Exception as e:
            print("[kotassium-web] loudness check failed: %s" % str(e)[:200], flush=True)
            loud = {"lufs": None, "env": []}
        return 200, "application/json", json.dumps(loud).encode(), None, False
    if path == "/api/job":
        j = job_get(one("id"))
        if not j:
            return 200, "application/json", b'{"error":"not_found"}', None, False
        # the id /api/stream can already play while this job goes on
        sid = j.get("early") or j["label"]
        e = stream_get(sid)
        j["stream"] = sid if e and not e["failed"] else None
        return 200, "application/json", json.dumps(j).encode(), None, False
    if path == "/api/nowplaying":
        return 200, "application/json", json.dumps(get_now()).encode(), None, False
    if path == "/api/update":
        return 200, "application/json", json.dumps(dict(updater.status(), rollback_available=updater.rollback_available())).encode(), None, False
    if path == "/api/manifest":
        try:
            return 200, "application/json", open(os.path.join(STATE, "manifest.json"), "rb").read(), None, False
        except Exception:
            return 200, "application/json", b"{}", None, False
    if path == "/api/trackids":
        # The durable "title|artist" -> id map, so a track that is already
        # downloaded stays downloaded: the page starts from this instead of
        # searching for it again. Entries whose file is gone are dropped here
        # rather than handed out, so a stale id cannot point at nothing.
        have = library_ids()
        known = {k: v for k, v in read_trackids().items() if v in have}
        return 200, "application/json", json.dumps(known).encode(), None, False
    if path == "/api/skips":
        now = time.time()
        fresh = {k: v for k, v in read_skips().items()
                 if isinstance(v, dict) and now - float(v.get("at") or 0) < SKIP_TTL}
        return 200, "application/json", json.dumps(fresh).encode(), None, False
    if path == "/api/cover/index":
        # The page keeps its url -> file map in memory only, so every reload
        # used to re-learn each thumbnail from the remote CDN - and a view
        # that rendered before it learned showed the raw URL. Hand back the
        # durable map so the page can resolve known covers on first paint.
        try:
            with open(COVERS_JSON) as fh:
                m = json.load(fh)
        except Exception:
            m = {}
        return 200, "application/json", json.dumps(m).encode(), None, False
    if path == "/api/cache":
        return _ok_json(dict(cache_stats(), bg=bg_status()))
    if path == "/api/library":
        out = []
        for f in sorted(os.listdir(LIB)):
            name = track_name(f)
            if name:
                out.append({"name": name, "size": os.path.getsize(os.path.join(LIB, f))})
        return 200, "application/json", json.dumps({"library": out}).encode(), None, False
    if path.startswith("/lib/"):
        base = os.path.basename(urllib.parse.unquote(path[5:]))
        f = os.path.join(LIB, base)
        # on-demand preview clip generation
        if (not os.path.exists(f)) and "_preview." in base:
            vid = base.split("_preview.", 1)[0]
            src = track_path(vid)
            if src and FFMPEG:
                try:
                    run_proc([FFMPEG, "-y", "-i", src, "-t", "5", "-c", "copy", f],
                             timeout=60, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                except Exception:
                    pass
            if src and not os.path.exists(f):
                # No ffmpeg (Android), or the clip could not be cut: point the
                # player straight at the full track instead of a 404.
                return 302, None, b"", {"Location": "/lib/" + urllib.parse.quote(os.path.basename(src))}, False
        if os.path.exists(f):
            ctype = AUDIO_TYPES.get(audio_ext(base), "application/octet-stream")
            size = os.path.getsize(f)
            rng = (hdr.get("Range") or "").replace("bytes=", "")
            start, end = 0, size - 1
            code = 200
            extra = {"Accept-Ranges": "bytes"}
            if rng and "-" in rng:
                s, e = (rng.split("-") + [""])[:2]
                if s:
                    start = int(s)
                if e:
                    end = min(int(e), size - 1)
                start = max(0, min(start, size - 1))
                code = 206
                extra["Content-Range"] = "bytes %d-%d/%d" % (start, end, size)
            end = min(end, size - 1)
            with open(f, "rb") as fh:
                fh.seek(start)
                body = fh.read(end - start + 1)
            return code, ctype, body, extra, False
        return 404, "text/plain", b"nope", None, False
    if path == "/api/mtime":
        try:
            return 200, "application/json", json.dumps({"mtime": os.path.getmtime(os.path.join(BASE, "web", "index.html"))}).encode(), None, False
        except Exception:
            return 200, "application/json", b'{"mtime":0}', None, False
    return 404, "text/plain", b"nope", None, False

def login_page(error="", next_url="/"):
    msg = ('<p class=err>%s</p>' % error) if error else ""
    return ("""<!doctype html><html><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>Kotassium</title><style>
*{box-sizing:border-box}body{margin:0;height:100vh;display:grid;place-items:center;
background:#121212;color:#fff;font:14px system-ui,sans-serif}
form{background:#181818;border:1px solid #ffffff1f;border-radius:12px;padding:28px;
width:min(360px,90vw);display:flex;flex-direction:column;gap:12px}
h1{font-size:18px;margin:0 0 4px}p{margin:0;color:#b3b3b3;font-size:13px}
input{background:#242424;border:1px solid #ffffff26;color:#fff;border-radius:8px;
padding:10px 12px;font:inherit}
button{background:#1ed760;color:#000;border:0;border-radius:999px;padding:10px;
font:inherit;font-weight:700;cursor:pointer}
.err{color:#ff6b6b}</style></head><body>
<form method=post action=/login>
<h1>Kotassium</h1><p>This library is private. Enter the family password.</p>{MSG}
<input type=hidden name=next value="{NEXT}">
<input type=password name=password placeholder=Password autofocus autocomplete=current-password>
<button type=submit>Open library</button>
</form></body></html>""").replace("{MSG}", msg).replace("{NEXT}", html.escape(next_url, quote=True))


def safe_next(value):
    """Only local paths: `next` comes from the URL and must not become an
    open redirect."""
    value = (value or "").strip()
    if not value.startswith("/") or value.startswith("//"):
        return "/"
    return value


class H(BaseHTTPRequestHandler):
    def _send(self, code, ctype, body, extra=None):
        self._code = code
        self.send_response(code)
        if ctype:
            self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _stream(self, vid, whole=False):
        """Send a download that may still be running, as fast as it arrives."""
        e = stream_get(vid)
        while whole and e and not e["complete"] and not e["failed"] \
                and time.time() - e["used"] < STREAM_STALL:
            time.sleep(0.05)        # a seek: every byte has to be here first
            e = stream_get(vid)
        fh = stream_open(e) if e else None
        if not fh:
            return self._send(404, "text/plain", b"no such stream")
        with fh:
            size = e["total"]
            want = byte_range(self.headers.get("Range"), size)
            if not want:
                return self._send(416, "text/plain", b"", {"Content-Range": "bytes */%d" % size})
            pos, end = want
            self._code = 206 if self.headers.get("Range") else 200
            self.send_response(self._code)
            self.send_header("Content-Type", AUDIO_TYPES.get(audio_ext(e["path"]), "audio/mp4"))
            # WebKitGTK opens without a Range and, once it knows the size,
            # reads the tail of the file before playing a note - which for a
            # running download means waiting for all of it. Tell it neither
            # the size nor that ranges work, and it plays front to back; to
            # seek, the page reopens the finished file with whole=1. Chrome
            # and Safari ask for a range at once and only ever read forward.
            plain = self._code == 200 and not (whole and e["complete"])
            self.send_header("Accept-Ranges", "none" if plain else "bytes")
            self.send_header("Cache-Control", "no-store")
            if not plain:
                self.send_header("Content-Length", str(end - pos + 1))
            if self._code == 206:
                self.send_header("Content-Range", "bytes %d-%d/%d" % (pos, end, size))
            self.close_connection = True
            fh.seek(pos)
            last = time.time()
            try:
                self.end_headers()
                while pos <= end:
                    e = stream_get(vid) or {"failed": True, "complete": True}
                    data = fh.read(min(65536, end - pos + 1))
                    if data:
                        self.wfile.write(data)
                        pos += len(data)
                        last = time.time()
                        stream_update(vid, used=last)
                    elif e["complete"] or e["failed"] or time.time() - last > STREAM_STALL:
                        break
                    else:
                        time.sleep(0.05)
            except OSError:
                pass        # the player went away: a seek or another song

    def _authed(self):
        if not AUTH:
            return True
        try:
            jar = http.cookies.SimpleCookie(self.headers.get("Cookie") or "")
            morsel = jar.get("kot_session")
            return bool(morsel) and hmac.compare_digest(morsel.value, SESSION)
        except Exception:
            return False

    def _guard(self, mutating):
        """Reject DNS-rebinding hosts, cross-origin writes and, when a
        password is configured, requests without a session cookie."""
        if not host_allowed(self.headers.get("Host")):
            return "forbidden host"
        if mutating and not origin_allowed(self.headers.get("Origin"), self.headers.get("Host")):
            return "forbidden origin"
        if not self._authed():
            path = urllib.parse.urlsplit(self.path).path
            if not any(path == p or (p.endswith("/") and path.startswith(p))
                       for p in PUBLIC_PATHS):
                return "auth"
        return None

    def _handle_login(self, raw):
        ip = self.client_address[0]
        form = urllib.parse.parse_qs(raw.decode("utf-8", "replace"), keep_blank_values=True)
        nxt = safe_next((form.get("next") or ["/"])[0])
        if login_blocked(ip):
            return self._send(429, "text/html; charset=utf-8",
                              login_page("Too many attempts - wait a minute.", nxt).encode())
        given = (form.get("password") or [""])[0]
        if not hmac.compare_digest(given.encode(), PASSWORD.encode()):
            login_note(ip, False)
            return self._send(401, "text/html; charset=utf-8",
                              login_page("Wrong password.", nxt).encode())
        login_note(ip, True)
        # A tunnel terminates TLS and forwards plain HTTP, so the cookie is
        # Secure whenever a proxy is in front, whether or not it says so.
        secure = ((self.headers.get("X-Forwarded-Proto") or "").lower() == "https"
                  or _hostname(self.headers.get("Host")) in EXTRA_HOSTS)
        cookie = "kot_session=%s; Path=/; HttpOnly; SameSite=Lax; Max-Age=2592000%s" % (
            SESSION, "; Secure" if secure else "")
        self._send(303, "text/plain", b"", {"Location": nxt, "Set-Cookie": cookie})

    def do_GET(self):
        try:
            bad = self._guard(False)
            if bad == "auth":
                path = urllib.parse.urlsplit(self.path).path
                if path.startswith(("/api/", "/lib/", "/cover/")):
                    return self._send(401, "application/json", b'{"error":"auth"}')
                # Keep the destination (and ?desktop=1) across the login form.
                want = path + (("?" + urllib.parse.urlsplit(self.path).query)
                               if urllib.parse.urlsplit(self.path).query else "")
                return self._send(303, "text/plain", b"", {
                    "Location": "/login?next=" + urllib.parse.quote(want, safe="")})
            if bad:
                return self._send(403, "text/plain", bad.encode())
            parts = urllib.parse.urlsplit(self.path)
            if parts.path == "/api/stream":
                q = urllib.parse.parse_qs(parts.query)
                vid = (q.get("id") or [""])[0]
                return self._stream(re.sub(r"[^A-Za-z0-9_-]", "", vid), "whole" in q)
            hls = re.match(r"/api/hls/([A-Za-z0-9_-]+)(?:\.m3u8|/(\d{1,5})\.aac)$", parts.path)
            if hls:
                vid, n = hls.groups()
                body = hls_playlist(vid) if n is None else hls_segment(vid, int(n))
                if not body:
                    return self._send(404, "text/plain", b"no such stream")
                return self._send(200, "application/vnd.apple.mpegurl" if n is None else "audio/aac",
                                  body, {"Cache-Control": "no-store"})
            code, ctype, body, extra, _ = handle(parts.path, parts.query, self.headers)
            self._send(code, ctype, body, extra)
        except Exception:
            try:
                self.wfile.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            except Exception:
                pass

    def do_POST(self):
        try:
            bad = self._guard(True)
            if bad == "auth":
                return self._send(401, "application/json", b'{"error":"auth"}')
            if bad:
                return self._send(403, "text/plain", bad.encode())
            parts = urllib.parse.urlsplit(self.path)
            n = int(self.headers.get("Content-Length", "0") or 0)
            raw = self.rfile.read(n) if n else b""
            if parts.path == "/login":
                return self._handle_login(raw)
            if parts.path == "/logout":
                self._send(303, "text/plain", b"", {
                    "Location": "/login",
                    "Set-Cookie": "kot_session=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"})
                return
            code, ctype, body, extra, _ = handle_post(parts.path, parts.query, raw, self.headers)
            self._send(code, ctype, body, extra)
        except Exception:
            try:
                self.wfile.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            except Exception:
                pass

    def log_message(self, fmt, *a):
        try:
            print("[%s] %s %s -> %s" % (time.strftime("%H:%M:%S"), self.client_address[0], self.path, getattr(self, "_code", "?")), flush=True)
        except Exception:
            pass

# ------------------------------------------------------- background cache
# Every song in a playlist is downloaded ahead of time, one at a time, so
# pressing play never waits on a search and a song that cannot be found shows
# up in Settings instead of as a failed play. It runs on desktop only:
# Android downloads in-process, holds a wake lock for each one and is often on
# mobile data. The pacing is the point - each song costs a YouTube search and
# a yt-dlp download, and YouTube answers a burst with 429s and bot checks.
BG_CACHE = os.environ.get("KOTASSIUM_CACHE", "1") != "0" and not YTDLP_INPROC
BG_FAILED = os.path.join(STATE, "cache_failed.json")
BG_GAP = (20.0, 45.0)          # seconds between songs
BG_QUIET = 20.0                # wait this long after the page searched or downloaded
BG_IDLE = 120.0                # rescan period once everything is cached
BG_RETRY = 24 * 3600           # a song nothing was found for is tried again after this
BG_RETRY_SOON = 3600           # ...and one whose download hit a passing error
BG_BACKOFF = (30 * 60, 6 * 3600)  # first and longest pause after a refusal
_RATE_MARKS = re.compile(r"429|too many requests|sign in to confirm|rate.?limit", re.I)
# A 5xx or a timeout passes within the hour, unlike a song no lane can find.
# YouTube's 403 on the media URL is not in this list: it is YouTube refusing
# this address (every video 403s at once, a song that downloaded yesterday
# included), so bg_cache_one pauses on it like on a 429.
_PASSING_MARKS = re.compile(r"HTTP Error 403|HTTP Error 5\d\d|timed out|timeout|connection", re.I)
_interactive_at = [0.0]
_bg = {"state": "off" if not BG_CACHE else "starting", "current": "",
       "missing": 0, "saved": 0, "paused_until": 0, "backoff": 0, "reason": ""}
_bg_lock = threading.Lock()


def _bg_set(**kw):
    with _bg_lock:
        _bg.update(kw)


def _read_failed():
    m = _read_json(BG_FAILED)
    return m if isinstance(m, dict) else {}


def _write_failed(m):
    with _lock:
        tmp = BG_FAILED + ".tmp"
        with open(tmp, "w") as f:
            json.dump(m, f, separators=(",", ":"))
        os.replace(tmp, BG_FAILED)


def bg_status():
    with _bg_lock:
        st = dict(_bg)
    # Only songs still missing: one that was played (or cached) since it
    # failed is not "could not be found" any more.
    missing = {playlist_sync.track_key(t) for t in bg_missing()}
    st["failed"] = [{"key": k, "error": v.get("error", ""), "at": v.get("at", 0)}
                    for k, v in sorted(_read_failed().items()) if k in missing]
    return st


def _direct_id(track):
    """The library id a row names itself, or "" when it must be searched for."""
    src, tid = track.get("source"), str(track.get("id") or "")
    if not tid:
        return ""
    if src == "newgrounds":
        return tid if tid.startswith("ng-") else "ng-" + tid
    if src in ("youtube", "soundcloud", "deezer"):
        return tid
    return ""


def bg_missing():
    """Playlist songs with no file in the library, in playlist order, once each."""
    have = library_ids()
    ids = read_trackids()
    seen, out = set(), []
    for entry in playlist_sync.materialize(load_state()):
        for t in entry.get("tracks") or []:
            key = playlist_sync.track_key(t)
            if key in seen:
                continue
            seen.add(key)
            if (_direct_id(t) or ids.get(key)) in have:
                continue
            out.append(t)
    return out


def bg_candidates(track):
    """Ids for a song YouTube does not have (pick_song handles the rest), or
    the one the row names itself. The same lanes as the page's findCandidates."""
    direct = _direct_id(track)
    if direct:
        return [direct]
    t, a = track.get("t") or "", track.get("a") or ""
    q = (a + " " + t).strip()
    dur = (float(track.get("ms") or 0)) / 1000
    ng = ng_search(q, t, a).get("results") or []
    if ng:
        return [ng[0]["id"]]
    sc = rank_videos(sc_search(q).get("results") or [], t, a, dur, fallback=True)
    return [v["id"] for v in sc[:2]]


def _bg_fetch(track, vid):
    """Download one id through the job queue, so a play of the same song at the
    same moment shares this download instead of starting a second one."""
    if track.get("source") == "deezer":
        return dz_fetch(vid)
    jid = job_start_ytdl(vid)
    while True:
        j = job_get(jid) or {"status": "error", "error": "job vanished"}
        if j["status"] == "done":
            return j["file"]
        if j["status"] == "error":
            raise RuntimeError(j.get("error") or "download failed")
        time.sleep(1)


def bg_cache_one(track):
    """Cache one song and remember which id it was saved under. Raises
    RateLimited when YouTube refused, RuntimeError when nothing worked."""
    key = playlist_sync.track_key(track)
    if not _direct_id(track):
        try:
            pick = pick_song(track, lambda vid: _bg_fetch(track, vid),
                             stop=(_RATE_MARKS, _PASSING_MARKS))
        except RateLimited:
            raise
        except Exception as e:
            why = str(e)[:160]
            if _RATE_MARKS.search(why) or "HTTP Error 403" in why:
                raise RateLimited(why) from None
            if why == NO_MATCH:     # the lanes below cannot do better
                raise
            if why != "no source found":
                # The pick is fine and the next candidate is a worse match:
                # retry this one later rather than cache the wrong recording.
                raise RuntimeError(why) from None
        else:
            remember_pick(key, pick)
            return pick["id"]
    try:
        ids = bg_candidates(track)
    except RateLimited:
        raise
    except Exception as e:
        raise RuntimeError("search failed: %s" % str(e)[:120]) from None
    if not ids:
        raise RuntimeError("no source found")
    last = ""
    for vid in ids:
        try:
            _bg_fetch(track, vid)
        except Exception as e:
            last = str(e)[:160]
            youtube = track.get("source") != "deezer" and not vid.startswith(("ng-", "sc-"))
            if _RATE_MARKS.search(last) or (youtube and "HTTP Error 403" in last):
                raise RateLimited(last) from None
            if _PASSING_MARKS.search(last):
                # The pick is fine and the next candidate is a worse match:
                # retry this one later rather than cache the wrong recording.
                raise RuntimeError(last) from None
            continue
        if not _direct_id(track):
            with _lock:
                m = read_trackids()
                m[key] = vid
                write_trackids(m)
        return vid
    raise RuntimeError(last or "download failed")


BG_RECHECK = 24 * 3600         # an unsure pick gets another look after this


def bg_unchecked(now):
    """Playlist songs on disk whose upload was never compared with Spotify's
    preview (picked by an older version), or was picked without certainty."""
    have, ids, done = library_ids(), read_trackids(), _json_map(MATCHED)
    seen, out = set(), []
    for entry in playlist_sync.materialize(load_state()):
        for t in entry.get("tracks") or []:
            key = playlist_sync.track_key(t)
            vid = ids.get(key)
            if key in seen or _direct_id(t) or vid not in have or vid.startswith(("ng-", "sc-")):
                continue
            seen.add(key)
            m = done.get(key) or {}
            if m.get("id") != vid or (not m.get("sure") and now - m.get("at", 0) > BG_RECHECK):
                out.append(t)
    return out


def bg_recheck_one(track):
    """Keep the saved upload if it is this recording, else pick again. Returns
    True when YouTube was asked, so the caller spaces that out."""
    key = playlist_sync.track_key(track)
    vid = read_trackids().get(key)
    info = song_info(track)
    check = verify_upload(vid, info)
    off = abs(check.get("secs", 0) - (info.get("ms") or 0) / 1000.0) if info.get("ms") else 0
    good = check["match"] and off <= 5 and (check["distance"] < 0.25 if check.get("mix") is None
                                            else check["mix"] >= matching.SAME_MIX)
    if good and info.get("explicit") is False:
        # The preview cannot hear a swear word outside its 30s.
        cands, twin, _ = song_candidates(info)
        good = not twin or any(c["id"] == vid and c["score"] >= 8 for c in cands)
    if good or (check["match"] is None and not check.get("retry")):
        remember_pick(key, {"id": vid, "sure": True})
        return info.get("explicit") is False
    try:
        pick = pick_song(track, lambda v: _bg_fetch(track, v), stop=(_RATE_MARKS, _PASSING_MARKS))
    except RuntimeError as e:
        if str(e) != NO_MATCH:
            raise
        if check["match"] is False:     # it was another song all along
            with _lock:
                m = read_trackids()
                m.pop(key, None)
                write_trackids(m)
        raise
    if pick["id"] != vid:
        print("[kotassium-web] cache: %s: replaced %s with %s" % (key[:80], vid, pick["id"]), flush=True)
    remember_pick(key, pick)
    return True


def bg_step(now=None):
    """Cache at most one song and return how many seconds to wait before the
    next step. The caller does the waiting, so a test can drive this."""
    import random
    now = time.time() if now is None else now
    if _bg["paused_until"] > now:
        _bg_set(state="paused", current="")
        return min(_bg["paused_until"] - now, 60)
    if jobs_active() or now - _interactive_at[0] < BG_QUIET:
        return 2  # the page is resolving or downloading something itself
    failed = _read_failed()
    missing = bg_missing()
    def due(t):
        f = failed.get(playlist_sync.track_key(t))
        if not f:
            return True
        wait = BG_RETRY_SOON if _PASSING_MARKS.search(f.get("error", "")) else BG_RETRY
        return now - f.get("at", 0) > wait
    todo = [t for t in missing if due(t)]
    _bg_set(missing=len(missing))
    recheck = not todo
    if recheck:
        todo = bg_unchecked(now) if FFMPEG else []
        todo = [t for t in todo if due(t)]
    if not todo:
        _bg_set(state="idle", current="")
        return BG_IDLE
    track = todo[0]
    key = playlist_sync.track_key(track)
    _bg_set(state="working", current=key)
    try:
        if recheck:
            asked = bg_recheck_one(track)
        else:
            bg_cache_one(track)
    except Exception as e:
        if recheck and (isinstance(e, RateLimited) or _RATE_MARKS.search(str(e))
                        or "HTTP Error 403" in str(e)):
            e = RateLimited(str(e)[:160])
        if not isinstance(e, RateLimited):
            failed[key] = {"at": int(now), "error": str(e)[:160]}
            _write_failed(failed)
            _bg_set(current="")
            return random.uniform(*BG_GAP)
        backoff = min(_bg.get("backoff", 0) * 2 or BG_BACKOFF[0], BG_BACKOFF[1])
        _bg_set(state="paused", current="", backoff=backoff, paused_until=now + backoff,
                reason=str(e)[:160])
        print("[kotassium-web] cache: youtube refused (%s); pausing %d min"
              % (str(e)[:80], backoff // 60), flush=True)
        return min(backoff, 60)
    else:
        if key in failed:
            failed.pop(key)
            _write_failed(failed)
        with _bg_lock:
            _bg["backoff"] = 0
            if not recheck:
                _bg["saved"] += 1
                _bg["missing"] = max(0, _bg["missing"] - 1)
    _bg_set(current="")
    if recheck and not asked:
        return 5
    return random.uniform(*BG_GAP)


def _bg_loop():
    while True:
        try:
            wait = bg_step()
        except Exception as e:
            print("[kotassium-web] cache loop: %s" % str(e)[:160], flush=True)
            wait = BG_IDLE
        time.sleep(wait)

def make_server(host="0.0.0.0", port=PORT):
    """Build (but do not start) the HTTP server. Import-safe for desktop.py."""
    srv = ThreadingHTTPServer((host, port), H)
    warm_ytdlp()
    repair_dash_library()
    sweep_raw()
    return srv

def warm_ytdlp():
    """Run yt-dlp once in the background at launch. After an install or an
    update macOS scans its libraries on first use (~17s); paying that here
    keeps it off the first song someone plays."""
    if YTDLP and not YTDLP_INPROC:
        def run():
            try:
                run_proc(YTDLP + ["--version"], timeout=120,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except Exception:
                pass
        threading.Thread(target=run, daemon=True).start()

_local_server = None
_local_lock = threading.Lock()

def serve_local(port=PORT):
    """Start the server on loopback in a background thread and return the port.

    This is what the Android shell calls: same page, same server, no window
    manager and no shell loop to block. Calling it twice is a no-op, so an
    activity restart does not fight over the port.
    """
    global _local_server
    with _local_lock:
        if _local_server is None:
            updater.configure_tls()
            _local_server = make_server("127.0.0.1", port)
            threading.Thread(target=_local_server.serve_forever, daemon=True).start()
            sync_boot()
        return _local_server.server_address[1]

def main(argv=None):
    updater.configure_tls()
    ap = argparse.ArgumentParser(description="Kotassium local server")
    ap.add_argument("--host", default="0.0.0.0", help="bind address (default 0.0.0.0)")
    ap.add_argument("--port", type=int, default=PORT)
    a = ap.parse_args(argv)
    if not a.host.startswith("127.") and not a.host.startswith("::1") and a.host != "localhost":
        print("[kotassium-web] WARNING: bound to %s - anyone who can reach this port can read and delete playlists" % a.host, flush=True)
    srv = make_server(a.host, a.port)
    sync_boot()
    print("[kotassium-web] UI: " + os.path.join(BASE, "web", "index.html"))
    print("[kotassium-web] lib: " + LIB)
    print("[kotassium-web] http://%s:%d/" % (a.host, a.port), flush=True)
    if YTDLP:
        print("[kotassium-web] yt-dlp: " + " ".join(YTDLP), flush=True)
    else:
        print("[kotassium-web] yt-dlp missing - youtube full tracks disabled (deezer previews only)", flush=True)
    if not FFMPEG:
        print("[kotassium-web] ffmpeg missing - downloads and preview clips disabled", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop_children()
        srv.server_close()

if __name__ == "__main__":
    main()
