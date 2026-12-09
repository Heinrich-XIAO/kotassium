"""updater.py - self-update from GitHub Releases (macOS app bundle only).

The PKG on the release page is the same artifact this installs, so the update
path is: find the latest release tag, download the PKG for this architecture,
verify it against the published SHA256SUMS, unpack it and swap the app in
behind the scenes - one click on the download button, no further dialogs. A
detached helper waits for the quit, moves the old bundle aside as
Kotassium.app.old, renames the new one into its place and reopens it. macOS
Installer stays as the fallback for locations we cannot replace ourselves,
keeping its own confirmation.

Only runs when frozen (inside Kotassium.app). On Linux and when running from a
source checkout it reports `supported: false` and the UI hides the banner.
"""
import hashlib, json, os, plistlib, platform, re, shlex, shutil, subprocess, sys
import threading, time, urllib.error, urllib.parse, urllib.request

REPO = "Heinrich-XIAO/kotassium"
# github.com itself, not api.github.com: the anonymous REST API allows 60
# requests an hour per IP address, shared with everything else on the network,
# and running out of it showed up as "update check failed: HTTP Error 403:
# rate limit exceeded". The release page and its downloads have no such quota.
RELEASES = "https://github.com/%s/releases" % REPO
UA = "Kotassium-Updater"
SUPPORTED = sys.platform == "darwin" and bool(getattr(sys, "frozen", False))
CHECK_EVERY = 6 * 3600

_lock = threading.Lock()
_state = {"state": "idle", "pct": 0, "error": None, "available": False,
          "latest": None, "url": None, "notes": None, "checked": 0}
_worker = None
# The release the last check found, kept so the download click has everything
# it needs: the pill is offering exactly that build, and querying GitHub a
# second time when the button is pressed is one more request that can fail and
# leave the click doing nothing.
_release = None

# ---------------------------------------------------------------- paths

def app_path():
    """The .app bundle containing this process, or None when not frozen."""
    if not getattr(sys, "frozen", False):
        return None
    return os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(sys.executable))))


def current_version():
    app = app_path()
    if app:
        try:
            with open(os.path.join(app, "Contents", "Info.plist"), "rb") as f:
                return str(plistlib.load(f).get("CFBundleShortVersionString") or "0")
        except Exception:
            pass
    return os.environ.get("KOTASSIUM_VERSION", "0")


def arch():
    m = platform.machine().lower()
    return "arm64" if m in ("arm64", "aarch64") else "x86_64"


def cache_dir():
    d = os.path.expanduser("~/Library/Caches/Kotassium/update")
    os.makedirs(d, exist_ok=True)
    return d


def can_install():
    """True if this copy can update through Installer from a normal app path."""
    app = app_path()
    if not app:
        return False
    if "/AppTranslocation/" in app or app.startswith("/Volumes/"):
        return False
    # The signed/elevated macOS Installer owns writes to the system Applications
    # folder; the running user need not have direct write permission there.
    if os.path.abspath(app) == "/Applications/Kotassium.app":
        return True
    return os.access(os.path.dirname(app), os.W_OK)


def previous_app_path(target=None):
    """Path where the installer keeps the last working app bundle."""
    target = target or app_path()
    return target + ".old" if target else None


def rollback_available():
    previous = previous_app_path()
    # The package installer keeps recovery beside the system Applications app.
    # Other install locations do not have a supported package rollback path.
    return bool(SUPPORTED and can_install()
                and os.path.abspath(app_path() or "") == "/Applications/Kotassium.app"
                and previous and os.path.isdir(previous))


def rollback():
    """Explain how to restore the package installer’s retained app copy."""
    if not rollback_available():
        raise RuntimeError("rollback is only available after a Kotassium package upgrade; no previous app bundle is available")
    raise RuntimeError("Quit Kotassium, then in Finder replace /Applications/Kotassium.app with /Applications/Kotassium.app.old and open it")


# ---------------------------------------------------------------- versions

def parse_version(text):
    """'v2.1.0' -> (2, 1, 0). Non-numeric suffixes are ignored."""
    nums = re.findall(r"\d+", str(text or ""))
    return tuple(int(n) for n in nums[:3]) or (0,)


def newer(latest, current):
    a, b = parse_version(latest), parse_version(current)
    n = max(len(a), len(b))
    return a + (0,) * (n - len(a)) > b + (0,) * (n - len(b))


# ---------------------------------------------------------------- TLS

_tls_configured = False
_tls_mode = None


def _fallback_ca_files():
    paths = []
    try:
        import certifi
        paths.append(certifi.where())
    except Exception:
        pass
    paths.append("/etc/ssl/cert.pem")
    return paths


def _is_py2app_ssl_env():
    """True when SSL_CERT_FILE/SSL_CERT_DIR are py2app's own __boot__.py
    defaults (Contents/Resources/openssl.ca/...) rather than a user override."""
    res = os.environ.get("RESOURCEPATH")
    if not res:
        return False
    ca_dir = os.path.join(res, "openssl.ca")
    cert_file = os.environ.get("SSL_CERT_FILE") or ""
    cert_dir = os.environ.get("SSL_CERT_DIR") or ""
    return (not cert_file or cert_file.startswith(ca_dir)) and (
        not cert_dir or cert_dir.startswith(ca_dir)
    )


def configure_tls():
    """Ensure HTTPS verification works in frozen macOS bundles and with
    Keychain-trusted CAs (such as local or corporate HTTPS proxies).

    py2app's __boot__.py points SSL_CERT_FILE at its bundled static
    openssl.ca/cert.pem (or OpenSSL looks for a missing framework cert.pem),
    which misses CAs trusted in the macOS Keychain. Delegating to truststore
    uses Security.framework directly and fixes both. Respects an explicit
    user-set SSL_CERT_FILE/SSL_CERT_DIR.
    """
    global _tls_configured, _tls_mode
    if _tls_configured:
        return _tls_mode
    _tls_configured = True
    if (os.environ.get("SSL_CERT_FILE") or os.environ.get("SSL_CERT_DIR")) and not _is_py2app_ssl_env():
        _tls_mode = "env"
        return _tls_mode
    try:
        import truststore
        truststore.inject_into_ssl()
        _tls_mode = "truststore"
        return _tls_mode
    except Exception:
        pass
    try:
        import ssl
        paths = ssl.get_default_verify_paths()
        if paths.cafile or paths.capath:
            _tls_mode = "system"
            return _tls_mode
    except Exception:
        pass
    for candidate in _fallback_ca_files():
        if candidate and os.path.isfile(candidate):
            os.environ["SSL_CERT_FILE"] = candidate
            _tls_mode = "cafile"
            return _tls_mode
    _tls_mode = "missing"
    return _tls_mode


# ---------------------------------------------------------------- GitHub

# github.com answers a 502/503/504 now and then for a few seconds, and a check
# that gave up on the first one put "update check failed: HTTP Error 502: Bad
# Gateway" in the pill although the next request would have worked. Server-side
# and network failures are retried with a short backoff; a 4xx is an answer
# (no such release, refused), so it is raised at once.
RETRY_WAITS = (1, 3)


def _transient(e):
    if isinstance(e, urllib.error.HTTPError):
        return e.code >= 500 or e.code == 429
    return isinstance(e, (urllib.error.URLError, TimeoutError, ConnectionError))


def _retrying(fn, *args, **kwargs):
    for wait in RETRY_WAITS + (None,):
        try:
            return fn(*args, **kwargs)
        except Exception as e:
            if wait is None or not _transient(e):
                raise
            time.sleep(wait)


def _get(url, timeout=15):
    configure_tls()
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def latest_tag(timeout=15):
    """The newest release's tag, read from where /releases/latest redirects."""
    configure_tls()
    req = urllib.request.Request(RELEASES + "/latest", headers={"User-Agent": UA},
                                 method="HEAD")
    try:
        urllib.request.build_opener(_NoRedirect).open(req, timeout=timeout).close()
    except urllib.error.HTTPError as e:
        if not 300 <= e.code < 400:
            raise
        loc = e.headers.get("Location") or ""
        if "/releases/tag/" in loc:
            return urllib.parse.unquote(loc.rsplit("/releases/tag/", 1)[1])
    raise RuntimeError("no published release")


def release_from_sums(tag, sums_text):
    """A release in the shape the rest of this module reads, built from the
    tag and its SHA256SUMS, which names every asset publish-release.sh
    attaches (and is uploaded together with each of them)."""
    base = "%s/download/%s/" % (RELEASES, urllib.parse.quote(tag))
    names = [line.split()[1].lstrip("*") for line in sums_text.splitlines()
             if len(line.split()) == 2]
    return {"tag_name": tag, "html_url": "%s/tag/%s" % (RELEASES, urllib.parse.quote(tag)),
            "assets": [{"name": n, "browser_download_url": base + urllib.parse.quote(n)}
                       for n in names + ["SHA256SUMS"]]}


def latest_release():
    tag = _retrying(latest_tag)
    sums = _retrying(_get, "%s/download/%s/SHA256SUMS" % (RELEASES, urllib.parse.quote(tag)))
    return release_from_sums(tag, sums.decode("utf-8", "replace"))


def asset_for(release, machine=None):
    """The .pkg for this architecture, plus the checksum file if published."""
    machine = machine or arch()
    pkg = None
    for a in release.get("assets") or []:
        name = a.get("name") or ""
        if not name.endswith(".pkg"):
            continue
        if machine in name:
            pkg = a
            break
    sums = None
    for a in release.get("assets") or []:
        if (a.get("name") or "").upper().startswith("SHA256SUMS"):
            sums = a
            break
    return pkg, sums


def check():
    """Fetch the latest release and update the shared state."""
    global _release
    with _lock:
        _state.update(state="checking", error=None)
    try:
        rel = latest_release()
        tag = rel.get("tag_name") or ""
        package, _ = asset_for(rel)
        avail = newer(tag, current_version()) and bool(package)
        with _lock:
            if avail:
                _release = rel
            _state.update(state="idle", latest=tag.lstrip("v"), url=rel.get("html_url"),
                          notes=(rel.get("body") or "")[:2000], available=avail,
                          checked=int(time.time()), error=None if package else
                          "no build for this Mac in %s" % (tag or "the latest release"))
    except Exception as e:
        with _lock:
            _state.update(state="idle", available=False, latest=None,
                          error="update check failed: %s" % e)
    return status()


def status():
    with _lock:
        s = dict(_state)
    s.update(supported=SUPPORTED, version=current_version(), can_install=can_install(),
             arch=arch())
    return s


# ---------------------------------------------------------------- download

def parse_checksums(text, name):
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].lstrip("*") == name:
            return parts[0].lower()
    return None


def _checksum(sums_asset, package_name):
    if not sums_asset:
        return None
    try:
        text = _get(sums_asset["browser_download_url"]).decode("utf-8", "replace")
    except Exception:
        return None
    return parse_checksums(text, package_name)


PACKAGE_SUFFIXES = (".pkg", ".dmg", ".part")


def prune_cache(keep=None):
    """Delete downloaded installers other than `keep` from the cache dir.

    Every release is saved under its own versioned name, so without this each
    update left its ~300 MB package behind for good.
    """
    d = cache_dir()
    for name in os.listdir(d):
        path = os.path.join(d, name)
        if name.endswith(PACKAGE_SUFFIXES) and path != keep and os.path.isfile(path):
            try:
                os.unlink(path)
            except OSError:
                pass


def download(asset, sums_asset=None, progress=None):
    """Download an asset to the cache dir, verify it, return its path."""
    configure_tls()
    prune_cache()
    name = asset["name"]
    dest = os.path.join(cache_dir(), name)
    tmp = dest + ".part"
    want = _checksum(sums_asset, name)
    h = hashlib.sha256()
    got = 0
    req = urllib.request.Request(asset["browser_download_url"],
                                 headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=60) as r, open(tmp, "wb") as f:
        total = int(asset.get("size") or r.headers.get("Content-Length") or 0)
        while True:
            chunk = r.read(1 << 18)
            if not chunk:
                break
            f.write(chunk)
            h.update(chunk)
            got += len(chunk)
            if progress and total:
                progress(min(99, int(got * 100 / total)))
    if want and h.hexdigest() != want:
        os.unlink(tmp)
        raise RuntimeError("checksum mismatch for %s" % name)
    if total and got != total:
        os.unlink(tmp)
        raise RuntimeError("short download for %s (%d/%d bytes)" % (name, got, total))
    os.replace(tmp, dest)
    if progress:
        progress(100)
    return dest


# ---------------------------------------------------------------- install

def failure_path():
    """Where the swap helper writes a reason when something goes wrong."""
    return os.path.join(cache_dir(), "install-failed.txt")


def log_path():
    """Every update attempt appends what it did here."""
    return os.path.join(cache_dir(), "install.log")


def log(text):
    """Append one line to the update log; logging never breaks an update."""
    try:
        with open(log_path(), "a", encoding="utf-8") as f:
            f.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), text))
    except OSError:
        pass


def ensure_runnable(bundle):
    """Give the bundle's executables their exec bit back; return the names.

    Unpacking the package is not guaranteed to carry the file modes out of
    it, and a bundle whose Contents/MacOS/Kotassium is 0644 is one the swap
    helper is right to refuse: an update that downloaded perfectly well then
    dies at the last step with nothing useful to say. Restoring the bit is
    enough for such a bundle to run, so it happens here instead of failing.
    """
    macos = os.path.join(bundle, "Contents", "MacOS")
    try:
        names = sorted(os.listdir(macos))
    except OSError:
        return []
    fixed = []
    for name in names:
        path = os.path.join(macos, name)
        if not os.path.isfile(path) or os.access(path, os.X_OK):
            continue
        try:
            os.chmod(path, 0o755)
            fixed.append(name)
        except OSError:
            pass
    if fixed:
        log("restored the executable bit on %s" % ", ".join(fixed))
    return fixed


def take_failure():
    """Read and clear a swap failure reported by the helper (None if none)."""
    try:
        with open(failure_path(), "r", encoding="utf-8", errors="replace") as f:
            text = f.read().strip()
        os.unlink(failure_path())
        return text or None
    except OSError:
        return None


def can_swap():
    """True when this app can be replaced in place, without macOS Installer.

    The helper renames bundles as the logged-in user, so only the folder
    holding the app has to be writable (/Applications is group-admin
    writable, which covers every copy a PKG install produced) - the bundle's
    own ownership never matters, because nothing is deleted in place or
    copied over it. Translocated and disk-image copies still need the
    installer.
    """
    app = app_path()
    if not app:
        return False
    if "/AppTranslocation/" in app or app.startswith("/Volumes/"):
        return False
    return os.access(os.path.dirname(app), os.W_OK)


def _bundle_in(root):
    """The Kotassium.app inside an unpacked package, whatever its layout."""
    for dirpath, _dirs, _files in os.walk(root):
        if (os.path.basename(dirpath).endswith(".app") and
                os.path.isfile(os.path.join(dirpath, "Contents", "MacOS",
                                            "Kotassium"))):
            return dirpath
    return None


def _payload_cmd(payload, dest):
    """Shell pipeline unpacking a package Payload (cpio) into dest."""
    with open(payload, "rb") as f:
        head = f.read(2)
    if head == b"\x1f\x8b":      # gzip, what pkgbuild writes
        return ["/bin/sh", "-c",
                '/usr/bin/gzip -dc "$1" | (cd "$2" && /usr/bin/cpio -idm)',
                "sh", payload, dest]
    if head == b"07":            # already a bare cpio archive
        return ["/bin/sh", "-c", '(cd "$2" && /usr/bin/cpio -idm) < "$1"',
                "sh", payload, dest]
    raise RuntimeError("unsupported package payload for %s"
                       % os.path.basename(payload))


def stage_app(package, dest=None):
    """Unpack Kotassium.app from a verified package into the cache dir.

    No root and no Installer: pkgutil expands the package the way the
    installer would and the bundle is moved out as plain files. Raises when
    the package cannot be unpacked, which sends install() to macOS Installer.
    """
    dest = dest or os.path.join(cache_dir(), "Kotassium.new.app")
    work = dest + ".work"
    shutil.rmtree(work, ignore_errors=True)
    os.makedirs(work)
    try:
        expanded = os.path.join(work, "expanded")
        bundle = None
        try:
            subprocess.run(["/usr/sbin/pkgutil", "--expand-full", package,
                            expanded], check=True, capture_output=True,
                           stdin=subprocess.DEVNULL)
            bundle = _bundle_in(expanded)
        except (OSError, subprocess.CalledProcessError):
            bundle = None
        if bundle is None:
            # Older macOS has no --expand-full: expand the package and unpack
            # its payload ourselves (gzip-compressed cpio, what pkgbuild writes).
            shutil.rmtree(expanded, ignore_errors=True)
            subprocess.run(["/usr/sbin/pkgutil", "--expand", package, expanded],
                           check=True, capture_output=True,
                           stdin=subprocess.DEVNULL)
            for dirpath, _dirs, files in os.walk(expanded):
                if "Payload" in files:
                    payload = os.path.join(dirpath, "Payload")
                    break
            else:
                raise RuntimeError("no payload in %s" % os.path.basename(package))
            payload_dir = os.path.join(work, "payload")
            os.makedirs(payload_dir)
            subprocess.run(_payload_cmd(payload, payload_dir),
                           check=True, capture_output=True,
                           stdin=subprocess.DEVNULL)
            bundle = _bundle_in(payload_dir)
        if bundle is None:
            raise RuntimeError("no Kotassium.app inside %s"
                               % os.path.basename(package))
        shutil.rmtree(dest, ignore_errors=True)
        shutil.move(bundle, dest)
        ensure_runnable(dest)
        return dest
    finally:
        shutil.rmtree(work, ignore_errors=True)


def swap_script(new_app, target=None, package=None):
    """Shell that finishes the update once this process is gone.

    The helper runs detached: it waits for the quit, parks the current app as
    Kotassium.app.old (the copy the recovery panel restores), moves the staged
    bundle into its place, reopens it and reports any failure into the cache so
    the next launch can show why the update did not happen. The quit itself is
    not left to chance: an app that has not left within a few seconds is asked
    to go, then made to, so the update never stalls waiting for someone to act.

    The old app is renamed aside rather than deleted and the new one renamed
    in rather than copied over it. A PKG install leaves the bundle root-owned:
    deleting that in place fails for the logged-in user, and copying over the
    files it cannot write is what used to end the update with "could not
    install the update". A rename only needs the write bit on the folder
    holding the app, which is exactly what can_swap() asks for.

    Every step writes to install.log, and a failure carries the failing
    command's own message into the report: "could not install the update" on
    its own says nothing about what to fix. When even a rename is impossible
    the verified package goes to macOS Installer, which runs as root and can
    finish an update this helper is not allowed to make.
    """
    target = target or (app_path() or "/Applications/Kotassium.app")
    quote = shlex.quote
    return (r'''#!/bin/sh
# Kotassium silent update - generated by updater.py, runs after the quit.
set -u
NEW=@NEW@
TARGET=@TARGET@
PKG=@PKG@
PREVIOUS="$TARGET.old"
FAIL=@FAIL@
LOG=@LOG@

log() { printf '%s %s\n' "$(/bin/date '+%Y-%m-%d %H:%M:%S')" "$1" >> "$LOG"; }
# A reason, not a shrug: whatever the failing command said travels with the
# report, so the app can say what went wrong instead of only that it failed.
report() { log "FAILED: $1"; printf '%s\n' "$1" > "$FAIL"; }
detail() { if [ -n "${1:-}" ]; then printf '%s' "$1"; else printf 'the command failed without a message'; fi; }

: >> "$LOG" 2>/dev/null || LOG=/dev/null
: > "$FAIL" 2>/dev/null
log "=== update as $(/usr/bin/id -un): $NEW -> $TARGET"

# 1. wait for the updater's quit request to take effect (about 15 seconds)
n=0
while /usr/bin/pgrep -x Kotassium >/dev/null 2>&1; do
    n=$((n + 1))
    if [ "$n" -ge 30 ]; then
        break
    fi
    /bin/sleep 0.5
done

# 2. it is still here: ask it to leave, then make it - nothing after the
#    download click is allowed to need a person
if /usr/bin/pgrep -x Kotassium >/dev/null 2>&1; then
    log "Kotassium is still running; terminating it"
    /bin/kill -TERM $(/usr/bin/pgrep -x Kotassium) 2>/dev/null
    m=0
    while /usr/bin/pgrep -x Kotassium >/dev/null 2>&1; do
        m=$((m + 1))
        if [ "$m" -ge 20 ]; then
            /bin/kill -KILL $(/usr/bin/pgrep -x Kotassium) 2>/dev/null
            /bin/sleep 2
            break
        fi
        /bin/sleep 0.5
    done
fi

# 3. give up only if the app genuinely cannot be stopped
if /usr/bin/pgrep -x Kotassium >/dev/null 2>&1; then
    report "Kotassium did not quit, so the update was not installed"
    exit 1
fi

# 4. never put a bundle we cannot open into place - and restore the exec bit
#    that unpacking the package can drop instead of failing over it
APP_BIN="$NEW/Contents/MacOS/Kotassium"
if [ ! -f "$APP_BIN" ]; then
    report "the downloaded update is missing its app bundle"
    exit 1
fi
if [ ! -x "$APP_BIN" ]; then
    /bin/chmod 755 "$APP_BIN" 2>/dev/null
    log "restored the executable bit on the staged app"
fi
if [ ! -x "$APP_BIN" ]; then
    report "the downloaded update cannot start ($(/bin/ls -ld "$APP_BIN" 2>&1))"
    exit 1
fi

# 5. both renames need the folder holding the app to be writable. When it is
#    not, root-run Installer is the only way in: hand it the verified package
#    instead of ending with nothing to show for the download.
HOLD=$(/usr/bin/dirname "$TARGET")
if [ ! -w "$HOLD" ]; then
    if [ -n "$PKG" ] && [ -f "$PKG" ] && /usr/bin/open -a Installer "$PKG" >/dev/null 2>&1; then
        log "$HOLD is not writable; macOS Installer is finishing the update"
        exit 0
    fi
    report "Kotassium cannot write to $HOLD, so the update was not installed; move Kotassium to Applications and try again"
    exit 1
fi

# 6. keep the current app for "Restore previous version" (as preinstall does).
#    It is moved aside, never deleted in place: renaming needs only the write
#    bit on the folder holding it - which an admin user has even when the
#    bundle is root-owned, as a PKG install leaves it - while deleting a
#    root-owned bundle fails, leaving the copy nothing it is allowed to write.
if [ -e "$PREVIOUS" ]; then
    /bin/rm -rf "$PREVIOUS" 2>/dev/null
fi
if [ -e "$PREVIOUS" ]; then
    OUT=$(/bin/mv "$PREVIOUS" "$PREVIOUS.stale.$$" 2>&1)
    if [ -e "$PREVIOUS" ]; then
        report "could not back up the current app ($(detail "$OUT")); the update was not installed"
        exit 1
    fi
    log "parked an unremovable previous copy as $PREVIOUS.stale.$$"
fi
if [ -d "$TARGET" ]; then
    OUT=$(/bin/mv "$TARGET" "$PREVIOUS" 2>&1)
    if [ -e "$TARGET" ]; then
        report "could not back up the current app ($(detail "$OUT")); the update was not installed"
        exit 1
    fi
    log "parked the current app as $PREVIOUS"
fi

# 7. move the new bundle into the place the old one just left, putting the old
#    one back if anything about the new one is wrong
OUT=$(/bin/mv "$NEW" "$TARGET" 2>&1)
if [ -f "$TARGET/Contents/MacOS/Kotassium" ] && [ ! -x "$TARGET/Contents/MacOS/Kotassium" ]; then
    /bin/chmod 755 "$TARGET/Contents/MacOS/Kotassium" 2>/dev/null
    log "restored the executable bit on the installed app"
fi
if [ ! -x "$TARGET/Contents/MacOS/Kotassium" ]; then
    WHY=$(detail "$OUT")
    if [ -z "$OUT" ]; then
        WHY=$(/bin/ls -ld "$TARGET" "$TARGET/Contents/MacOS" 2>&1)
    fi
    /bin/rm -rf "$TARGET" 2>/dev/null
    if [ -d "$PREVIOUS" ]; then
        /bin/mv "$PREVIOUS" "$TARGET" 2>>"$LOG" || log "could not put the previous app back"
    fi
    # The same verified package can still go in through root-run Installer:
    # an update that died on the swap finishes there instead of dead-ending.
    if [ -n "$PKG" ] && [ -f "$PKG" ] && /usr/bin/open -a Installer "$PKG" >/dev/null 2>&1; then
        log "the swap failed ($WHY); macOS Installer is finishing the update"
        exit 0
    fi
    report "could not install the update: $WHY"
    exit 1
fi
/bin/rm -f "$FAIL"
log "installed $TARGET"

# The package was only kept for the Installer fallback above; the swap is done.
if [ -n "$PKG" ]; then
    /bin/rm -f "$PKG"
fi
# Copies parked by earlier updates. Root-owned ones stay; preinstall removes them.
for STALE in "$PREVIOUS".stale.*; do
    if [ -e "$STALE" ]; then
        /bin/rm -rf "$STALE" 2>/dev/null && log "removed $STALE"
    fi
done

# 8. reopen the new version
/usr/bin/open "$TARGET"
exit 0
''' .replace("@NEW@", quote(new_app))
       .replace("@TARGET@", quote(target))
       .replace("@PKG@", quote(package or ""))
       .replace("@FAIL@", quote(failure_path()))
       .replace("@LOG@", quote(log_path())))


def quit_running_app():
    """Ask the app to quit; the helper waits for the process to disappear.

    The same Apple event the package preinstall script sends, so the page and
    the server shut down before anything is replaced.
    """
    try:
        subprocess.run(["/usr/bin/osascript", "-e",
                        'tell application id "app.kotassium.desktop" to quit'],
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=15, check=False)
    except Exception:
        pass


def _watch_helper():
    """Turn a helper report into an error message while we are still alive.

    The helper only fails if the quit never took effect, in which case the
    app is still running and the page gets to say what went wrong instead of
    spinning on "installing update..." forever.
    """
    end = time.time() + 90
    while time.time() < end:
        time.sleep(1)
        text = take_failure()
        if text:
            with _lock:
                if _state.get("state") in ("installing", "ready"):
                    _state.update(state="error", error=text[:300], pct=0)
            return


def _open_installer(package):
    """Fallback: let macOS Installer own the replacement, dialogs and all."""
    log("handing %s to macOS Installer" % os.path.basename(package))
    subprocess.Popen(["/usr/bin/open", "-a", "Installer", package],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)
    with _lock:
        _state.update(state="ready", pct=100)


def install(asset, sums_asset=None):
    """Download, verify and install an update in one click.

    The package is unpacked and swapped in behind the scenes: stage the new
    bundle, hand a detached helper the replacement, quit. Only when the app
    cannot be replaced in place (read-only location, unpackable package)
    does macOS Installer take over, asking before quitting the running app.
    """
    with _lock:
        _state.update(state="downloading", pct=0, error=None)
    try:
        package = download(asset, sums_asset,
                           progress=lambda p: _state.update(pct=p))
    except Exception as e:
        with _lock:
            _state.update(state="error", error=str(e)[:300], pct=0)
        return
    with _lock:
        _state.update(state="installing", pct=100)
    staged = None
    if can_swap():
        try:
            staged = stage_app(package)
        except Exception as e:
            # Unpackable package: the reason belongs in the log, not nowhere.
            log("could not unpack %s: %s" % (os.path.basename(package), e))
            staged = None
    if staged is None:
        _open_installer(package)
        return
    try:
        script = os.path.join(cache_dir(), "swap.sh")
        with open(script, "w", encoding="utf-8") as f:
            f.write(swap_script(staged, package=package))
        os.chmod(script, 0o755)
        subprocess.Popen(["/bin/sh", script], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
        threading.Thread(target=_watch_helper, daemon=True).start()
        quit_running_app()
    except Exception as e:
        log("could not start the swap helper: %s" % e)
        with _lock:
            _state.update(state="error", error=str(e)[:300], pct=0)


def _release_for_install():
    """The release the download click should install.

    Prefers the one the last check found - that is the build the pill is
    offering - and only asks GitHub again when there is nothing usable in
    hand (first click of a session, or the app was updated since).
    """
    with _lock:
        rel = _release
    if rel:
        package, _ = asset_for(rel)
        if package and newer(rel.get("tag_name") or "", current_version()):
            return rel
    return latest_release()


def start_install():
    """Kick off an install in the background (idempotent while running)."""
    global _worker
    if not SUPPORTED:
        return status()
    if not can_install():
        raise RuntimeError("Kotassium can only update from an installed app "
                           "outside a disk image — move it to /Applications")
    with _lock:
        if _worker and _worker.is_alive():
            return dict(_state)
    rel = _release_for_install()
    package, sums = asset_for(rel)
    if not package:
        raise RuntimeError("no build for this Mac in %s" % (rel.get("tag_name") or "release"))
    # Claim the downloading state before the response goes out: the page starts
    # polling on it, and it must not race the worker thread's first statement.
    with _lock:
        _state.update(state="downloading", pct=0, error=None)
    _worker = threading.Thread(target=install, args=(package, sums), daemon=True)
    _worker.start()
    return status()


def check_async():
    """Start a release check in the background, returning the status with
    state="checking" so the page can spin while the answer is on its way.

    Never runs alongside another check (one click = one round of GitHub
    requests) and never disturbs an install in
    progress: while a download is running its own state is more interesting
    than a fresh check. A swap helper that failed after the last quit wrote
    its reason to the cache; that is reported instead of checking, so the
    user learns on the next launch why the app is still the old version.
    """
    pending = take_failure()
    with _lock:
        run = _state.get("state") not in ("checking", "downloading",
                                          "installing", "ready")
        if pending:
            _state.update(state="error", error=pending[:300], available=False)
            run = False
        elif run:
            _state.update(state="checking", error=None)
    if run:
        threading.Thread(target=check, daemon=True).start()
    return status()


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description="Kotassium updater")
    ap.add_argument("--check", action="store_true", help="print update status")
    a = ap.parse_args(argv)
    print(json.dumps(check() if a.check else status(), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
