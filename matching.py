"""Which upload is this Spotify track? Pure scoring: no network, no files.

Candidates come from YouTube Music's catalogue (kind "song": the label's own
recordings, with album, length and an explicit flag) and from plain YouTube
search. `rank` orders them on what they claim to be. After a download,
`judge` weighs that claim against the audio check in audiomatch.py.
"""
import re
import unicodedata

VARIANTS = set("""live cover karaoke instrumental remix nightcore slowed spedup reverb 8d 8bit
    boosted hour hours loop ytp parody reaction tutorial arrange arrangement multilanguage
    singalong acoustic piano mashup extended but sung panel remake demo medley session unplugged
    acapella radioplay performance tribute rehearsal teaser trailer orchestra orchestral symphonic
    musicbox""".split())
_SAME = ((r"['\u2018\u2019`]", ""), (r"\b(sped|speed)[ -]?up\b", "spedup"),
         (r"\bsing[ -]?along\b", "singalong"), (r"\bmulti[ -]?language\b", "multilanguage"),
         (r"\binst(rumentals?)?\b", "instrumental"), (r"\b8[ -]?bit\b", "8bit"),
         (r"\bmusic box\b", "musicbox"), (r"\bremixed\b", "remix"), (r"\bcensored\b", "clean"))
# These name a mix, and an album called "Mono & Stereo" says nothing about which.
MIXES = set("mono stereo directors alternate alternative outtake".split())
SAME_MIX = 0.85    # waveform agreement with the preview: the identical mix
SURE = 11.5     # a catalogue entry scoring this needs no second search


def words(s):
    s = unicodedata.normalize("NFKD", str(s or ""))
    s = re.sub("[\u0300-\u036f]", "", s).lower()
    for pat, to in _SAME:
        s = re.sub(pat, to, s)
    return re.findall(r"[^\W_]+", s)


def no_feat(s):
    s = re.sub(r"[(\[](feat|ft|with)\b[^)\]]*[)\]]", "", str(s or ""), flags=re.I)
    return re.sub(r"\s(feat|ft)\.\s.*$", "", s, flags=re.I)


def coverage(want, pool):
    """Share of `want` found. CJK has no spaces, so there a hit may sit inside
    a longer word."""
    joined = " ".join(pool)
    hits = [w for w in want if w in pool or (re.search("[^\u0000-\u024f]", w) and w in joined)]
    return len(hits) / len(want) if want else 0.0


def score(c, tr):
    song = c.get("kind") == "song"
    want, artist = words(no_feat(tr.get("t"))), words(tr.get("a"))
    title = words(c.get("title"))
    known = set(want + artist + words(tr.get("album")))
    s = 4 * (coverage(want, title) if want
             else float(str(tr.get("t") or "") in str(c.get("title") or "")))
    who = coverage(artist, title + words(c.get("artist")))
    s += 1.5 * who - (0 if who else 2)
    says = set(title + (words(c.get("album")) if song else []))
    s -= 2 * len((says & VARIANTS) - known)
    s -= len((set(want) & VARIANTS) - says)
    s -= 2 * len((set(title) & MIXES) - set(want)) + len((set(want) & MIXES) - set(title))
    if song:
        s += 1.5 + 2 * coverage(words(tr.get("album")), words(c.get("album")))
        # Extra words in a catalogue title name another version.
        s -= 0.4 * len([w for w in words(no_feat(c.get("title"))) if w not in known])
    if isinstance(tr.get("explicit"), bool):
        said = (c.get("explicit") if song else False if "clean" in title
                else True if "explicit" in title else None)
        if said is not None:
            s += 1.5 if said == tr["explicit"] else -5
    if tr.get("ms") and c.get("dur"):
        off = abs(c["dur"] - tr["ms"] / 1000.0)
        s += 3 if off <= 3 else max(-4, 3 - (off - 3) / 4)
    if (re.search(r"\bofficial (audio|soundtrack)\b", c.get("title") or "", re.I)
            or re.search(r" - topic$", c.get("artist") or "", re.I)):
        s += 1
    return s


def rank(cands, tr, limit=8):
    seen, out = set(), []
    for i, c in enumerate(cands):
        if c.get("source") in ("youtube", "soundcloud", "elsewhere") and c.get("id") not in seen:
            seen.add(c["id"])
            out.append(dict(c, score=round(score(c, tr) - i * 0.02, 3)))
    return sorted(out, key=lambda c: -c["score"])[:limit]


def has_twin(cands, tr):
    """The catalogue holds this title by this artist with the opposite explicit
    flag, so an unlabelled upload could be either one."""
    if not isinstance(tr.get("explicit"), bool):
        return False
    want, artist = words(no_feat(tr.get("t"))), words(tr.get("a"))
    return any(c.get("kind") == "song" and c.get("explicit") != tr["explicit"]
               and coverage(want, words(c.get("title"))) == 1
               and coverage(artist, words(c.get("artist"))) > 0 for c in cands)


def trusted(c, tr):
    """Near-certain from the catalogue alone: the label's own entry for this
    title, artist and album, at the right length and with the right explicit
    flag. Good enough to play while the audio is still being checked."""
    return bool(c.get("kind") == "song" and c.get("source") == "youtube" and c["score"] >= SURE
                and tr.get("ms") and c.get("dur") and abs(c["dur"] - tr["ms"] / 1000.0) <= 3
                and (not isinstance(tr.get("explicit"), bool) or c.get("explicit") == tr["explicit"]))


def judge(c, check, tr, twin):
    """(quality, solid) of a downloaded candidate. Solid = stop looking: the
    waveform is the preview's own mix, the length fits, and nothing suggests
    the wrong side of a clean/explicit pair. Anything less is compared with the
    other candidates; the preview covers only 30s, so length and the upload's
    own claim still count."""
    secs = check.get("secs") or c.get("dur") or 0
    off = abs(secs - tr["ms"] / 1000.0) if tr.get("ms") and secs else 0
    q, match, song = c["score"], check.get("match"), c.get("kind") == "song"
    mix = check.get("mix")
    if off > 5:
        q -= min(8, off / 4)
    if match is True:
        q += 4 - 10 * check["distance"]
    elif match is False:
        q -= 6 + 10 * check["distance"]
    if mix is not None:
        q += 8 * mix
    said = (not isinstance(tr.get("explicit"), bool)
            or (c.get("explicit") == tr["explicit"] if song else not twin
                or (c["score"] >= 9 and off <= 3)))
    if match is None:
        return q, off <= 5 and said and c["score"] >= (8 if song else 7.5)
    if mix is None:         # too quiet to compare waveforms
        return q, bool(match) and off <= 5 and said and check["distance"] < 0.25
    return q, bool(match) and off <= 5 and said and mix >= SAME_MIX
