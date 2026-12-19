#!/usr/bin/env python3
"""desktop.py - Kotassium in a native window (Linux + macOS).

Starts the existing local server on loopback and shows web/index.html in a
native webview (WebKitGTK on Linux, WKWebView on macOS) via pywebview. The web
edition (`serve_web.py`) is unchanged; this file is only a shell plus the OS
integration that a browser tab cannot do:

  * MPRIS v2 on Linux (media keys, GNOME media widget, lock screen)
  * track-change notifications (notify-send / osascript)
  * a single instance and remembered window geometry
  * macOS: the native title bar folded into the page's top bar
    (Spotify-style, see titlebar_macos)

The page reports what it is playing to the server (/api/nowplaying); this
process polls that and feeds the OS. Media-key presses are queued to a worker
thread because calling evaluate_js on the GTK main loop would deadlock.
"""
import argparse, json, os, queue, sys, threading, time, urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))

# A macOS build may reuse the bundle py2app produced last time (build-macos.sh),
# and py2app compiles the modules it packages rather than leaving them loose, so
# the ones it holds are from an older commit. This build's copies go to app/ and
# have to win: both entries go to the front of sys.path, app/ first. On a source
# checkout and a full py2app build app/ does not exist and this only puts BASE
# back where the interpreter already had it.
_FRESH = os.path.join(BASE, "app")
_OUR_PATH = [_FRESH, BASE] if os.path.isdir(_FRESH) else [BASE]
for _entry in _OUR_PATH:
    while _entry in sys.path:
        sys.path.remove(_entry)
sys.path[:0] = _OUR_PATH

import serve_web
import notify as notify_mod
import updater

STATE = serve_web.STATE
WIN_FILE = os.path.join(STATE, "window.json")
LOCK_FILE = os.path.join(STATE, "desktop.lock")
# MPRIS command -> method of the page's window.kotassium.
MEDIA_KEYS = {"playpause": "toggle", "play": "play", "pause": "pause",
              "next": "next", "previous": "previous", "stop": "pause"}
DEFAULT_PORT = serve_web.PORT
DEFAULT_SIZE = (1200, 800)
MIN_SIZE = (900, 600)
IS_LINUX = sys.platform.startswith("linux")
IS_MAC = sys.platform == "darwin"


def health(port, timeout=0.5):
    """True if a Kotassium server answers on this loopback port."""
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/api/health" % port, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace")).get("app") == "kotassium"
    except Exception:
        return False


def acquire_lock():
    """Single instance. Returns an open lock file, or None if already running."""
    import fcntl
    fh = open(LOCK_FILE, "a+")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    fh.seek(0)
    fh.truncate()
    fh.write(str(os.getpid()))
    fh.flush()
    return fh


def load_geometry():
    try:
        g = json.load(open(WIN_FILE))
        return {k: int(g[k]) for k in ("width", "height", "x", "y")
                if isinstance(g.get(k), int)}
    except Exception:
        return {}


def save_geometry(w):
    try:
        g = {}
        for k in ("width", "height", "x", "y"):
            v = getattr(w, k, None)
            if isinstance(v, int):
                g[k] = v
        if not g:
            return
        tmp = WIN_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(g, f)
        os.replace(tmp, WIN_FILE)
    except Exception:
        pass


def preflight():
    """Human-readable list of missing optional dependencies."""
    missing = []
    if not serve_web.YTDLP:
        missing.append("yt-dlp (full tracks)")
    if not serve_web.FFMPEG:
        missing.append("ffmpeg (mp3 conversion + previews)")
    return missing


def selftest():
    """Report what this installation can do. Used by CI and for support."""
    from importlib.metadata import version as pkg_version

    ok = True
    print("python  %s" % sys.version.split()[0])
    print("frozen  %s" % bool(getattr(sys, "frozen", False)))
    print("base    %s" % serve_web.BASE)
    # Where the code came from. CI asserts this is the reused bundle's own
    # overlay when the build took that path, so a build cannot ship the copies
    # py2app compiled in earlier.
    print("code    %s" % os.path.dirname(os.path.abspath(serve_web.__file__)))
    for rel in ("web/index.html", "assets/kotassium.svg"):
        p = os.path.join(serve_web.BASE, rel)
        print("%-7s %s" % ("ok" if os.path.isfile(p) else "MISSING", p))
        ok = ok and os.path.isfile(p)
    try:
        import webview  # noqa: F401
        try:
            ver = pkg_version("pywebview")
        except Exception:
            ver = getattr(webview, "__version__", "unknown")
        print("webview %s" % ver)
    except Exception as e:
        ok = False
        print("webview MISSING (%s)" % e)
    if IS_MAC:
        try:
            import WebKit  # noqa: F401
            print("webkit  ok")
        except Exception as e:
            ok = False
            print("webkit  MISSING (%s)" % e)
    print("yt-dlp  %s" % (serve_web.YTDLP or "MISSING"))
    print("ffmpeg  %s" % (serve_web.FFMPEG or "MISSING"))
    tls = updater.configure_tls()
    print("tls     %s" % tls)
    if IS_MAC and getattr(sys, "frozen", False) and tls == "missing":
        ok = False
    print("update  %s" % ("supported (%s, can install: %s)" % (
        updater.current_version(), updater.can_install())
        if updater.SUPPORTED else "unavailable (not a macOS app bundle)"))
    print("remote  %s" % (normalize_url(os.environ.get("KOTASSIUM_URL") or baked_url()) or "local"))
    print("RESULT  %s" % ("ok" if ok else "incomplete"))
    return 0 if ok else 1


def normalize_url(u):
    u = (u or "").strip()
    if not u:
        return None
    if "://" not in u:
        u = "https://" + u
    return u.rstrip("/") + "/"


def baked_url():
    """A shared-server URL shipped inside the app bundle (build-macos.sh)."""
    try:
        with open(os.path.join(serve_web.BASE, "default-url.txt")) as f:
            return f.read().strip() or None
    except Exception:
        return None


def run(host, port, dev=False, no_window=False, notify_tracks=True, remote=None):
    lock = acquire_lock()
    if not lock:
        if health(port):
            print("Kotassium is already running on port %d" % port)
            return 0
        print("Another Kotassium instance holds %s" % LOCK_FILE)
        return 1

    # Configure native TLS trust before any outbound HTTPS request (updater,
    # remote server health check, or local server search/download lanes).
    updater.configure_tls()

    # The app bundle updates itself from GitHub Releases; a source checkout or
    # the Linux build reports unsupported and the UI hides it.
    if updater.SUPPORTED:
        updater.check_async()

    try:
        if remote:
            # Thin-client mode: the shared server is the product, this process
            # only owns the window (and the app's own updater).
            print("[kotassium] remote %s" % remote, flush=True)
            if no_window:
                try:
                    with urllib.request.urlopen(remote + "api/health", timeout=5) as r:
                        print("[kotassium] health: %s" % r.read().decode("utf-8", "replace")[:200])
                except Exception as e:
                    print("[kotassium] unreachable: %s" % e)
                    return 1
                return 0
            try:
                return show_window(dev=dev, notify_tracks=notify_tracks, url=remote)
            finally:
                lock.close()

        try:
            srv = serve_web.make_server(host, port)
        except OSError as e:
            if health(port):
                print("Kotassium is already running on port %d" % port)
            else:
                print("Could not bind %s:%d - %s" % (host, port, e))
            return 1

        threading.Thread(target=srv.serve_forever, daemon=True).start()
        serve_web.sync_boot()
        print("[kotassium] %s:%d  lib=%s" % (host, port, serve_web.LIB), flush=True)

        try:
            if no_window:
                while True:
                    time.sleep(3600)
            return show_window(port, dev, notify_tracks)
        finally:
            srv.shutdown()
            serve_web.stop_children()
            lock.close()
    except KeyboardInterrupt:
        serve_web.stop_children()
        return 0


def relax_autoplay():
    """WebKitGTK rejects programmatic play() by default (reported as
    NotSupportedError). The preview -> full-track swap calls play() without a
    gesture, so the app must opt out. pywebview does not expose this setting.
    WKWebView (macOS) allows this after the first user gesture, so it is a
    Linux-only fix."""
    if not IS_LINUX:
        return False
    try:
        from webview.platforms.gtk import BrowserView
    except Exception:
        return False
    for _ in range(50):
        try:
            views = list(BrowserView.instances.values())
            if views:
                for b in views:
                    b.webview.get_settings().set_property(
                        "media-playback-requires-user-gesture", False)
                return True
        except Exception:
            pass
        time.sleep(0.1)
    return False


def install_macos_recovery(w, url):
    """macOS: after sleep/wake, WKWebView's WebContent/GPU subprocesses can
    die or wedge, leaving audio frozen at 0:00. Probe the page on wake and
    reload the window if it is no longer responsive."""
    if not IS_MAC:
        return None
    try:
        from AppKit import NSWorkspace, NSWorkspaceDidWakeNotification
        from Foundation import NSObject
    except Exception:
        return None

    class _WakeObserver(NSObject):
        def onWake_(self, _note):
            def check():
                time.sleep(2.0)
                try:
                    ok = w.evaluate_js("1")
                except Exception:
                    ok = None
                if ok != 1:
                    try:
                        w.load_url(url)
                    except Exception:
                        pass
            threading.Thread(target=check, daemon=True).start()

    try:
        obs = _WakeObserver.alloc().init()
        nc = NSWorkspace.sharedWorkspace().notificationCenter()
        nc.addObserver_selector_name_object_(
            obs, "onWake:", NSWorkspaceDidWakeNotification, None
        )
        return obs
    except Exception:
        return None


def start_nowplaying_watch(port, mpris, notify_tracks):
    """Poll the page's now-playing report; drive MPRIS and notifications."""
    url = "http://127.0.0.1:%d/api/nowplaying" % port
    last = {"title": None}

    def loop():
        while True:
            time.sleep(1.0)
            try:
                with urllib.request.urlopen(url, timeout=1.0) as r:
                    np = json.loads(r.read().decode("utf-8", "replace"))
            except Exception:
                continue
            try:
                if mpris:
                    mpris.update(np)
            except Exception:
                pass
            title = (np.get("t") or "").strip()
            artist = (np.get("a") or "").strip()
            if title and title != last["title"]:
                if (last["title"] is not None and notify_tracks
                        and np.get("notify_track_changes", True)
                        and np.get("state") == "playing"):
                    notify_mod.notify(title, artist or "Kotassium",
                                      icon=notify_mod.default_icon())
                last["title"] = title

    threading.Thread(target=loop, daemon=True).start()


def show_window(port=None, dev=False, notify_tracks=True, on_start=None, url=None):
    try:
        import webview
    except Exception as e:
        print("pywebview unavailable: %s" % e)
        print("Run ./setup.sh (Linux) or ./setup-macos.sh to create desktop-venv.")
        return 1

    geom = load_geometry()
    kwargs = dict(geom) if geom else {"width": DEFAULT_SIZE[0], "height": DEFAULT_SIZE[1]}
    url = normalize_url(url) if url else "http://127.0.0.1:%d/" % port
    params = []
    if not dev:
        # desktop=1 stops the page from polling /api/mtime every 2s: that
        # reload-on-change behaviour is only wanted while editing the UI.
        params.append("desktop=1")
    if params:
        url += ("&" if "?" in url else "?") + "&".join(params)
    w = webview.create_window(
        "Kotassium",
        url,
        min_size=MIN_SIZE,
        background_color="#000000",
        **kwargs
    )

    missing = preflight() if port is not None else []

    # Media keys arrive on the GTK main loop; evaluate_js there would deadlock,
    # so hand every command to a worker thread.
    cmds = queue.Queue()

    def control(name):
        cmds.put(name)

    def control_worker():
        # The page's window.kotassium (web/app.jsx). Names that do not exist
        # there fail silently in evaluate_js, which is how media keys stayed
        # bound to the old page's nx()/pv() long after it was gone.
        js = {name: "window.kotassium&&kotassium.%s()" % fn for name, fn in MEDIA_KEYS.items()}
        while True:
            name = cmds.get()
            code = js.get(name)
            if not code:
                continue
            try:
                w.evaluate_js(code)
            except Exception:
                pass

    mpris = None
    if port is not None:
        # Remote mode has no local server to feed MPRIS from, so media keys
        # stay a local-mode feature for now.
        threading.Thread(target=control_worker, daemon=True).start()
        if IS_LINUX:
            try:
                from mpris_linux import MprisLinux
                mpris = MprisLinux(
                    "http://127.0.0.1:%d" % port,
                    {"playpause": lambda: control("playpause"),
                     "play": lambda: control("play"),
                     "pause": lambda: control("pause"),
                     "next": lambda: control("next"),
                     "previous": lambda: control("previous"),
                     "stop": lambda: control("stop"),
                     "quit": lambda: control("stop")},
                )
                if not mpris.conn:
                    mpris = None
            except Exception as e:
                print("[kotassium] MPRIS unavailable: %s" % e)

        start_nowplaying_watch(port, mpris, notify_tracks)

    wake_observer = [None]

    def on_loaded():
        relax_autoplay()
        if wake_observer[0] is None:
            wake_observer[0] = install_macos_recovery(w, url)
        if missing:
            try:
                w.evaluate_js("toast(%s)" % json.dumps("missing: " + ", ".join(missing)))
            except Exception:
                pass

    def on_closed():
        save_geometry(w)
        serve_web.stop_children()

    w.events.loaded += on_loaded
    w.events.closed += on_closed
    # gui is auto-detected: gtk on Linux, cocoa on macOS. Forcing "gtk" here
    # is what would break macOS. on_start is pywebview's own hook for running
    # a function once the GUI loop is up (used by tools/demo.py).
    # private_mode=True (pywebview's default) makes localStorage null, which
    # would throw away the YouTube-id cache, volume and shuffle every launch.
    # Devtools are always one right-click away: debug enables the WebKit
    # inspector (and, on Linux, the context menu pywebview disables
    # otherwise). Recent pywebview auto-opens the inspector in debug mode,
    # so suppress that where supported - normal launches must stay clean.
    # Guarded: older pywebview has no such setting (and no auto-open).
    try:
        if "OPEN_DEVTOOLS_IN_DEBUG" in webview.settings:
            webview.settings["OPEN_DEVTOOLS_IN_DEBUG"] = False
    except Exception:
        pass
    webview.start(func=on_start, debug=True, private_mode=False)
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="Kotassium desktop app")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--lan", action="store_true",
                    help="bind 0.0.0.0 so phones can connect too")
    ap.add_argument("--dev", action="store_true",
                    help="plain URL with live-reload polling (dev mode)")
    ap.add_argument("--no-window", action="store_true", help="server only")
    ap.add_argument("--no-notify", action="store_true",
                    help="don't send a notification on track change")
    ap.add_argument("--selftest", action="store_true",
                    help="print what this installation can do, then exit")
    ap.add_argument("--remote", metavar="URL",
                    help="load a shared Kotassium server instead of starting one")
    ap.add_argument("--local", action="store_true",
                    help="ignore the baked-in shared URL and run locally")
    a = ap.parse_args(argv)
    if a.selftest:
        return selftest()
    host = "0.0.0.0" if a.lan else "127.0.0.1"
    remote = None if a.local else (a.remote or os.environ.get("KOTASSIUM_URL") or baked_url())
    return run(host, a.port, dev=a.dev, no_window=a.no_window,
               notify_tracks=not a.no_notify, remote=normalize_url(remote))


if __name__ == "__main__":
    sys.exit(main())
