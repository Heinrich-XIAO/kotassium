import json
import os
import re
import subprocess
import unittest

ROOT = os.path.dirname(os.path.dirname(__file__))


def read(path):
    with open(os.path.join(ROOT, path), encoding="utf-8") as source:
        return source.read()


def git_show(path):
    return subprocess.run(["git", "show", path], cwd=ROOT, check=True, capture_output=True, text=True).stdout


class ReactParityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = read("web/app.jsx")
        cls.original = git_show("8ae5e3e^:web/index.html")

    def test_previous_and_repeat_one_match_legacy_controls(self):
        self.assertIn("function pv(){if(QI>0)playIdx(QI-1)}", self.original)
        previous = self.app.split("const previous = useCallback", 1)[1].split("  const setVolumePercent", 1)[0]
        self.assertIn("if (currentIndex > 0) playIndex(currentIndex - 1)", previous)
        self.assertNotIn("currentTime", previous)
        self.assertIn("if(REPEAT===2){playIdx(QI);return}", self.original)
        self.assertIn("if (repeat === 2) { playIndex(currentIndex); return; }", self.app)
        self.assertIn("if (repeat === 2) { audio.currentTime = 0; audio.play(); return; }", self.app)

    def test_mute_and_volume_match_legacy_threshold_and_storage(self):
        self.assertIn("function muteVol(){AU.muted=!AU.muted", self.original)
        self.assertIn("const toggleVolume = useCallback", self.app)
        self.assertIn("audioRef.current.volume = volume; audioRef.current.muted = muted", self.app)
        self.assertIn("volume <= 0.01", self.app)
        self.assertIn("volume < 0.5", self.app)
        self.assertIn("localStorage.setItem('kot_vol', String(value))", self.app)
        self.assertIn("id={full ? 'volIcon2' : 'volIcon'}", self.app)

    def test_next_radio_shuffle_and_repeat_match_legacy(self):
        self.assertIn("if(n>=0){if(SHUF)SHUFFLE_POS++;playIdx(n)}", self.original)
        self.assertIn("else if(RADIO){radioNext()}", self.original)
        self.assertIn("const n = chooseNext()", self.app)
        self.assertIn("playIndex(order[0], queue, playingPlaylist, false, order)", self.app)
        self.assertIn("if (smartShuffle && await fetchSmartShuffle()) return", self.app)
        self.assertIn("if (repeat === 2) return index", self.app)
        self.assertIn("if (shuf && q.length > 1) return pos < order.length ? order[pos] : -1", self.app)

    def test_smart_shuffle_appends_the_radio_and_shuffles_only_the_new_songs(self):
        body = self.app.split("const fetchSmartShuffle = useCallback", 1)[1].split("  const next = useCallback", 1)[0]
        self.assertIn("const order = [first, ...shuffledExcept(fresh.length, 0).map((index) => first + index)]", body)
        self.assertIn("playIndex(first, [...queue, ...fresh], playingPlaylist, false, order)", body)
        self.assertIn("fillPool(seed)", body)

    def test_smart_shuffle_mixes_picks_in_and_learns_from_skips(self):
        # Picks are dealt into the shuffle order every few songs, not only
        # once the queue runs out, and never include a remembered skip.
        pool = self.app.split("const fillPool = useCallback", 1)[1].split("  const smartSeed", 1)[0]
        self.assertIn("/api/recommend", pool)
        self.assertIn("skipsRef.current[key]", pool)
        self.assertIn("setShuffleOrder([...shuffleOrder.slice(0, shufflePos), at, ...shuffleOrder.slice(shufflePos)])", self.app)
        # Next by hand is a skip early on and is remembered on the server;
        # a song that ends is a seed.
        skip = self.app.split("const skip = useCallback", 1)[1].split("  const togglePlay", 1)[0]
        self.assertIn("if (at >= SKIP_SECS)", skip)
        self.assertIn("postJSON('/api/skips', { key })", skip)
        self.assertIn("if (streakRef.current >= 2)", skip)
        self.assertIn("noteFinished(queue[currentIndex]);", self.app)
        self.assertIn("onClick={skip}", self.app)
        self.assertIn("setActionHandler('nexttrack', () => skip())", self.app)

    def test_smart_shuffle_is_the_third_state_of_the_shuffle_button(self):
        self.assertIn("const nextMode = (shuffleMode + 1) % 3", self.app)
        self.assertIn("const shuffle = shuffleMode > 0, smartShuffle = shuffleMode === 2", self.app)
        self.assertIn("return repeat === 1 && !smartShuffle ? 0 : -1", self.app)
        self.assertEqual(self.app.count("{shuffleButton("), 2)
        self.assertNotIn("toggleRadio", self.app)

    def test_queue_view_uses_only_unplayed_shuffle_entries(self):
        body = self.app.split("const upcoming = useMemo", 1)[1].split("  const trackRows", 1)[0]
        self.assertIn("if (repeat === 2) return out", body)
        self.assertIn("for (let pos = shufflePos; pos < shuffleOrder.length; pos++) add(shuffleOrder[pos])", body)
        self.assertNotIn("for (let index = 0; index < queue.length; index++) add(index)", body)
        self.assertIn("if (repeat === 1 && currentIndex === queue.length - 1)", body)
        self.assertIn('className="dfsQsect">Now Playing</div>', self.app)
        self.assertIn('className="dfsQsect">Next Up</div>', self.app)

    def test_playlist_and_search_preserve_counts_and_empty_state(self):
        self.assertIn("{playlist.length} song{playlist.length === 1 ? '' : 's'}", self.app)
        self.assertIn("Results for “{view.query}”", self.app)
        self.assertIn("No results from any source.", self.app)
        self.assertIn('track.full === false ? <span className="stream-only">stream only</span>', self.app)

    def test_bottom_player_has_no_collapse_feature(self):
        self.assertNotIn("collapsedPlayer", self.app)
        self.assertNotIn("togglePlayerBar", self.app)
        self.assertNotIn("collbtn", self.app)
        self.assertNotIn("#bar.collapsed", read("web/index.html"))
        self.assertNotIn("#thumbstrip", read("web/index.html"))

    def test_add_link_opens_a_modal_from_both_sidebar_states(self):
        self.assertIn("const addLibraryLink = useCallback(() => {\n    setLinkValue('');\n    setLinkOpen(true);", self.app)
        self.assertNotIn("if (collapsed) { setCollapsed(false)", self.app)
        self.assertIn('className="link-backdrop"', self.app)
        self.assertIn('className="link-dialog" role="dialog" aria-modal="true"', self.app)
        self.assertIn('id="plink" type="url"', self.app)
        self.assertIn('className="link-submit" type="submit"', self.app)
        self.assertIn("onSubmit={(event) => { event.preventDefault(); if (!busy) addLink(); }}", self.app)
        self.assertNotIn('id="addBox"', self.app)
        self.assertNotIn('onKeyDown={(e) => e.key === \'Enter\' && !busy && addLink()}', self.app)
        self.assertIn("if (!linkOpen) return;", self.app)
        self.assertIn("event.key === 'Escape' && !busy", self.app)

    def test_fullscreen_tracks_live_playback_and_reference_ids_exist(self):
        self.assertIn("background: currentTrack ? coverBackground(currentTrack.cover, currentTrack.t)", self.app)
        self.assertIn('<b id="dfsTitle">{currentTrack?.t || \'Nothing playing\'}</b>', self.app)
        self.assertIn('<span id="dfsTopTitle">{playingPlaylist || \'Now playing\'}</span>', self.app)
        self.assertIn("if (!desktopPlayer && (window.innerWidth <= 820 || !currentTrack)) return", self.app)
        original_body = re.sub(r"<script>.*?</script>|<style>.*?</style>", "", self.original, flags=re.S)
        original_ids = set(re.findall(r'''\bid=["']?([A-Za-z][\w-]*)''', original_body))
        app_ids = set(re.findall(r'''\bid=["']([A-Za-z][\w-]*)["']''', self.app))
        dynamic_ids = set(re.findall(r"\bid=\{[^}]*?['\"]([A-Za-z][\w-]*)['\"]", self.app))
        dynamic_control_ids = {"btns", "shufb", "prevb", "playb", "nextb", "repeatb", "prow", "curt", "prog", "progf", "tott", "volIcon", "vol", "volf", "thumbstrip", "fsBtns", "fsShuf", "fsprev", "fsPlay", "fsPlayIcon", "fsnext", "fsRepeat", "fsSeek", "fsCur", "fsProg", "fsProgf", "fsTot", "fsVol", "volIcon2", "fsVolBar", "fsVolFill"}
        intentional_replacements = {"pbIcon", "fsPlayIcon", "repeatIcon", "fsTitle", "fsArtist", "au", "addBox", "qBrowse", "qDiv", "dl", "dllabel", "dlbar", "dlfill", "dlpct", "fsQcount", "upnext"}
        self.assertEqual(set(), original_ids - app_ids - dynamic_ids - dynamic_control_ids - intentional_replacements)

    def test_up_next_toast_can_be_dismissed_until_track_or_notice_changes(self):
        self.assertIn("upNextGone.current = true; setUpNext(false); setUpNextDismissed(true);", self.app)
        self.assertIn("upNextGone.current = false", self.app)
        self.assertIn("key: 'upnext', variant: 'upnext'", self.app)
        self.assertIn("const displayNextTrack = nextTrack || (smartShuffle && currentIndex >= 0 ? queue[currentIndex] : null)", self.app)

    def test_replayed_tracks_reuse_the_cached_source_without_searching(self):
        # Source discovery is the only network cost left when replaying a track
        # that is already in the library, so a remembered id has to short-
        # circuit it - both when playing and when prefetching the next track.
        self.assertIn("else if (cached && !track.source)", self.app)
        self.assertIn("candidates = [{ source: 'youtube', id: cached, dur: 0 }]", self.app)
        self.assertIn("const cachedId = !track.source && cacheRef.current[key]", self.app)
        self.assertIn("knownId ? [track] : cachedId ?", self.app)

    def test_background_download_is_opt_in_and_yields_to_playback(self):
        # The whole-playlist download is a per-add choice: an unchecked box
        # in the add-link dialog, reset every time the dialog reopens, and it
        # only ever fires after a resolve that actually saved.
        self.assertIn('<div className="link-opt" onClick={toggleRow}>', self.app)
        self.assertIn('id="bgdl" type="button" className={`setting-switch ${bgDownload ? \'enabled\' : \'\'}`} role="switch" aria-checked={bgDownload}', self.app)
        self.assertIn("setLinkOpen(true);\n    setBgDownload(false);", self.app)
        self.assertIn("if (bgDownload) startBackgroundDownload(j.tracks || [], j.name || '');", self.app)
        # Priority: playback and prefetch mark every search/download they
        # start, and the background lane only starts an item when nothing is
        # in flight - so prefetch (and anything you press play on) wins.
        self.assertIn("while (interactiveRef.current > 0)", self.app)
        self.assertIn("asInteractive(() => findCandidates(track))", self.app)
        self.assertIn("asInteractive(() => downloadId(candidate.id, track.t, false))", self.app)
        self.assertIn("const pending = asInteractive(async () => {", self.app)
        # Pacing: strictly one background item at a time with seconds of air
        # between items, so this lane can never burst the search/download
        # queues into rate-limit territory.
        self.assertIn("4000 + Math.random() * 6000", self.app)
        self.assertIn("bgQueueRef.current.shift()", self.app)
        self.assertNotIn("bgQueueRef.current.map", self.app)
        self.assertIn(".link-opt", read("web/index.html"))

    def test_bottom_volume_icon_is_close_to_a_longer_slider(self):
        css = read("web/index.html")
        # The button is the bar's 32px icon size with no gap, so the 20px glyph
        # still sits 6px from the slider, as it did in a 24px button with 4px.
        self.assertIn("#rside .volume-row{width:auto;gap:0}", css)
        self.assertIn("#rside .volume-row .aicon{width:32px;height:32px;padding:0}", css)
        self.assertIn("#rside #vol{width:112px;", css)

    def test_bottom_play_button_triangle_is_optically_centered(self):
        # 20px in the bar and 24px full screen: the play glyph is the largest
        # in its row, and its position lives in its coordinates, never in CSS.
        self.assertIn("fullscreen ? 24 : 20", self.app)
        css = read("web/index.html")
        # the glyph is centred in its own viewBox; no CSS nudge may push it off-centre
        self.assertNotIn('#playb svg[viewBox="0 0 16 16"]{transform', css)

    def test_transport_row_boxes_are_equal_and_hover_keeps_the_glyph(self):
        # Measured in the page (tools/page_shot.sh + playwright-core): lucide
        # `Repeat` draws at 18px where its four siblings use 20px, so its box
        # measured 30px against their 32px and the flex row centred itself
        # 1px left of the play disc - `shufb` at -99, `playb` at +1, `repeatb`
        # at +100 from the row's centre. Hover also scaled the button, so the
        # glyph was re-rasterised at 16.96px and the two states never matched
        # even at the same position. Equal boxes and a shadow-grown disc fix
        # both without moving the glyph.
        css = read("web/index.html")
        self.assertIn("#btns .aicon{width:32px;height:32px;flex:none}", css)
        self.assertIn("#playb:hover{box-shadow:0 0 0 1px #fff}", css)
        self.assertIn("#fsPlay:hover{box-shadow:0 0 0 1.5px #fff}", css)
        self.assertNotIn("#playb:hover{transform", css)
        self.assertNotIn("#fsPlay:hover{transform", css)

    def test_hovering_a_playlist_cover_darkens_its_corners_too(self):
        # Measured at 8x (tools/page_shot.sh + playwright-core): the veil was an
        # ::after with `border-radius:inherit` - 4px - but it is painted into
        # the padding box, which the cover's 1px border rounds to 3px. It could
        # not reach the corner, so each one kept a 1px crescent of undarkened
        # artwork: 82 against a 59 interior at the top-left corner, 64 against
        # 44 at the top-right. An inset shadow is rounded by the box it fills,
        # so the corners now measure 59 and 48 like their neighbours.
        css = read("web/index.html")
        # The veil is .pcoverPlay's own background: overflow:hidden clips it to
        # the padding box's rounded corners, and as a child at z-index 1 it
        # covers the cover's initial letter too (an inset shadow paints
        # beneath children, so the letter stayed bright on hover).
        self.assertIn("color:var(--text);background:#0007;opacity:0;", css)
        self.assertNotIn(".pitem:hover .pcover{box-shadow", css)
        self.assertNotIn(".pcover:after", css)

    def test_cover_frames_have_even_borders_and_clip_square_artwork(self):
        css = read("web/index.html")
        self.assertIn(".pcover,.ccover,#plx,#nowc,.track-cover,#dfsArt,#fsArt{border:1px solid #ffffff18;overflow:hidden;background-clip:padding-box}", css)

    def test_sidebar_and_main_float_as_islands_on_black(self):
        css = read("web/index.html")
        self.assertIn("#mid{flex:1;display:flex;min-height:0;background:#000;padding:8px;gap:8px}", css)
        self.assertIn("#side{flex:0 0 262px;background:#121212;border-radius:8px;", css)
        self.assertIn("#main{flex:1;background:#121212;border-radius:8px;", css)
        self.assertNotIn("#sideResize:after", css)

    def test_playback_bar_has_an_add_to_playlist_control(self):
        app = read("web/app.jsx")
        self.assertIn('id="nowsave"', app)
        self.assertIn("/api/links/track", app)
        self.assertIn("/api/links/contains", app)
        self.assertIn("inCurrentPlaylist", app)
        css = read("web/index.html")
        self.assertIn("#nowsave.on:before{background:transparent;border-color:#ffffff33}", css)
        self.assertIn(".save-menu{position:absolute", css)

    def test_reference_css_is_preserved_in_index_shell(self):
        migrated_shell = git_show("8ae5e3e:web/index.html")
        current = read("web/index.html")
        reference_css = re.search(r"<style>(.*?)</style>", migrated_shell, re.S).group(1)
        current_css = re.search(r"<style>(.*?)</style>", current, re.S).group(1)
        # The 2026 UI pass changed these rules on purpose. Each change is recorded
        # in tests/data/ui_pass_css.json as the text it replaced, so reverting it
        # here leaves exactly the CSS this comparison has always checked.
        ledger = json.load(open(os.path.join(ROOT, "tests", "data", "ui_pass_css.json"), encoding="utf-8"))
        for hunk in ledger:
            self.assertIn(hunk["new"], current_css)
            current_css = current_css.replace(hunk["new"], hunk["old"])
        reference_update_start = reference_css.index("#upd{")
        reference_update_end = reference_css.index("#empty{", reference_update_start)
        reference_css = reference_css[:reference_update_start] + reference_css[reference_update_end:]
        update_start = current_css.index("#upd{")
        update_end = current_css.index("#empty{", update_start)
        current_css = current_css[:update_start] + current_css[update_end:]
        notification_css = ("#upnext", "#toast", "#dl", "#dllabel", "#dlbar", "#dlfill", "#dlpct", ".tcard", ".toast-", ".toast-viewport", ".toast-card", "@keyframes toast", "/* toasts:", "each dismissible", "/* Compact Sonner")
        reference_css = "\n".join(line for line in reference_css.splitlines() if not any(selector in line for selector in notification_css)) + "\n"
        current_css = "\n".join(line for line in current_css.splitlines() if not any(selector in line for selector in notification_css)) + "\n"
        collapsed_player_css = ("#bar.collapsed", "#bar .collbtn", "#thumbstrip", ".thumb")
        reference_css = "\n".join(line for line in reference_css.splitlines() if not any(selector in line for selector in collapsed_player_css + ("#side.collapsed #addBox", "#addBox"))) + "\n"
        current_css = "\n".join(line for line in current_css.splitlines() if not any(selector in line for selector in ("#mid.resizing #side", "#sideResize", "#side.collapsed #addBox", "#addBox"))) + "\n"
        settings_start = current_css.index("/* settings */")
        current_css = current_css[:settings_start]
        current_css = current_css.replace("#root{flex:1;min-height:0;display:flex;flex-direction:column}\n", "", 1)
        reference_css = reference_css.replace("#qBrowse{width:32px;height:32px;border-radius:6px;color:#b3b3b3;display:grid;place-items:center;flex:none}\n#qBrowse:hover{color:#fff;background:#ffffff14}\n", "", 1)
        reference_css = reference_css.replace("#qDiv{width:1px;height:24px;background:#ffffff26;flex:none;margin:0 4px 0 6px}\n", "", 1)
        current_css = current_css.replace(':root{--font-ui:system-ui,-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;--font-size-body:14px;--font-size-title:22px;--font-size-section:12px;--font-weight-regular:400;--font-weight-medium:500;--font-weight-semibold:600;--font-weight-bold:700;--font-weight-heavy:800}\nh1,h2,h3{font-family:var(--font-ui);font-weight:var(--font-weight-bold);letter-spacing:-.02em}\nh2{font-size:var(--font-size-title)}\nh3{font-size:16px}\n', "", 1)
        reference_css = reference_css.replace("#qDiv{width:1px;height:24px;background:#ffffff26;flex:none;margin:0 4px 0 6px}\\n", "", 1)
        reference_css = reference_css.replace("#qDiv,#qBrowse{display:none}", "", 1)
        current_css = current_css.replace('body{background:#000;color:#fff;font-family:var(--font-ui);font-size:var(--font-size-body);font-weight:var(--font-weight-regular);', 'body{background:#000;color:#fff;font-family:system-ui,sans-serif;', 1)
        current_css = current_css.replace('#homeView h2{margin:0 0 16px}', '#homeView h2{font-size:22px;margin:0 0 16px}', 1)
        current_css = current_css.replace('#mid{flex:1;display:flex;min-height:0;background:#000;padding:8px;gap:8px}', '#mid{flex:1;display:flex;min-height:0;background:#121212;padding:8px;gap:8px}', 1)
        current_css = current_css.replace("/* Spotify-style islands: black shell, rounded panels, and the gutter between\n   them is the drag affordance instead of a painted handle bar. */\n", "", 1)
        current_css = current_css.replace('.settings-head h2,.link-dialog-copy h2{font-size:var(--font-size-title);font-weight:var(--font-weight-bold);letter-spacing:-.02em}', '.settings-head h2{font-size:28px;font-weight:820;letter-spacing:-.035em}.link-dialog-copy h2{font-size:27px;font-weight:790;letter-spacing:-.045em}', 1)
        current_css = current_css.replace('#empty h3{font-size:16px;font-weight:var(--font-weight-bold)}\n.card b,.pmeta b,#nowt b,.rtxt b{font-weight:var(--font-weight-semibold)}\n', '', 1)
        current_css = current_css.replace('.settings-label{margin:0 0 8px 2px;font-size:var(--font-size-section);font-weight:var(--font-weight-bold);', '.settings-label{margin:0 0 8px 2px;font-size:11px;font-weight:700;', 1)
        current_css = current_css.replace('.dfsQsect{font-size:var(--font-size-section);color:#8a8a8a;font-weight:var(--font-weight-bold);', '.dfsQsect{font-size:11px;color:#8a8a8a;font-weight:700;', 2)
        current_css = current_css.replace('#dfsInfo b,#fsTxt b{font-size:22px;font-weight:var(--font-weight-bold);letter-spacing:-.02em}\n', '', 1)
        current_css = current_css.replace('.plinfo h1{font-size:clamp(40px,6vw,84px);margin:4px 0 8px;line-height:1}', '.plinfo h1{font-size:clamp(40px,6vw,84px);margin:4px 0 8px;line-height:1;letter-spacing:-.04em;font-weight:900}', 1)
        current_css = current_css.replace('#dfsInfo b{display:block;white-space:nowrap;', '#dfsInfo b{display:block;font-size:30px;font-weight:800;white-space:nowrap;', 1)
        current_css = current_css.replace('#fsTxt b{display:block;white-space:nowrap;', '#fsTxt b{display:block;font-size:22px;font-weight:800;white-space:nowrap;', 1)
        for weight, value in (("heavy", "800"), ("bold", "700"), ("semibold", "600"), ("medium", "500"), ("regular", "400")):
            current_css = current_css.replace(f"var(--font-weight-{weight})", value)
        current_css = current_css.replace("#rside .volume-row{width:auto;gap:4px}\n#rside .volume-row .aicon{width:24px;height:24px;padding:0}\n", "", 1)
        current_css = current_css.replace("#rside #vol{width:112px;", "#vol{width:90px;")
        reference_css = reference_css.replace('#btns button[aria-label="Radio"],#btns button[aria-label="Collapse player"]{display:none}', '#btns button[aria-label="Radio"]{display:none}')
        reference_css = reference_css.replace('.dfsQsect{font-size:11px;letter-spacing:.12em;text-transform:uppercase;color:#8a8a8a;font-weight:700;padding:16px 20px 6px}', '.dfsQsect{font-size:11px;color:#8a8a8a;font-weight:700;padding:16px 20px 6px}')
        reference_css = reference_css.replace('.settings-label{margin:0 0 8px 2px;font-size:11px;font-weight:700;letter-spacing:.15em;text-transform:uppercase;color:#8f8f8f}', '.settings-label{margin:0 0 8px 2px;font-size:11px;font-weight:700;color:#8f8f8f}')
        # A note written next to a rule is documentation, not rendering, so it
        # is compared by its declarations only.
        strip_comments = lambda css: re.sub(r"[ \t]*/\*.*?\*/\n?", "", css, flags=re.S)
        reference_css = strip_comments(reference_css)
        current_css = strip_comments(current_css)
        reference_css = reference_css.replace("#addBtn{width:26px;height:26px;color:#b3b3b3;display:grid;place-items:center;cursor:pointer}", "#addBtn{width:26px;height:26px;color:#b3b3b3;display:grid;place-items:center;cursor:pointer;padding:0}", 1)
        reference_css = reference_css.replace("border:1px solid #ffffff14;transition:color .15s,background .15s,transform .15s}", "border:1px solid #ffffff14;padding:0;transition:color .15s,background .15s,transform .15s}", 1)
        reference_css = reference_css.replace("#side.collapsed .pitem{justify-content:center;padding:6px 0;gap:0}", "#side.collapsed .pitem{justify-content:center;padding:2px;margin:4px 0 8px;gap:0}", 1)
        # The transport row: equal-width icon boxes (lucide `Repeat` is 18px in
        # the same padding, which made its box 30px and pushed the play disc
        # 1px off the row's centre), and a hover that grows the disc with a
        # shadow instead of scaling the button - scaling re-rasterised the
        # glyph at 16.96px, so idle and hovered never matched.
        reference_css = reference_css.replace("#btns{display:flex;align-items:center;gap:18px}", "#btns{display:flex;align-items:center;gap:18px}\n#btns .aicon{width:32px;height:32px;flex:none}", 1)
        reference_css = reference_css.replace("transition:transform .06s}\n#playb:hover{transform:scale(1.06)}", "transition:box-shadow .06s}\n#playb:hover{box-shadow:0 0 0 1px #fff}", 1)
        reference_css = reference_css.replace("#playb:disabled{opacity:.35;background:#fff;color:#000;transform:none;cursor:default}", "#playb:disabled{opacity:.35;background:#fff;color:#000;box-shadow:none;cursor:default}", 1)
        reference_css = reference_css.replace("display:grid;place-items:center;transition:transform .06s}\n#fsBtns .aicon{flex:none}\n#fsPlay:hover{transform:scale(1.05)}", "display:grid;place-items:center;transition:box-shadow .06s}\n#fsBtns .aicon{flex:none}\n#fsPlay:hover{box-shadow:0 0 0 1.5px #fff}", 1)
        # The hover veil on a sidebar cover: a pseudo-element painted its
        # padding box with a 4px radius, but the cover's 1px border leaves that
        # box a 3px radius, so a 1px crescent of undarkened artwork survived at
        # every corner. An inset shadow is rounded by the box it fills.
        reference_css = reference_css.replace('.pitem:hover .pcover:after{content:"";position:absolute;inset:0;background:#0007;border-radius:inherit}', ".pitem:hover .pcover{box-shadow:inset 0 0 0 999px #0007}", 1)
        reference_css = re.sub(r"\n{2,}", "\n", reference_css)
        current_css = re.sub(r"\n{2,}", "\n", current_css)
        self.assertEqual(reference_css, current_css)
        self.assertIn('<div id="root"></div>', current)
        self.assertIn('<script src="/app.js" defer></script>', current)

    def test_toasts_are_individually_dismissible_and_player_gestures_remain(self):
        self.assertIn("closeLabel: 'Dismiss notification'", self.app)
        self.assertIn("onClose: () => dismissToast(item.id)", self.app)
        self.assertIn("setTimeout(() => dismissToast(id)", self.app)
        self.assertIn("onTouchStart={(e) => gestureStart(e, 'bar')}", self.app)
        self.assertIn("onTouchStart={(e) => gestureStart(e, 'fs')}", self.app)
        self.assertIn("onTouchStart={(e) => gestureStart(e, 'side')}", self.app)
        self.assertIn("onKeyDown={(e) => e.key === 'Enter' && search()}", self.app)
        self.assertIn("onClick={toggleDesktop}", self.app)

    def test_mini_player_expands_near_the_top_or_on_a_flick(self):
        # A slow drag must reach the top fifth (not halfway), and the flick
        # speed must come from the touch's recent samples: the last segment
        # and touchend share a point, so it read ~0 and flicks never expanded.
        self.assertIn("window.innerHeight * 0.2 || vy < -0.6", self.app)
        self.assertIn("releaseVelocity(g.trail, Date.now())", self.app)
        self.assertNotIn("window.innerHeight * 0.5 || vy", self.app)

    def test_playlist_play_is_not_broken_by_a_failed_warm_up(self):
        # Opening a playlist and starting it used to share one catch, and the
        # play half awaited a prefetch job that could reject - so pressing play
        # on a home-page card showed "Could not open playlist" over a playlist
        # that had already opened, and never started the queue.
        self.assertNotIn("toast('Could not open playlist')", self.app)
        self.assertIn('job.then((value) => value !== false, () => false)', self.app)
        self.assertIn("startQueueRef.current(tracks, item.name || 'Playlist', index)", self.app)

    def test_sidebar_add_icon_and_collapsed_pill_are_centred(self):
        # Both were measured in a real engine (tools/page_shot.sh + playwright):
        # the add glyph sat 1.5px right of its button's centre because the
        # shared button padding left a 14px content box for a 17px glyph, and a
        # collapsed row showed 6px of highlight above and below the cover
        # against 2px at the sides, which reads as a thick bar not a frame.
        css = re.search(r"<style>(.*?)</style>", read("web/index.html"), re.S).group(1)
        # A fixed-width round icon button inherits the shared button padding
        # (1px 6px) and then cannot centre its glyph: the pad eats the width it
        # needs. Both of these measured ~1.5px right until padding went to 0,
        # and the glyph is even-sized (20px on the 16/20/24 scale), so 26px leaves 3px
        # either side.
        self.assertIn("cursor:pointer;padding:0}", css)
        self.assertIn("#nowsave{position:relative;width:32px;height:32px;border-radius:50%;display:grid;place-items:center;color:var(--text-2);background:none;border:0;padding:0;", css)
        # Hover grows the disc layer, never the button: a scale on the button
        # rasterised the 16px glyph at 16.8px, so the plus and the tick were
        # soft and off-grid for as long as the pointer sat on them. The glyph
        # keeps a 32px box (16px + 8px either side, whole pixels) while the
        # disc grows by a pixel on every side.
        self.assertIn('#nowsave:before{content:"";position:absolute;inset:0;border-radius:50%;', css)
        self.assertIn("#nowsave:hover:before{inset:-1px;", css)
        # No rule that touches this control may transform it at any state.
        nowsave = re.sub(r"transition:[^;}]*", "", "".join(re.findall(r"#nowsave[^{]*\{[^}]*\}", css)))
        self.assertNotIn("transform", nowsave)
        self.assertIn("<Icon name=\"add\" size={20}/></button>", self.app)
        self.assertIn("<Icon name={inCurrentPlaylist ? 'check' : 'add'} size={16}/></button>", self.app)
        self.assertIn("#side.collapsed .pitem{justify-content:center;padding:2px;margin:4px 0 8px;gap:0}", css)
        self.assertNotIn("padding:6px 0;gap:0}", css)

    def test_a_check_with_no_build_for_this_mac_says_so_instead_of_spinning(self):
        # updater.check() answers state=idle with
        # error="no build for this Mac in vX" when the newest release has no
        # .pkg - the exact answer every release gave while the macOS runners
        # were retired. The pill only reacted to an error *state*, matched
        # neither remaining branch, and so sat on "Checking for updates…" with
        # nothing left to replace it.
        self.assertNotIn("else if (!st.error) {", self.app)
        self.assertNotIn("updateCheckManual.current && !st.error", self.app)
        self.assertEqual(self.app.count("else if (st.error || st.state === 'error')"), 2)
        # A rejected check used to leave the same message behind for ever.
        self.assertIn("setUpdateMessage('could not check for updates')", self.app)

    def test_warm_up_lane_is_handed_a_function_not_a_promise(self):
        # asInteractive(fn) awaits fn(). Invoking the arrow at the call site
        # (`asInteractive((async () => {...})())`) passed a promise instead, so
        # every prefetch job resolved to "fn is not a function".
        self.assertNotIn('asInteractive((async', self.app)
        self.assertIn('asInteractive(async () => {', self.app)

    def test_window_list_positions_rows_without_resizing_spacers(self):
        # Resizing a top spacer while unmounting a flow sibling above the
        # viewport triggers a +/-56px scroll jump on every row boundary in
        # WKWebView. Keep a fixed-height host with overflowAnchor disabled and
        # position each rendered row at its own fixed y, and pass activeIndex
        # so the playing track stays highlighted in long playlists.
        self.assertNotIn("height: start * ROW_H", self.app)
        self.assertNotIn("height: (count - end) * ROW_H", self.app)
        self.assertIn("position: 'relative', height: count * ROW_H, overflowAnchor: 'none'", self.app)
        self.assertIn("position: 'absolute', top: idx * ROW_H, left: 0, right: 0", self.app)
        self.assertIn("trackRow([filteredPlaylist[i].track], 'playlist', 0, activeIndex, filteredPlaylist[i].index, playlist, first, focusPlSearch, i === 0)", self.app)
        self.assertIn("trackRow(results, 'search', i, activeIndex, i, results, first)", self.app)


if __name__ == "__main__":
    unittest.main()
