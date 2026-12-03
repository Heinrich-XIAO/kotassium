"""Merge core for syncing playlists between devices.

A replica is {"lists", "dead", "gone"}. Every change is a delta State built by an
op_* function; merge joins two states. Stamps only grow, so merges commute and
repeat safely, and the pruned result is canonical.
"""
import copy
import hashlib
import json
import math
import re

META_FIELDS = ("url", "name", "type", "cover", "total", "truncated", "partial")
TRACK_FIELDS = ("t", "a", "album", "cover", "id", "source", "ms")
_SPOTIFY = re.compile(r"(?:open\.)?spotify\.com/(?:intl-[a-z]{2}/)?(playlist|album|track)/([A-Za-z0-9]+)")
_COVER_PREFIXES = ("http://", "https://", "/cover/")
_MAX_STR = 2000
_MAX_STAMP = 2 ** 53
_MAX_IDENTS = 2000
_MAX_TRACKS = 20000


def empty():
    return {"lists": {}, "dead": {}, "gone": {}}


def ident(url):
    m = _SPOTIFY.search(url)
    if m:
        return f"spotify:{m.group(1)}:{m.group(2)}"
    return url.strip()


def track_key(track):
    return str(track.get("t") or "") + "|" + str(track.get("a") or "")


def canonical_json(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _meta_rank(pl):
    # A playlist without meta never beats one with meta, whatever its stamp.
    return (pl["meta"] is not None, pl["mt"], canonical_json(pl["meta"]))


def _track_rank(track):
    return (track["at"], track["pos"], canonical_json(track))


def _join(a, b):
    if a is None:
        return b
    if b is None:
        return a
    win = max(a, b, key=_meta_rank)
    tracks = dict(a["tracks"])
    for k, t in b["tracks"].items():
        if k not in tracks or _track_rank(t) > _track_rank(tracks[k]):
            tracks[k] = t
    return {"mt": win["mt"], "meta": win["meta"], "tracks": tracks}


def _prune(pl, gone, dead):
    tracks = {k: t for k, t in pl["tracks"].items() if t["at"] > max(gone.get(k, 0), dead)}
    meta, mt = pl["meta"], pl["mt"]
    if meta is not None and mt <= dead:
        meta = None
    if meta is None:
        mt = 0
        if not tracks:
            return None
    return {"mt": mt, "meta": meta, "tracks": tracks}


def _max_map(a, b):
    out = dict(a)
    for k, v in b.items():
        out[k] = max(out.get(k, v), v)
    return out


def merge(a, b):
    dead = _max_map(a["dead"], b["dead"])
    gone = {}
    for i in set(a["gone"]) | set(b["gone"]):
        stamps = {k: s for k, s in _max_map(a["gone"].get(i, {}), b["gone"].get(i, {})).items()
                  if s > dead.get(i, 0)}
        if stamps:
            gone[i] = stamps
    lists = {}
    for i in set(a["lists"]) | set(b["lists"]):
        pl = _prune(_join(a["lists"].get(i), b["lists"].get(i)), gone.get(i, {}), dead.get(i, 0))
        if pl is not None:
            lists[i] = pl
    return copy.deepcopy({"lists": lists, "dead": dead, "gone": gone})


def alive(state, ident):
    pl = state["lists"].get(ident)
    return pl is not None and pl["meta"] is not None and pl["mt"] > state["dead"].get(ident, 0)


def _visible(state, ident):
    if not alive(state, ident):
        return {}
    dead = state["dead"].get(ident, 0)
    gone = state["gone"].get(ident, {})
    return {k: t for k, t in state["lists"][ident]["tracks"].items()
            if t["at"] > max(gone.get(k, 0), dead)}


def visible_tracks(state, ident):
    tracks = [copy.deepcopy(t) for t in _visible(state, ident).values()]
    return sorted(tracks, key=lambda t: (t["pos"], t["at"], track_key(t)))


def materialize(state):
    rows = []
    for i, pl in state["lists"].items():
        if not alive(state, i):
            continue
        tracks = visible_tracks(state, i)
        entry = {**pl["meta"], "mt": pl["mt"], "ts": pl["mt"] // 1000,
                 "count": len(tracks), "tracks": tracks}
        rows.append((pl["mt"], i, entry))
    return [entry for _, _, entry in sorted(rows, key=lambda r: (-r[0], r[1]))]


def split(state):
    side = {
        "dead": copy.deepcopy(state["dead"]),
        "gone": copy.deepcopy(state["gone"]),
        "strays": {i: copy.deepcopy(pl) for i, pl in state["lists"].items() if not alive(state, i)},
    }
    return materialize(state), side


def _as_int(x):
    try:
        return int(x)
    except (TypeError, ValueError, OverflowError):
        return 0


def _pick(raw, fields):
    return {k: raw[k] for k in fields if k in raw}


def from_links(links, side):
    side = side or {}
    lists = {}
    for entry in links or []:
        if not isinstance(entry, dict) or not isinstance(entry.get("url"), str) or not entry["url"]:
            continue
        url = entry["url"]
        if "mt" in entry:
            mt = _as_int(entry["mt"])
        else:
            mt = max(1, _as_int(entry.get("ts") or 0) * 1000)
        tracks = {}
        for n, t in enumerate(entry.get("tracks") or []):
            if not isinstance(t, dict) or not str(t.get("t") or ""):
                continue
            key = track_key(t)
            if key in tracks:
                continue
            at = _as_int(t["at"]) if "at" in t else mt
            pos = t["pos"] if _number(t.get("pos")) is not None else n
            tracks[key] = {**_pick(t, TRACK_FIELDS), "at": at, "pos": pos}
        meta = {**_pick(entry, META_FIELDS), "url": url}
        i = ident(url)
        lists[i] = _join(lists.get(i), {"mt": mt, "meta": meta, "tracks": tracks})
    for i, pl in (side.get("strays") or {}).items():
        lists[i] = _join(lists.get(i), pl)
    return merge(empty(), {"lists": lists, "dead": side.get("dead") or {}, "gone": side.get("gone") or {}})


def digest(state):
    return hashlib.sha256(canonical_json(state).encode("utf-8")).hexdigest()


def clock(state, ident):
    vals = [state["dead"].get(ident, 0), *state["gone"].get(ident, {}).values()]
    pl = state["lists"].get(ident)
    if pl is not None:
        vals += [pl["mt"], *(t["at"] for t in pl["tracks"].values())]
    return max(vals, default=0)


def _next_stamp(state, ident, now):
    return max(now, clock(state, ident) + 1)


def _delta(lists=None, dead=None, gone=None):
    return {"lists": lists or {}, "dead": dead or {}, "gone": gone or {}}


def op_save(state, url, entry, now):
    i = ident(url)
    stamp = _next_stamp(state, i, now)
    tracks = {}
    for pos, t in enumerate(entry.get("tracks") or []):
        if not isinstance(t, dict) or not str(t.get("t") or ""):
            continue
        key = track_key(t)
        if key not in tracks:
            tracks[key] = {**_pick(t, TRACK_FIELDS), "at": stamp, "pos": pos}
    gone = {k: stamp for k in _visible(state, i) if k not in tracks}
    meta = {**_pick(entry, META_FIELDS), "url": url}
    return _delta(lists={i: {"mt": stamp, "meta": meta, "tracks": tracks}},
                  gone={i: gone} if gone else None)


def op_drop(state, url, now):
    i = ident(url)
    return _delta(dead={i: _next_stamp(state, i, now)})


def op_add(state, url, track, now):
    i = ident(url)
    key = track_key(track)
    if not alive(state, i) or not str(track.get("t") or "") or key in _visible(state, i):
        return None
    stored = state["lists"][i]["tracks"].values()
    pos = max((t["pos"] for t in stored), default=-1) + 1
    row = {**_pick(track, TRACK_FIELDS), "at": _next_stamp(state, i, now), "pos": pos}
    return _delta(lists={i: {"mt": 0, "meta": None, "tracks": {key: row}}})


def op_remove(state, url, key, now):
    i = ident(url)
    return _delta(gone={i: {key: _next_stamp(state, i, now)}})


def _text(x):
    return x if isinstance(x, str) and len(x) <= _MAX_STR else None


def _cover(x):
    x = _text(x)
    return x if x is not None and (x == "" or x.startswith(_COVER_PREFIXES)) else None


def _valid_stamp(x):
    return x if type(x) is int and 0 <= x <= _MAX_STAMP else None


def _number(x):
    if type(x) is float:
        return x if math.isfinite(x) else None
    return x if type(x) is int and abs(x) <= _MAX_STAMP else None


def _flag(x):
    return x if type(x) is bool else None


_CHECKS = {
    "url": _text, "name": _text, "type": _text, "cover": _cover,
    "total": _valid_stamp, "truncated": _flag, "partial": _flag,
    "t": _text, "a": _text, "album": _text, "id": _text, "source": _text, "ms": _number,
}


def _clean(raw, fields):
    out = {}
    for k in fields:
        if k in raw:
            v = _CHECKS[k](raw[k])
            if v is not None:
                out[k] = v
    return out


def _parse_track(raw):
    if not isinstance(raw, dict):
        return None
    track = _clean(raw, TRACK_FIELDS)
    at, pos = _valid_stamp(raw.get("at")), _number(raw.get("pos"))
    if at is None or pos is None or not track.get("t"):
        return None
    return {**track, "at": at, "pos": pos}


def _parse_pl(raw):
    if not isinstance(raw, dict):
        return None
    mt = _valid_stamp(raw.get("mt"))
    if mt is None:
        return None
    meta = None
    if isinstance(raw.get("meta"), dict):
        meta = _clean(raw["meta"], META_FIELDS)
        if "url" not in meta:
            meta = None
    if meta is None or mt <= 0:
        meta, mt = None, 0
    tracks = {}
    raw_tracks = raw.get("tracks") if isinstance(raw.get("tracks"), dict) else {}
    for tv in raw_tracks.values():
        if len(tracks) >= _MAX_TRACKS:
            break
        track = _parse_track(tv)
        if track is None:
            continue
        key = track_key(track)
        if key not in tracks or _track_rank(track) > _track_rank(tracks[key]):
            tracks[key] = track
    return {"mt": mt, "meta": meta, "tracks": tracks}


def _stamps(raw):
    out = {}
    for i, s in raw.items():
        s = _valid_stamp(s)
        if _text(i) is not None and s is not None:
            out[i] = s
    return out


def parse(obj):
    if not isinstance(obj, dict):
        raise ValueError("playlist state must be a dict")
    for name in ("lists", "dead", "gone"):
        if name in obj and not isinstance(obj[name], dict):
            raise ValueError(f"playlist state {name!r} must be a dict")
    lists = {}
    for i, raw in obj.get("lists", {}).items():
        if _text(i) is None or len(lists) >= _MAX_IDENTS:
            continue
        pl = _parse_pl(raw)
        if pl is not None:
            lists[i] = pl
    gone = {}
    for i, m in obj.get("gone", {}).items():
        if _text(i) is not None and isinstance(m, dict):
            stamps = _stamps(m)
            if stamps:
                gone[i] = stamps
    return merge(empty(), {"lists": lists, "dead": _stamps(obj.get("dead", {})), "gone": gone})
