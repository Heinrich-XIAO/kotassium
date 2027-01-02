import React, { useCallback, useDeferredValue, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { createRoot } from 'react-dom/client';
import { Settings2, RefreshCw, Download, RotateCw, Repeat, Repeat1 } from 'lucide-react';

const API = (path) => fetch(path).then((r) => r.json());
const postJSON = (path, data) => fetch(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data) }).then((r) => r.json());
const trackKey = (t) => `${t?.t || ''}|${t?.a || ''}`;
const normSearch = (s) => String(s || '')
  .normalize('NFKD')
  .replace(/\p{M}/gu, '')
  .replace(/[’‘]/g, "'")
  .replace(/[–—]/g, '-')
  .replace(/[øØ]/g, 'o')
  .replace(/[łŁ]/g, 'l')
  .replace(/[æÆ]/g, 'ae')
  .replace(/[œŒ]/g, 'oe')
  .replace(/ß/g, 'ss')
  .toLowerCase()
  .replace(/['`]/g, '')
  .replace(/[^\p{L}\p{N}]+/gu, ' ')
  .trim();
const indexPlaylist = (tracks) => tracks.map((track, index) => ({
  track,
  index,
  hay: normSearch(`${track.t || ''} ${track.a || ''} ${track.album || ''}`),
}));
const filterPlaylist = (indexed, rawQuery) => {
  const tokens = normSearch(rawQuery).split(/\s+/).filter(Boolean);
  if (!tokens.length) return indexed;
  const out = [];
  for (let i = 0; i < indexed.length; i++) {
    const item = indexed[i];
    if (tokens.every((tok) => item.hay.includes(tok))) out.push(item);
  }
  return out;
};
const fmt = (ms) => { const n = Math.round((Number(ms) || 0) / 1000); return `${Math.floor(n / 60)}:${String(n % 60).padStart(2, '0')}`; };
const secs = (s) => `${Math.floor((Number(s) || 0) / 60)}:${String(Math.round(s || 0) % 60).padStart(2, '0')}`;
// Songs are levelled at playback; files are never rewritten. The server measures
// each one once (/api/loudness): `lufs` for the whole song, `env` for the moment
// at every ENV_STEP seconds. A song moves all the way to TARGET_LUFS. Its loud
// and quiet passages move only RIDE of the way to the song's own level, RIDE_MAX
// dB at most, so a build-up still builds.
const TARGET_LUFS = -14, BOOST_MAX = 12, RIDE = 0.35, RIDE_MAX = 3, ENV_STEP = 2;
const levelGain = (loud, at) => {
  if (typeof loud?.lufs !== 'number') return 1;
  const env = loud.env || [], i = at / ENV_STEP || 0, k = Math.floor(i);
  const ride = (x) => Math.max(-RIDE_MAX, Math.min(RIDE_MAX, (loud.lufs - x) * RIDE));
  let db = Math.min(BOOST_MAX, TARGET_LUFS - loud.lufs);
  if (i >= 0 && i < env.length) {
    const from = ride(env[k]), to = ride(env[Math.min(env.length - 1, k + 1)]);
    db += from + (to - from) * (i - k);
  }
  return Math.pow(10, db / 20);
};
// A song still downloading has not been measured: play it as a typical one,
// then glide to its own gain so the correction is not heard as a jump.
const GUESS_LOUD = { lufs: -10 };
// Safari's engine (Macs, iPhones) plays YouTube's raw m4a as crackle, so it
// gets the same download as HLS, in which it can also jump around freely.
const APPLE = /AppleWebKit/.test(navigator.userAgent) && /Macintosh|iPhone|iPad/.test(navigator.userAgent) && !/Chrome\//.test(navigator.userAgent);
const streamUrl = (id, whole) => APPLE ? `/api/hls/${encodeURIComponent(id)}.m3u8` : `/api/stream?id=${encodeURIComponent(id)}${whole ? '&whole=1' : ''}`;
const loudnessCache = new Map();
const loadLoudness = (file) => {
  const id = String(file || '').replace(/\.[^.]+$/, '');
  if (!loudnessCache.has(id)) {
    loudnessCache.set(id, API(`/api/loudness?id=${encodeURIComponent(id)}`).catch(() => null).then((loud) => {
      if (typeof loud?.lufs === 'number') return loud;
      loudnessCache.delete(id);
      return null;
    }));
  }
  return loudnessCache.get(id);
};
const hue = (name) => { let h = 0; for (const c of String(name || '?')) h = (h * 31 + c.charCodeAt(0)) >>> 0; return h % 360; };
const shuffledExcept = (length, excluded) => {
  const order = Array.from({ length }, (_, index) => index).filter((index) => index !== excluded);
  for (let index = order.length - 1; index > 0; index--) {
    const other = Math.floor(Math.random() * (index + 1));
    [order[index], order[other]] = [order[other], order[index]];
  }
  return order;
};
// These covers carry a 1px translucent border, and index.html keeps the paint
// out of that ring with background-clip:padding-box — but the inline
// `background:` shorthand resets background-clip, so the clip has to be
// repeated in the string itself. Without it the gradient runs under the border
// and its bright first stop shows as a bright green corner in the ring.
// no-repeat keeps a repeated tile inside the same box.
const gradient = (name) => { const h = hue(name); return `linear-gradient(135deg,hsl(${h},70%,38%),hsl(${(h + 40) % 360},60%,20%)) no-repeat padding-box`; };
const escStyle = (url) => `url("${String(url || '').replace(/["'<>)]/g, (c) => encodeURIComponent(c))}") center/cover no-repeat padding-box`;
const ytThumb = (id) => (/^[A-Za-z0-9_-]{11}$/.test(String(id || '')) ? `https://i.ytimg.com/vi/${id}/mqdefault.jpg` : '');
// Release speed in px/ms, read from the touch samples of the last 100ms. A
// flick's last move and its touchend sit at the same point, so the speed has
// to come from the samples before the finger lifted, not the final segment.
const VELOCITY_WINDOW_MS = 100;
const releaseVelocity = (trail, now) => {
  const recent = trail.filter((s) => now - s.t <= VELOCITY_WINDOW_MS);
  if (recent.length < 2) return { vx: 0, vy: 0 };
  const a = recent[0], b = recent[recent.length - 1], span = Math.max(1, b.t - a.t);
  return { vx: (b.x - a.x) / span, vy: (b.y - a.y) / span };
};
// Every glyph is drawn on one 24-unit grid and its position lives in the
// coordinates. Never add a `transform` here: it is measured in user units, so
// a value tuned to centre a glyph inside one button misplaces it inside every
// other one at a different size. That is how the play triangle went from a CSS
// translateX(1px) to translate(0.6 0) to translate(-1.145 0) - too far right,
// then too far left - while each round was "verified" with
// getBoundingClientRect, which reports the ink BOX and cannot see that a
// right-pointing triangle's mass sits at its base. The centres below come from
// tools/icon_bbox.py (which measures the box, arc bulges included) and are
// asserted by tests/test_icons.py.
function Icon({ name, size = 20, children }) {
  const p = {
    library: <path d="M2.7 3L5.2 3L5.2 21L2.7 21ZM6.7 3L9.2 3L9.2 21L6.7 21ZM10.7 3.6L21.3 5L21.3 19L10.7 20.4Z" fill="currentColor" stroke="none" />,
    home: <path d="M12 3.5L21 11.5L18.5 11.5L18.5 20.5L13.5 20.5L13.5 14.5L10.5 14.5L10.5 20.5L5.5 20.5L5.5 11.5L3 11.5Z" fill="currentColor" stroke="none" />,
    search: <><circle cx="10.5" cy="10.5" r="7"/><path d="m20.5 20.5-4.3-4.3"/></>,
    close: <><path d="m5 5 14 14M19 5 5 19"/></>,
    chevronDown: <><path d="m6 9 6 6 6-6"/></>,
    browse: <path d="M3 3.75L16 3.75L16 5.75L3 5.75ZM3 7.5L16 7.5L16 9.5L3 9.5ZM3 11.25L21 11.25L21 18.75A1.5 1.5 0 0 1 19.5 20.25L4.5 20.25A1.5 1.5 0 0 1 3 18.75Z" fill="currentColor" stroke="none" />,
    // `plus` and `check` are lucide's own path data (24 grid, stroke 2, round
    // caps), as are search, close, shuffle, repeat, volume and the fullscreen
    // glyphs above: two hand-drawn glyphs next to a set of library ones is how
    // the pair ended up not matching each other. An earlier drawn plus was
    // filled and 17.25 units wide against a stroked 15-unit tick, so the two
    // marks in one ring had different weights, different corner rounding and
    // different ink sizes. Both are now the library's, drawn with the svg
    // attributes the wrapper already applies.
    //
    // lucide centres `plus` exactly (ink 4..20 both ways). Its `check` is
    // `M20 6 9 17l-5-5`, which puts the path box half a unit above the grid
    // centre, and the stroke widens that: the round join under the elbow
    // bulges a full stroke unit below the box while the 45-degree caps at the
    // tips bulge 0.71 above, so the ink box the eye sees sits 0.145 lower
    // again. In the 26px button that measured 0.31px high - 8.38px of green
    // above the tick against 9.00 below, next to a plus drawn dead centre -
    // and that is what read as off. The path is therefore moved down 0.35,
    // which puts the ink box on the disc centre within a pixel-grid step
    // (8.62 and 8.75 at 8x, measured on the real button). It leaves the mass
    // 0.34 low, and cannot not: a tick's elbow is where its weight is, so the
    // silhouette and the mass cannot both be on 12, and against a circle the
    // silhouette is the one being compared.
    add: <path d="M12 5v14M5 12h14" />,
    check: <path d="M20 6.35 9 17.35l-5-5" />,
    alert: <><circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/></>,
    info: <><circle cx="12" cy="12" r="10"/><line x1="12" y1="16" x2="12" y2="12"/><line x1="12" y1="8" x2="12.01" y2="8"/></>,
    // the triangle needs its ink 0.75 right of centre: a box-centred play
    // glyph reads pulled towards its base, which is exactly what the old
    // -1.145 nudge made worse.
    play: <path d="M3.533 2.569A1.05 1.05 0 0 1 5.108 1.658L21.443 11.09A1.05 1.05 0 0 1 21.443 12.908L5.108 22.34A1.05 1.05 0 0 1 3.533 21.431L3.533 2.569Z" fill="currentColor" stroke="none" />,
    pause: <path d="M7.2 3A1.05 1.05 0 0 0 6.15 4.05L6.15 19.95A1.05 1.05 0 0 0 7.2 21L9.6 21A1.05 1.05 0 0 0 10.65 19.95L10.65 4.05A1.05 1.05 0 0 0 9.6 3L8.55 3ZM14.4 3A1.05 1.05 0 0 0 13.35 4.05L13.35 19.95A1.05 1.05 0 0 0 14.4 21L16.8 21A1.05 1.05 0 0 0 17.85 19.95L17.85 4.05A1.05 1.05 0 0 0 16.8 3L14.4 3Z" fill="currentColor" stroke="none" />,
    prev: <path d="M4.95 1.5A1.05 1.05 0 0 1 6 2.55L6 10.275L20.925 1.659A1.05 1.05 0 0 1 22.5 2.568L22.5 21.43A1.05 1.05 0 0 1 20.925 22.341L6 13.723L6 21.45A1.05 1.05 0 0 1 4.95 22.5L2.55 22.5A1.05 1.05 0 0 1 1.5 21.45L1.5 2.55A1.05 1.05 0 0 1 2.55 1.5L4.95 1.5Z" fill="currentColor" stroke="none" />,
    next: <path d="M19.05 1.5A1.05 1.05 0 0 0 18 2.55L18 10.275L3.075 1.66A1.05 1.05 0 0 0 1.5 2.568L1.5 21.43A1.05 1.05 0 0 0 3.075 22.341L18 13.723L18 21.45A1.05 1.05 0 0 0 19.05 22.5L21.45 22.5A1.05 1.05 0 0 0 22.5 21.45L22.5 2.55A1.05 1.05 0 0 0 21.45 1.5L19.05 1.5Z" fill="currentColor" stroke="none" />,
    clock: <><circle cx="12" cy="12" r="9"/><polyline points="12 7 12 12 15 14"/></>,
    shuffle: <><polyline points="15.5 3 20.5 3 20.5 8"/><line x1="3.5" y1="20" x2="20.5" y2="3"/><polyline points="20.5 16 20.5 21 15.5 21"/><line x1="14.5" y1="15" x2="20.5" y2="21"/><line x1="3.5" y1="4" x2="8.5" y2="9"/></>,
    // shuffle with a sparkle in the gap left of the long stroke; its tips
    // keep a full stroke unit clear of both lines.
    smartShuffle: <><polyline points="15.5 3 20.5 3 20.5 8"/><line x1="3.5" y1="20" x2="20.5" y2="3"/><polyline points="20.5 16 20.5 21 15.5 21"/><line x1="14.5" y1="15" x2="20.5" y2="21"/><line x1="3.5" y1="4" x2="8.5" y2="9"/><path d="M5 10Q5.6 11.9 7.5 12.5Q5.6 13.1 5 15Q4.4 13.1 2.5 12.5Q4.4 11.9 5 10Z" fill="currentColor" stroke="none"/></>,
    repeat: <><path d="m17 2 4 4-4 4"/><path d="M3 11v-1a4 4 0 0 1 4-4h14"/><path d="m7 22-4-4 4-4"/><path d="M21 13v1a4 4 0 0 1-4 4H3"/></>,
    volume: <><polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5"/><path d="M15.54 8.46a5 5 0 0 1 0 7.07"/></>,
    fullscreen: <><polyline points="15 3 21 3 21 9"/><polyline points="9 21 3 21 3 15"/><line x1="21" y1="3" x2="14" y2="10"/><line x1="3" y1="21" x2="10" y2="14"/></>,
    exitFullscreen: <><polyline points="4 14 10 14 10 20"/><polyline points="20 10 14 10 14 4"/><line x1="14" y1="10" x2="21" y2="3"/><line x1="3" y1="21" x2="10" y2="14"/></>,
  };
  return <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">{children || p[name]}</svg>;
}

function TooltipLayer() {
  const [tooltip, setTooltip] = useState(null);
  useLayoutEffect(() => {
    if (!tooltip) return;
    const node = document.querySelector('.app-tooltip');
    if (!node) return;
    const halfWidth = node.getBoundingClientRect().width / 2;
    const left = Math.max(12 + halfWidth, Math.min(window.innerWidth - 12 - halfWidth, tooltip.left));
    if (left !== tooltip.left) setTooltip((current) => current === tooltip ? { ...current, left } : current);
  }, [tooltip]);
  useEffect(() => {
    let timer = 0;
    let target = null;
    let watch = null;
    const show = (event) => {
      const node = event.target?.closest?.('[data-tooltip]');
      if (!node || !node.dataset.tooltip || node.disabled) return;
      // Focus moved by code (after a click) is not keyboard focus and gets no tooltip.
      if (event.type === 'focusin' && !node.matches(':focus-visible')) return;
      target = node;
      // A tooltip on screen follows its control's label, so Play turns into Pause with it.
      watch?.disconnect();
      watch = new MutationObserver(() => setTooltip((t) => t && node.dataset.tooltip ? { ...t, text: node.dataset.tooltip } : t));
      watch.observe(node, { attributes: true, attributeFilter: ['data-tooltip'] });
      clearTimeout(timer);
      timer = setTimeout(() => {
        const rect = node.getBoundingClientRect();
        const left = rect.left + rect.width / 2;
        const above = rect.top > 44;
        setTooltip({ text: node.dataset.tooltip, left, top: above ? rect.top - 8 : rect.bottom + 8, above });
      }, event.type === 'focusin' ? 0 : 420);
    };
    const hide = (event) => {
      if (target && event.relatedTarget && target.contains(event.relatedTarget)) return;
      clearTimeout(timer); target = null; watch?.disconnect(); setTooltip(null);
    };
    const dismiss = () => { clearTimeout(timer); target = null; watch?.disconnect(); setTooltip(null); };
    document.addEventListener('mouseover', show);
    document.addEventListener('mouseout', hide);
    document.addEventListener('pointerdown', dismiss);
    document.addEventListener('focusin', show);
    document.addEventListener('focusout', hide);
    return () => {
      clearTimeout(timer);
      watch?.disconnect();
      document.removeEventListener('pointerdown', dismiss);
      document.removeEventListener('mouseover', show);
      document.removeEventListener('mouseout', hide);
      document.removeEventListener('focusin', show);
      document.removeEventListener('focusout', hide);
    };
  }, []);
  if (!tooltip) return null;
  return <div className={`app-tooltip ${tooltip.above ? 'above' : 'below'}`} role="tooltip" style={{ left: tooltip.left, top: tooltip.top }}>{tooltip.text}</div>;
}

function updateStepsText(current, latest) {
  const from = String(current || '').match(/\\d+/g), to = String(latest || '').match(/\\d+/g);
  if (!from || !to) return 'a new version';
  const a = from.slice(0, 3).map(Number), b = to.slice(0, 3).map(Number);
  while (a.length < 3) a.push(0);
  while (b.length < 3) b.push(0);
  const count = a[0] !== b[0] || a[1] !== b[1] ? 1 : Math.max(1, b[2] - a[2]);
  return `${count} version${count === 1 ? '' : 's'} forward`;
}

// The seek bar reads the audio clock itself: letting every timeupdate
// re-render the whole app (four times a second, forever) is what grew the
// web content process's heap. This widget is a handful of nodes.
// The control a dialog should hand focus back to. A click does not always
// focus a button (Safari never does), so the press is remembered as well.
let lastOutside = null;
const remember = (event) => {
  const node = event.target?.closest?.('button,a,[tabindex],input');
  if (node && !node.closest('[aria-modal="true"]')) lastOutside = node;
};
document.addEventListener('pointerdown', remember, true);
document.addEventListener('focusin', remember, true);

// A dialog takes focus when it opens, keeps Tab inside itself, and gives focus
// back to whatever opened it.
function useDialogFocus(open, selector, container) {
  useEffect(() => {
    if (!open) return undefined;
    const opener = lastOutside;
    const frame = requestAnimationFrame(() => document.querySelector(selector)?.focus());
    const trap = (event) => {
      const boxes = container ? [...document.querySelectorAll(container)] : [];
      if (event.key !== 'Tab' || !boxes.length) return;
      const stop = 'button:not([tabindex="-1"]),input:not([tabindex="-1"]),[tabindex]:not([tabindex="-1"])';
      const items = boxes.flatMap((box) => [...box.querySelectorAll(stop)]).filter((el) => !el.disabled && el.offsetParent && !el.closest('[inert]'));
      if (!items.length) return;
      const first = items[0], last = items[items.length - 1];
      const inside = boxes.some((box) => box.contains(document.activeElement));
      if (event.shiftKey ? document.activeElement === first || !inside : document.activeElement === last || !inside) {
        event.preventDefault();
        (event.shiftKey ? last : first).focus();
      }
    };
    document.addEventListener('keydown', trap);
    return () => {
      cancelAnimationFrame(frame);
      document.removeEventListener('keydown', trap);
      // After every cleanup has run, so an overlay's inert has already lifted.
      requestAnimationFrame(() => { if (opener && document.contains(opener)) opener.focus(); });
    };
  }, [open, selector, container]);
}

// A click anywhere on a settings row flips its switch, so the target is the row.
const toggleRow = (event) => {
  if (!event.target.closest('button,input,a')) event.currentTarget.querySelector('.setting-switch')?.click();
};

const agoText = (ms, now) => {
  const s = Math.max(0, Math.round((now - ms) / 1000));
  if (s < 10) return 'just now';
  if (s < 60) return `${s}s ago`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m} min ago`;
  return `${Math.floor(m / 60)} h ago`;
};

const stopRowClick = (event) => event.stopPropagation();

function SyncSettings({ status, setStatus, toast }) {
  const [addr, setAddr] = useState('');
  const [code, setCode] = useState('');
  const [connecting, setConnecting] = useState(false);
  const [connectError, setConnectError] = useState('');
  const hub = status?.hub;
  const peer = status?.peer;
  const now = Date.now();

  const call = (path, body) => postJSON(path, body).then((st) => {
    if (st?.hub) setStatus(st);
    else toast(st?.error || 'sync failed');
  }, () => toast('Sync request failed'));

  const connect = async (event) => {
    event.preventDefault();
    if (connecting || !addr.trim() || !code.trim()) return;
    setConnecting(true);
    setConnectError('');
    try {
      const st = await postJSON('/api/sync/peer', { addr: addr.trim(), code: code.trim() });
      if (st?.error) setConnectError(st.error);
      else { setStatus(st); setAddr(''); setCode(''); }
    } catch {
      setConnectError('could not reach this device');
    } finally {
      setConnecting(false);
    }
  };

  return <section className="settings-group">
    <h3 className="settings-label">Sync</h3>
    <div className="settings-card">
      <div className="setting-row" onClick={toggleRow}>
        <div className="setting-copy">
          <b>Share this device</b>
          {!hub?.on && <small>Let your other devices sync playlists with this one</small>}
          {hub?.on && <div className="sync-details" onClick={stopRowClick}>
            {hub.addrs?.length ? hub.addrs.map((a) => <div key={a}><span className="sync-k">Address</span><code className="sync-text">{`${a}:${hub.port}`}</code></div>) : <small>No network address found</small>}
            <div><span className="sync-k">Code</span><code className="sync-text">{hub.code}</code></div>
            <button type="button" className="setting-act" onClick={() => call('/api/sync/hub', { on: true, new_code: true })}>New code</button>
          </div>}
          {hub?.last_peer && <small>Last synced with {hub.last_peer.name} {agoText(hub.last_peer.at, now)}</small>}
          {hub?.error && <small className="sync-error">{hub.error}</small>}
        </div>
        <button className={`setting-switch ${hub?.on ? 'enabled' : ''}`} role="switch" aria-checked={!!hub?.on} aria-label="Share this device" disabled={!hub} onClick={() => call('/api/sync/hub', { on: !hub?.on })}><i/></button>
      </div>
      {peer ? <div className="setting-row sync-row">
        <div className="setting-copy">
          <b>Sync with another device</b>
          <small>{peer.ok_at ? `Synced with ${peer.name || peer.addr} · ${agoText(peer.ok_at, now)}` : peer.busy ? 'Syncing...' : 'Not synced yet'}</small>
          {peer.error && <small className="sync-error">{peer.error}</small>}
        </div>
        <div className="sync-actions">
          <button type="button" className="setting-act" disabled={peer.busy} onClick={() => call('/api/sync/now', {})}>Sync now</button>
          <button type="button" className="setting-act sync-quiet" onClick={() => call('/api/sync/peer', { addr: '' })}>Disconnect</button>
        </div>
      </div> : <form className="setting-row sync-row" onSubmit={connect}>
        <div className="setting-copy">
          <b>Sync with another device</b>
          <small>Enter the address and code shown on the other device</small>
          {connectError && <small className="sync-error">{connectError}</small>}
        </div>
        <div className="sync-fields">
          <div className="link-input-wrap sync-input">
            <label htmlFor="syncAddr" className="sr-only">Address</label>
            <input id="syncAddr" value={addr} onChange={(event) => setAddr(event.target.value)} placeholder="192.168.1.23:8422" autoComplete="off" autoCapitalize="none" spellCheck={false} disabled={connecting}/>
          </div>
          <div className="link-input-wrap sync-input">
            <label htmlFor="syncCode" className="sr-only">Code</label>
            <input id="syncCode" value={code} onChange={(event) => setCode(event.target.value)} placeholder="XXXX-XXXX-XXXX" autoCapitalize="characters" autoComplete="off" spellCheck={false} disabled={connecting}/>
          </div>
          <button className="setting-act" type="submit" disabled={connecting || !addr.trim() || !code.trim()}>{connecting ? 'Connecting...' : 'Connect'}</button>
        </div>
      </form>}
    </div>
  </section>;
}

const sizeText = (bytes) => {
  if (bytes < 1e6) return `${Math.round(bytes / 1e3)} KB`;
  if (bytes < 1e9) return `${Math.round(bytes / 1e6)} MB`;
  return `${(bytes / 1e9).toFixed(1)} GB`;
};

// The server downloads every playlist song ahead of time (bg_status in
// serve_web.py); this is its one-line report.
const bgCacheText = (bg) => {
  const failed = bg.failed?.length ? ` · ${bg.failed.length} could not be found` : '';
  if (bg.state === 'paused') return `Downloading paused: YouTube asked us to slow down${failed}`;
  const left = Math.max(0, bg.missing - (bg.failed?.length || 0));
  if (!left) return `Every playlist song is downloaded${failed}`;
  return `Downloading ${left} more playlist song${left === 1 ? '' : 's'} in the background${failed}`;
};

// Downloaded audio is a cache: every track is fetched again when it next plays.
function CacheSettings({ audioRef, cacheRef, toast }) {
  const [stats, setStats] = useState(null);
  const [clearing, setClearing] = useState(false);
  useEffect(() => { API('/api/cache').then(setStats, () => {}); }, []);

  const clear = async () => {
    if (!window.confirm('Delete every downloaded song? Playlists stay, and each song is matched again and downloaded again in the background.')) return;
    // Spare the track that is playing, so clearing does not cut it off.
    const playing = decodeURIComponent((audioRef.current?.src || '').split('/lib/')[1] || '');
    const keep = playing ? [playing.replace(/\.[^.]+$/, '').replace(/_preview$/, '')] : [];
    setClearing(true);
    try {
      const before = stats?.bytes || 0;
      const st = await postJSON('/api/cache/clear', { keep });
      // The page's copy of the song -> video pairings goes too, or a stale
      // match would skip the fresh search and download the same wrong video.
      Object.keys(cacheRef.current).forEach((key) => { if (!keep.includes(cacheRef.current[key])) delete cacheRef.current[key]; });
      try { localStorage.setItem('kot_ytcache', JSON.stringify(cacheRef.current)); } catch {}
      setStats(st);
      toast(`Freed ${sizeText(Math.max(0, before - st.bytes))}`);
    } catch {
      toast('Could not clear the song cache');
    } finally {
      setClearing(false);
    }
  };

  // Saved matches alone are worth clearing: a wrong one outlives its file.
  const empty = stats && !stats.bytes && !stats.matches && !Object.keys(cacheRef.current || {}).length;
  return <section className="settings-group">
    <h3 className="settings-label">Storage</h3>
    <div className="settings-card">
      <div className="setting-row">
        <div className="setting-copy">
          <b>Song cache</b>
          <small>{!stats ? 'Checking...' : empty ? 'No downloaded songs' : `${stats.tracks} song${stats.tracks === 1 ? '' : 's'} · ${sizeText(stats.bytes)}`}</small>
          {stats?.bg && stats.bg.state !== 'off' && <small id="bgCacheStatus">{bgCacheText(stats.bg)}</small>}
        </div>
        <button type="button" id="clearCacheBtn" className="setting-act" disabled={!stats || empty || clearing} onClick={clear}>{clearing ? 'Clearing...' : 'Clear'}</button>
      </div>
    </div>
  </section>;
}

// A list that is one tab stop: arrows move between rows, Enter or Space plays.
const rowKeys = (fn, onTop, isLogicalFirst = false) => (event) => {
  if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
    event.preventDefault();
    const rows = [...(event.currentTarget.closest('#fsQrows, #dfsQrows, #tbl')?.querySelectorAll('[role=button]') || [])];
    const idx = rows.indexOf(event.currentTarget);
    if (event.key === 'ArrowUp' && isLogicalFirst && onTop) { onTop(); return; }
    rows[idx + (event.key === 'ArrowDown' ? 1 : -1)]?.focus();
  } else if (event.key === 'Escape' && onTop) {
    event.preventDefault();
    event.stopPropagation();
    onTop();
  } else onActivate(fn)(event);
};

// Enter or Space on a focusable card does what a click does.
const onActivate = (fn) => (event) => {
  if (event.target !== event.currentTarget || (event.key !== 'Enter' && event.key !== ' ')) return;
  event.preventDefault();
  fn();
};

function SeekBar({ audioRef, duration, seekTo, handlers, full, decor }) {
  const [pos, setPos] = useState(0);
  useEffect(() => {
    const audio = audioRef.current;
    if (!audio) return undefined;
    const onTime = () => setPos(audio.currentTime || 0);
    const onReset = () => setPos(0);
    audio.addEventListener('timeupdate', onTime);
    audio.addEventListener('seeked', onTime);
    audio.addEventListener('loadstart', onReset);
    audio.addEventListener('emptied', onReset);
    onTime();
    return () => {
      audio.removeEventListener('timeupdate', onTime);
      audio.removeEventListener('seeked', onTime);
      audio.removeEventListener('loadstart', onReset);
      audio.removeEventListener('emptied', onReset);
    };
  }, [audioRef]);
  return <div className={full ? 'fs-seek' : ''} id={full ? 'fsSeek' : 'prow'}><span className="ptime" id={full ? 'fsCur' : 'curt'}>{secs(pos)}</span><div className={full ? 'fs-progress' : ''} id={full ? 'fsProg' : 'prog'} {...(decor ? { 'aria-hidden': true } : handlers)} role={decor ? undefined : 'slider'} tabIndex={duration && !decor ? 0 : -1} aria-label="Seek" aria-valuemin={0} aria-valuemax={Math.round(duration || 0)} aria-valuenow={Math.round(pos)} aria-valuetext={`${secs(pos)} of ${secs(duration)}`} onKeyDown={(event) => {
    const audio = audioRef.current;
    const step = { ArrowRight: 5, ArrowUp: 5, ArrowLeft: -5, ArrowDown: -5, PageUp: 30, PageDown: -30 }[event.key];
    if (!audio?.src || !duration || (step === undefined && event.key !== 'Home' && event.key !== 'End')) return;
    event.preventDefault();
    seekTo(event.key === 'Home' ? 0 : event.key === 'End' ? Math.max(0, duration - 1) : Math.max(0, Math.min(duration, audio.currentTime + step)));
  }}><i id={full ? 'fsProgf' : 'progf'} style={{ width: `${duration ? Math.min(100, pos / duration * 100) : 0}%` }} /></div><span className="ptime" id={full ? 'fsTot' : 'tott'}>{secs(duration)}</span></div>;
}

// Windowed list: only the rows near the viewport exist in the DOM. A long
// playlist otherwise builds thousands of nodes - and one cover layer each -
// in a single render, which is what let the web content process's heap grow
// to hundreds of megabytes. Both .row and .srow are height:56px.
// Each row is positioned at its fixed y inside a fixed-height host instead of
// resizing a top spacer while unmounting a flow sibling: in WKWebView that
// spacer+removal pair triggers a +/-56px scroll jump on every row boundary.
const ROW_H = 56;
const WINDOW_ROWS = 80; // below this, render everything: no listener, no windowing
function WindowList({ count, renderRow }) {
  const OVERSCAN = 10;
  const hostRef = useRef(null);
  const [range, setRange] = useState({ start: 0, end: Math.min(count, 40), firstVisible: 0 });
  useEffect(() => {
    const scroller = document.getElementById('main');
    const host = hostRef.current;
    if (!scroller || !host) return undefined;
    let frame = 0;
    const update = () => {
      frame = 0;
      const hostTop = host.getBoundingClientRect().top - scroller.getBoundingClientRect().top + scroller.scrollTop;
      const relTop = scroller.scrollTop - hostTop;
      const relBottom = relTop + scroller.clientHeight;
      const start = Math.max(0, Math.floor(relTop / ROW_H) - OVERSCAN);
      const end = Math.min(count, Math.ceil(relBottom / ROW_H) + OVERSCAN);
      const firstVisible = count > 0 ? Math.max(start, Math.min(end - 1, Math.max(0, Math.floor(relTop / ROW_H)))) : 0;
      setRange((prev) => (prev.start === start && prev.end === end && prev.firstVisible === firstVisible ? prev : { start, end, firstVisible }));
    };
    const schedule = () => { if (!frame) frame = requestAnimationFrame(update); };
    scroller.addEventListener('scroll', schedule, { passive: true });
    const observer = typeof ResizeObserver !== 'undefined' ? new ResizeObserver(schedule) : null;
    if (observer) observer.observe(scroller);
    update();
    return () => {
      scroller.removeEventListener('scroll', schedule);
      if (observer) observer.disconnect();
      if (frame) cancelAnimationFrame(frame);
    };
  }, [count]);
  const start = Math.min(range.start, count);
  const end = Math.min(range.end, count);
  const firstVisible = Math.max(start, Math.min(Math.max(start, end - 1), range.firstVisible));
  return <div ref={hostRef} style={{ position: 'relative', height: count * ROW_H, overflowAnchor: 'none' }}>
    {Array.from({ length: Math.max(0, end - start) }, (_, k) => {
      const idx = start + k;
      return <div key={idx} style={{ position: 'absolute', top: idx * ROW_H, left: 0, right: 0 }}>
        {renderRow(idx, idx === firstVisible)}
      </div>;
    })}
  </div>;
}

function App() {
  useEffect(() => { window.__kotReactReady?.(); }, []);
  const audioRef = useRef(null);
  const cacheRef = useRef(null);
  if (!cacheRef.current) {
    try { cacheRef.current = JSON.parse(localStorage.getItem('kot_ytcache') || '{}'); } catch { cacheRef.current = {}; }
  }
  // A remembered id and the file it wrote are the only reason a song is not
  // downloaded twice. That map used to live in localStorage alone, so cleared
  // web data, a second device, or a track whose title/artist reads slightly
  // differently sent a song already on disk back through a fresh search - and
  // a search can answer with a different video, which downloads a second copy
  // under its own id. Mirror it on the server, next to the library, and merge
  // that back on load: what is already downloaded stays downloaded.
  const rememberId = useCallback((key, id) => {
    if (!key) return;
    if (id) cacheRef.current[key] = id; else delete cacheRef.current[key];
    try { localStorage.setItem('kot_ytcache', JSON.stringify(cacheRef.current)); } catch {}
    try { postJSON('/api/trackids', { ids: { [key]: id || '' } }).catch(() => {}); } catch {}
  }, []);
  useEffect(() => {
    // The server's list is the truth: it names only pairings whose file is
    // still in the library. Local entries it lacks go back to it with
    // `check`, which keeps the ones still on disk and answers `gone` for the
    // rest, so a deleted wrong match is searched again instead of re-fetched.
    const save = () => { try { localStorage.setItem('kot_ytcache', JSON.stringify(cacheRef.current)); } catch {} };
    API('/api/trackids').then((known) => {
      known = known || {};
      const localOnly = {};
      Object.entries(cacheRef.current).forEach(([key, id]) => { if (id && key && !known[key]) localOnly[key] = id; });
      Object.entries(known).forEach(([key, id]) => { if (id && key) cacheRef.current[key] = id; });
      save();
      const keys = Object.keys(localOnly);
      for (let i = 0; i < keys.length; i += 500) {
        const ids = Object.fromEntries(keys.slice(i, i + 500).map((k) => [k, localOnly[k]]));
        postJSON('/api/trackids', { ids, check: true }).then((r) => {
          (r?.gone || []).forEach((key) => { if (cacheRef.current[key] === ids[key]) delete cacheRef.current[key]; });
          save();
        }).catch(() => {});
      }
    }).catch(() => {});
  }, []);
  // The background recheck replaces wrong uploads while the app is open.
  useEffect(() => {
    const timer = setInterval(() => {
      API('/api/trackids').then((known) => { Object.assign(cacheRef.current, known || {}); }).catch(() => {});
    }, 300000);
    return () => clearInterval(timer);
  }, []);
  const coverCacheRef = useRef({});
  const jobsRef = useRef(new Map());
  const prefetchRef = useRef(new Set());
  const prefetchJobsRef = useRef(new Map());
  const prefetchTrackRef = useRef(null);
  const requestRef = useRef(0);
  const playbackEpoch = useRef(0);
  const lastNowPlaying = useRef({ key: '', at: 0, duration: 0 });
  const warmedPlaylists = useRef(new Map());
  const [links, setLinks] = useState([]);
  const [view, setView] = useState({ type: 'home' });
  const [plStuck, setPlStuck] = useState(false);
  // The playlist header scrolls away under #main; once it is gone, keep a
  // compact copy of the heading pinned beside the action row.
  useEffect(() => {
    const main = document.getElementById('main');
    if (!main) return undefined;
    const onScroll = () => {
      const head = document.getElementById('plhead');
      setPlStuck(!!head && main.scrollTop >= head.offsetHeight - 8);
    };
    main.addEventListener('scroll', onScroll, { passive: true });
    onScroll();
    return () => main.removeEventListener('scroll', onScroll);
  }, [view]);
  const [playlist, setPlaylist] = useState([]);
  const [playlistFilterState, setPlaylistFilterState] = useState({ view: null, value: '' });
  const playlistFilter = playlistFilterState.view === view ? playlistFilterState.value : '';
  const setPlaylistFilter = useCallback((value) => setPlaylistFilterState({ view, value }), [view]);
  const deferredRawFilter = useDeferredValue(playlistFilter);
  const deferredPlaylistFilter = playlistFilter ? deferredRawFilter : '';
  const [playlistSearchState, setPlaylistSearchState] = useState({ view: null, open: false });
  const playlistSearchOpen = playlistSearchState.view === view ? playlistSearchState.open : false;
  const setPlaylistSearchOpen = useCallback((open) => setPlaylistSearchState({ view, open }), [view]);
  const plSearchInputRef = useRef(null);
  const prevFilterRef = useRef('');
  useEffect(() => {
    prevFilterRef.current = '';
  }, [view]);
  useEffect(() => {
    if (prevFilterRef.current === playlistFilter) return;
    prevFilterRef.current = playlistFilter;
    const main = document.getElementById('main');
    const head = document.getElementById('plhead');
    if (main && head && main.scrollTop > head.offsetHeight) {
      main.scrollTop = head.offsetHeight;
    }
  }, [playlistFilter]);
  const indexedPlaylist = useMemo(() => indexPlaylist(playlist), [playlist]);
  const filteredPlaylist = useMemo(() => filterPlaylist(indexedPlaylist, deferredPlaylistFilter), [indexedPlaylist, deferredPlaylistFilter]);
  const [query, setQuery] = useState('');
  const [results, setResults] = useState([]);
  const [searching, setSearching] = useState(false);
  const [queue, setQueue] = useState([]);
  const [currentIndex, setCurrentIndex] = useState(-1);
  const [playingPlaylist, setPlayingPlaylist] = useState('');
  const [lastPlaylist, setLastPlaylist] = useState(() => { try { return localStorage.getItem('kot_last_playlist') || ''; } catch { return ''; } });
  useEffect(() => {
    if (!playingPlaylist) return;
    setLastPlaylist(playingPlaylist);
    try { localStorage.setItem('kot_last_playlist', playingPlaylist); } catch {}
  }, [playingPlaylist]);
  const [notifyTrackChanges, setNotifyTrackChanges] = useState(() => { try { return localStorage.getItem('kot_notify_track_changes') !== '0'; } catch { return true; } });
  // 0 off, 1 shuffle, 2 smart shuffle: shuffle that mixes a recommended song
  // in after every few of yours and steers those picks by what you skip and
  // what you play to the end (see the smart shuffle block below).
  const [shuffleMode, setShuffleMode] = useState(() => { try { const mode = Number(localStorage.getItem('kot_shuf')); return mode === 1 || mode === 2 ? mode : 0; } catch { return 0; } });
  const shuffle = shuffleMode > 0, smartShuffle = shuffleMode === 2;
  const [repeat, setRepeat] = useState(() => { try { const value = localStorage.getItem('kot_repeat'); return value === null ? 1 : Number(value); } catch { return 1; } });
  const [shuffleOrder, setShuffleOrder] = useState([]);
  const [shufflePos, setShufflePos] = useState(0);
  const [actualDuration, setActualDuration] = useState(0);
  const [paused, setPaused] = useState(true);
  const [volume, setVolume] = useState(() => { try { const stored = localStorage.getItem('kot_vol'); if (stored === null) return 1; const v = Number(stored); return Number.isFinite(v) ? v * v : 1; } catch { return 1; } });
  const [muted, setMuted] = useState(false);
  const [collapsed, setCollapsed] = useState(() => { try { return localStorage.getItem('kot_side_collapsed') === '1'; } catch { return false; } });
  const [sideDragWidth, setSideDragWidth] = useState(null);
  const [sideResizePreview, setSideResizePreview] = useState(null);
  const sideDrag = useRef(null);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [syncStatus, setSyncStatus] = useState(null);
  const [saveOpen, setSaveOpen] = useState(false);
  const [saveContains, setSaveContains] = useState(null);
  const [linkOpen, setLinkOpen] = useState(false);
  const [narrow, setNarrow] = useState(() => window.matchMedia('(max-width:820px)').matches);
  useEffect(() => {
    if (!settingsOpen) return undefined;
    const onKey = (event) => { if (event.key === 'Escape') setSettingsOpen(false); };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [settingsOpen]);
  useEffect(() => {
    const query = window.matchMedia('(max-width:820px)');
    const onChange = () => setNarrow(query.matches);
    query.addEventListener('change', onChange);
    return () => query.removeEventListener('change', onChange);
  }, []);
  const [linkValue, setLinkValue] = useState('');
  const [busy, setBusy] = useState(false);
  const [toastItems, setToastItems] = useState([]);
  const toastItemsRef = useRef([]);
  const [upNext, setUpNext] = useState(false);
  const upNextGone = useRef(false);
  const [upNextDismissed, setUpNextDismissed] = useState(false);
  const [download, setDownload] = useState(null);
  const [mobilePlayer, setMobilePlayer] = useState(false);
  const [desktopPlayer, setDesktopPlayer] = useState(false);
  const [desktopIdle, setDesktopIdle] = useState(false);
  const [coverMap, setCoverMap] = useState({});
  const [updateState, setUpdateState] = useState(null);
  const [updateMessage, setUpdateMessage] = useState('');
  const [updateBusy, setUpdateBusy] = useState(false);
  const updateCheckManual = useRef(false);
  const updateStatusTimer = useRef(0);
  const toastTimers = useRef(new Map());
  const dragStart = useRef(null);
  const mobileGesture = useRef({ startX: 0, startY: 0, target: null, queueScrollTop: 0, moved: false, openedBySwipe: false, closeTimer: 0 });
  const suppressTapUntil = useRef(0);
  const lastUpNextTrack = useRef('');
  const currentTrack = currentIndex >= 0 ? queue[currentIndex] : null;
  const duration = actualDuration || (currentTrack?.ms ? currentTrack.ms / 1000 : 0);
  const dismissToast = useCallback((id) => {
    clearTimeout(toastTimers.current.get(id));
    toastTimers.current.delete(id);
    const next = toastItemsRef.current.filter((item) => item.id !== id);
    toastItemsRef.current = next;
    setToastItems(next);
  }, []);
  const toast = useCallback((message) => {
    const text = String(message || '');
    const lower = text.toLowerCase();
    const variant = /could not|couldn't|failed|failure|error|unable|no source|not found/.test(lower)
      ? 'error'
      : /added|removed|saved|downloaded|finished|ready/.test(lower) ? 'success' : text.endsWith('…') ? 'loading' : 'default';
    const existing = toastItemsRef.current.find((item) => item.message === text);
    const id = existing?.id || `toast-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`;
    clearTimeout(toastTimers.current.get(id));
    const next = [{ id, message: text, variant }, ...toastItemsRef.current.filter((item) => item.id !== id)].slice(0, 3);
    toastItemsRef.current.forEach((item) => {
      if (!next.some((current) => current.id === item.id)) {
        clearTimeout(toastTimers.current.get(item.id));
        toastTimers.current.delete(item.id);
      }
    });
    toastItemsRef.current = next;
    setToastItems(next);
    const timer = setTimeout(() => dismissToast(id), variant === 'error' ? 8000 : 4000);
    toastTimers.current.set(id, timer);
  }, [dismissToast]);
  // Playback bar: a Spotify-style add-to-playlist control. The button's green
  // state tracks the playlist that is open; the menu manages every playlist.
  const inCurrentPlaylist = !!(currentTrack && saveContains && Object.values(saveContains).some(Boolean));
  const refreshSaveContains = useCallback(() => {
    if (!currentTrack) return;
    API(`/api/links/contains?t=${encodeURIComponent(currentTrack.t || '')}&a=${encodeURIComponent(currentTrack.a || '')}`)
      .then((j) => setSaveContains(j.contains || {}))
      .catch(() => setSaveContains({}));
  }, [currentTrack]);
  useEffect(() => { refreshSaveContains(); }, [refreshSaveContains]);
  // The tab names what is playing, like any music player's window title.
  useEffect(() => { document.title = currentTrack ? `${currentTrack.t}${currentTrack.a ? ` · ${currentTrack.a}` : ''}` : 'Kotassium'; }, [currentTrack]);
  const toggleSaveMenu = useCallback(() => {
    const next = !saveOpen;
    setSaveOpen(next);
    if (next) refreshSaveContains();
  }, [saveOpen, refreshSaveContains]);
  const togglePlaylistMembership = useCallback(async (link) => {
    if (!currentTrack) return;
    const url = link.url || link.name || '';
    const had = !!(saveContains && saveContains[url]);
    try {
      const result = await postJSON('/api/links/track', { url, op: had ? 'remove' : 'add', track: currentTrack });
      if (result.error) throw new Error(result.error);
      setSaveContains((prev) => ({ ...(prev || {}), [url]: !!result.contains }));
      setLinks((prev) => prev.map((l) => ((l.url || l.name) === url ? { ...l, count: result.count } : l)));
      if (view.type === 'playlist' && view.name === link.name) {
        setPlaylist((prev) => (had ? prev.filter((t) => trackKey(t) !== trackKey(currentTrack)) : [...prev, currentTrack]));
      }
      toast(had ? `Removed from ${link.name}` : `Added to ${link.name}`);
    } catch { toast('Could not update playlist'); }
  }, [currentTrack, saveContains, view, toast]);
  useEffect(() => {
    if (!saveOpen) return undefined;
    const away = (event) => {
      const target = event.target;
      if (!target || !target.closest || !target.closest('#nowsave, .save-menu')) setSaveOpen(false);
    };
    const onKey = (event) => { if (event.key === 'Escape') setSaveOpen(false); };
    document.addEventListener('pointerdown', away);
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('pointerdown', away);
      document.removeEventListener('keydown', onKey);
    };
  }, [saveOpen]);
  useEffect(() => { setSaveOpen(false); setSaveContains(null); }, [currentTrack?.t, currentTrack?.a]);
  const warmCover = useCallback((url) => {
    if (!url || url.startsWith('/cover/') || coverCacheRef.current[url]) return;
    coverCacheRef.current[url] = 'pending';
    fetch(url, { mode: 'cors' }).then((r) => { if (!r.ok) throw new Error('cover fetch failed'); return r.blob(); })
      .then((blob) => new Promise((resolve, reject) => { const reader = new FileReader(); reader.onload = () => resolve(reader.result.split(',')[1]); reader.onerror = reject; reader.readAsDataURL(blob); }))
      .then((data) => postJSON('/api/cover/cache', { url, data }).then((j) => { if (j?.file) { coverCacheRef.current[url] = j.file; setCoverMap((m) => ({ ...m, [url]: j.file })); } }))
      .catch(() => { coverCacheRef.current[url] = null; });
  }, []);
  const trackCover = useCallback((track) => {
    if (!track) return '';
    if (track.cover) return track.cover;
    if (track.source === 'youtube' && track.id) return ytThumb(track.id);
    return ytThumb(cacheRef.current[trackKey(track)]);
  }, []);
  const resolveCover = useCallback((url) => {
    if (!url) return '';
    const key = coverMap[url];
    if (key) return escStyle(`/cover/${key}`);
    warmCover(url);
    return escStyle(url);
  }, [coverMap, warmCover]);

  const loadLinks = useCallback(() => API('/api/links').then((j) => { const rows = j.links || []; setLinks(rows); return rows; }), []);
  const startQueueRef = useRef(null);
  const shuffleRef = useRef(false);
  // Opening a playlist and starting it are two failures, not one. They used to
  // share a catch, so anything the play half threw was reported as "could not
  // open playlist" while the playlist was already on screen and the queue was
  // never started - which is what a prefetch job that rejected did (see
  // prefetchTrack: the warm-up lane is handed a function, not a promise).
  const loadPlaylist = useCallback(async (i, play = false, suppliedLinks = links) => {
    const item = suppliedLinks[i];
    if (!item) return;
    const req = ++requestRef.current;
    // A song picked while this waits on the network outranks the playlist:
    // only playTrack moves the epoch, and requestRef never sees it.
    const epoch = playbackEpoch.current;
    const key = item.url || item.name || '';
    let full = null;
    let tracks = [];
    try {
      const warmed = key && warmedPlaylists.current.get(key);
      full = warmed ? await warmed : null;
      if (req !== requestRef.current) return;
      if (!full?.tracks?.length) {
        warmedPlaylists.current.delete(key);
        full = await API(`/api/links/get?url=${encodeURIComponent(item.url || '')}`);
        if (req !== requestRef.current) return;
      }
      if (full?.error) full = item;
      tracks = (full?.tracks || item.tracks || []).filter((t) => t?.t);
    } catch (error) {
      toast(`Could not open playlist: ${error.message || 'network error'}`);
      return;
    }
    setPlaylist(tracks); setView({ type: 'playlist', name: item.name || 'Playlist' });
    setDrawerOpen(false);
    if (!play || !tracks.length) return;
    try {
      const choice = full?.choice;
      const warmedIndex = choice ? tracks.findIndex((t) => trackKey(t) === trackKey(choice)) : -1;
      if (key && warmedIndex >= 0) {
        // Do not wait for a warm-up: playing joins the same server job and
        // can stream from it. A warm-up that failed is not a playlist that
        // failed, so its job is only forgotten.
        const forget = (value) => { if (value === false) prefetchJobsRef.current.delete(trackKey(choice)); };
        prefetchJobsRef.current.get(trackKey(choice))?.then(forget, () => forget(false));
      }
      if (req !== requestRef.current || epoch !== playbackEpoch.current) return;
      const index = warmedIndex >= 0 ? warmedIndex : (shuffle ? Math.floor(Math.random() * tracks.length) : 0);
      startQueueRef.current(tracks, item.name || 'Playlist', index);
    } catch (error) { toast(error.message || 'Could not start this playlist'); }
  }, [links, shuffle, toast]);

  const chooseNext = useCallback((q = queue, index = currentIndex, shuf = shuffle, order = shuffleOrder, pos = shufflePos) => {
    if (index < 0 || !q.length) return -1;
    if (repeat === 2) return index;
    if (shuf && q.length > 1) return pos < order.length ? order[pos] : -1;
    if (index + 1 < q.length) return index + 1;
    return repeat === 1 && !smartShuffle ? 0 : -1;
  }, [queue, currentIndex, shuffle, smartShuffle, shuffleOrder, shufflePos, repeat]);

  // One toast, one owner: each visible download takes a fresh token, and only
  // the newest token may write the toast or clear it. Picking another song
  // while one is still downloading used to leave both poll loops writing the
  // same state, so the toast flipped between the two every 400ms.
  const downloadOwner = useRef(0);
  const downloadId = useCallback(async (id, label = '', quiet = false, onStream = null) => {
    const token = quiet ? 0 : ++downloadOwner.current;
    const show = (state) => { if (!quiet && token === downloadOwner.current) setDownload(state); };
    show({ label, pct: 0, status: 'queued' });
    if (!quiet) setBusy(true);
    try {
      const start = await API(`/api/ytdl?id=${encodeURIComponent(id)}`);
      if (start.error) throw new Error(start.error);
      if (start.file) return start;
      if (!start.job) throw new Error('No download job returned');
      while (true) {
        const status = await API(`/api/job?id=${encodeURIComponent(start.job)}`);
        if (status.error) throw new Error(status.error);
        const streaming = onStream && status.stream && onStream(status.stream);
        if (streaming && !quiet && token === downloadOwner.current) { setBusy(false); setDownload(null); }
        else show({ label: label || status.label, pct: status.pct || 0, status: status.status });
        if (status.status === 'done') return { file: status.file };
        if (status.status === 'error') throw new Error(status.error || 'Download failed');
        await new Promise((resolve) => setTimeout(resolve, onStream && !streaming ? 150 : 400));
      }
    } finally {
      if (!quiet && token === downloadOwner.current) { setBusy(false); setDownload(null); }
    }
  }, []);

  const runDownload = useCallback(async (id, label = '') => {
    if (jobsRef.current.has(id)) return jobsRef.current.get(id);
    const promise = downloadId(id, label, true).finally(() => jobsRef.current.delete(id));
    jobsRef.current.set(id, promise);
    return promise;
  }, [downloadId]);

  // The slider's value is `volume`; audio.volume is that times the song's gain,
  // so never read the slider back from the element.
  const loudRef = useRef(null);
  const loudToken = useRef(null); // the newest load owns loudRef
  const volumeRef = useRef(volume);
  volumeRef.current = volume;
  const applyVolume = useCallback(() => {
    const audio = audioRef.current;
    if (audio) audio.volume = Math.max(0, Math.min(1, volumeRef.current * levelGain(loudRef.current, audio.currentTime)));
  }, []);

  // The song playing from /api/stream while it downloads: {id, epoch, whole,
  // file}. `file` is its library file once that exists.
  const streamRef = useRef(null);
  const liveStream = useCallback(() => {
    const stream = streamRef.current;
    return stream && stream.epoch === playbackEpoch.current && /\/api\/(stream|hls)/.test(audioRef.current?.src) ? stream : null;
  }, []);
  const startStream = useCallback((id, epoch) => {
    const audio = audioRef.current;
    if (!audio || epoch !== playbackEpoch.current) return false;
    if (streamRef.current?.epoch === epoch && streamRef.current.id === id) return true;
    streamRef.current = { id, epoch };
    loudRef.current = GUESS_LOUD; applyVolume();
    audio.src = streamUrl(id);
    audio.play().catch(() => {});
    return true;
  }, [applyVolume]);
  // Load `src` and carry on at `at`.
  const reopen = useCallback((src, at, play = true) => {
    const audio = audioRef.current;
    const resume = () => {
      audio.removeEventListener('loadedmetadata', resume);
      if (!audio.src.endsWith(src)) return;
      const to = typeof at === 'function' ? at() : at;
      const jump = () => { if (to > 0) { try { audio.currentTime = to; } catch {} } };
      jump();
      // A jump made this early is sometimes dropped and the song starts over.
      audio.addEventListener('playing', () => { if (audio.src.endsWith(src) && audio.currentTime < to - 3) jump(); }, { once: true });
      if (play) audio.play().catch(() => {});
    };
    audio.addEventListener('loadedmetadata', resume);
    audio.src = src;
    audio.load();
  }, []);
  // Every seek goes through here. WebKitGTK plays a running download front to
  // back and ignores jumps in it (though audio.seekable says otherwise), so the
  // song is opened again at the new place, where seeking works.
  const seekTo = useCallback((at) => {
    const audio = audioRef.current;
    if (!audio?.src) return;
    const stream = liveStream();
    if (!stream || ((APPLE || stream.whole) && audio.readyState > 0)) { audio.currentTime = at; return; }
    stream.at = at;
    if (stream.whole) return;
    const play = !audio.paused || audio.ended;
    stream.whole = true;
    reopen(stream.file ? `/lib/${encodeURIComponent(stream.file)}` : streamUrl(stream.id, true), () => stream.at, play);
  }, [liveStream, reopen]);

  const playTrackRef = useRef(null);
  const findCandidates = useCallback(async (track, onStream = null) => {
    // The server chooses, downloads and compares the audio with Spotify's
    // preview (pick_song in serve_web.py). What it answers is already on disk.
    if (!track.source) {
      let none = '';
      const token = ++downloadOwner.current;
      const mine = () => token === downloadOwner.current;
      setBusy(true);
      try {
        const start = await postJSON('/api/pick', { t: track.t || '', a: track.a || '', album: track.album || '', ms: Math.round(Number(track.ms) || 0) });
        while (start.job) {
          const status = await API(`/api/job?id=${encodeURIComponent(start.job)}`);
          if (status.vid) return [{ source: 'youtube', id: status.vid, dur: 0 }];
          if (/youtube is refusing/.test(status.error || '')) none = 'YouTube is refusing downloads right now. Try again later';
          if (/no upload matches/.test(status.error || '')) none = `No upload matches ${track.t || 'this song'}`;
          if (status.error || status.status === 'error') break;
          const streaming = onStream && status.stream && onStream(status.stream);
          if (mine()) { setBusy(!streaming); setDownload(streaming ? null : { label: track.t || '', pct: status.pct || 0, status: status.status, tries: status.tries || 1, pick: true }); }
          await new Promise((resolve) => setTimeout(resolve, onStream && !streaming ? 150 : 400));
        }
      } catch {} finally {
        if (mine()) { setBusy(false); setDownload(null); }
      }
      if (none) throw new Error(none);
    }
    const q = `${track.a ? `${track.a} ` : ''}${track.t || ''}`;
    // pick=1 hands the title/artist/length hints to the server, which ranks the
    // YouTube results on them (rank_videos in serve_web.py). Sorting here by
    // |duration - expected| played parodies, covers and concert recordings that
    // happened to run closer to the expected length than the original.
    const target = Math.round((Number(track.ms) || 0) / 1000);
    const response = await API(`/api/search?src=youtube&pick=1&q=${encodeURIComponent(q)}&t=${encodeURIComponent(track.t || '')}&a=${encodeURIComponent(track.a || '')}&d=${target}`);
    const videos = (response.results || []).filter((r) => r.source === 'youtube').slice(0, 8);
    if (videos.length) return videos;
    if (track.source === 'newgrounds' && track.id) return [{ ...track, source: 'newgrounds' }];
    if (track.source === 'soundcloud' && track.id) return [{ ...track, source: 'soundcloud' }];
    const ng = await API(`/api/search?src=newgrounds&q=${encodeURIComponent(q)}&t=${encodeURIComponent(track.t || '')}&a=${encodeURIComponent(track.a || '')}`);
    const newgrounds = (ng.results || []).filter((r) => r.source === 'newgrounds').slice(0, 6);
    if (newgrounds.length) return newgrounds;
    const soundcloud = await API(`/api/search?src=soundcloud&pick=1&q=${encodeURIComponent(q)}&t=${encodeURIComponent(track.t || '')}&a=${encodeURIComponent(track.a || '')}&d=${target}`);
    return (soundcloud.results || []).filter((r) => r.source === 'soundcloud').slice(0, 6);
  }, []);

  const startResolvedTrack = useCallback(async (track, candidates, candidateIndex, cacheKey, cached = false, epoch = playbackEpoch.current) => {
    const audio = audioRef.current;
    if (!audio || !track || epoch !== playbackEpoch.current) return;
    const candidate = candidates[candidateIndex];
    if (!candidate) { toast(`Could not find a matching source for ${track.t || 'track'}`); return; }
    try {
      // Play meanwhile only what was already checked or clicked; the picks
      // findCandidates returns are downloaded by now.
      const early = candidateIndex === 0 && (cached || track.source === 'youtube') ? (id) => startStream(id, epoch) : null;
      const result = await downloadId(candidate.id, track.t, false, early);
      if (epoch !== playbackEpoch.current) return;
      const stream = streamRef.current;
      if (stream?.epoch === epoch && stream.id === candidate.id) {
        // Already playing. Leave it alone, only level it.
        stream.file = result.file;
        if (!cached) rememberId(cacheKey, candidate.id);
        stream.ready?.();
        const owner = loudToken.current = {};
        loadLoudness(result.file).then((loud) => {
          if (typeof loud?.lufs !== 'number') return;
          let n = 0;
          const glide = () => {
            if (owner !== loudToken.current) return;
            n += 1;
            loudRef.current = n < 20 ? { lufs: GUESS_LOUD.lufs + (loud.lufs - GUESS_LOUD.lufs) * n / 20 } : loud;
            applyVolume();
            if (n < 20) setTimeout(glide, 100);
          };
          glide();
        });
        return;
      }
      streamRef.current = null;
      const expected = Number(track.ms) || 0;
      const pending = { trackKey: trackKey(track), candidates, index: candidateIndex, expected, cacheKey, cached, id: candidate.id, epoch };
      audio.dataset.pending = JSON.stringify(pending);
      setActualDuration(0);
      // A slow measurement holds the song back for 4s at most; the gain then
      // follows when it arrives.
      const token = loudToken.current = {};
      loudRef.current = null;
      const measured = loadLoudness(result.file).then((loud) => {
        if (token === loudToken.current) { loudRef.current = loud; applyVolume(); }
      });
      await Promise.race([measured, new Promise((resolve) => setTimeout(resolve, 4000))]);
      if (epoch !== playbackEpoch.current) return;
      audio.src = `/lib/${encodeURIComponent(result.file)}`;
      await audio.play();
    } catch (error) {
      // AbortError: a newer load replaced this one (the preview -> full-track
      // swap does that), so the source is fine and whoever loaded owns playback.
      if (epoch !== playbackEpoch.current || error?.name === 'AbortError') return;
      if (candidateIndex + 1 < candidates.length) return startResolvedTrack(track, candidates, candidateIndex + 1, cacheKey, false, epoch);
      if (cached) {
        rememberId(cacheKey, '');
        if (candidateIndex === 0) return playTrackRef.current?.({ ...track, source: '', id: '' });
      }
      toast(error.message || `Could not fetch ${track.t || 'track'}`);
    }
  }, [downloadId, rememberId, toast, applyVolume, startStream]);

  const playTrack = useCallback(async (track) => {
    if (!track) return;
    upNextGone.current = false;
    setUpNextDismissed(false);
    const epoch = ++playbackEpoch.current;
    setActualDuration(0); setPaused(true);
    const audio = audioRef.current;
    if (!audio) return;
    audio.pause(); audio.removeAttribute('src'); audio.load();
    streamRef.current = null;
    delete audio.dataset.pending;
    loudToken.current = null; loudRef.current = null; applyVolume();
    if (track.source === 'youtube' || track.source === 'newgrounds' || track.source === 'soundcloud' || !track.source || track.source === 'local') {
      const key = trackKey(track);
      const cached = cacheRef.current[key];
      try {
        let candidates;
        if (track.source === 'newgrounds' && track.id) candidates = [{ ...track, source: 'newgrounds' }];
        else if (track.source === 'youtube' && track.id) candidates = [{ ...track }];
        else if (cached && !track.source) {
          // The id that worked last time is remembered, and the file it wrote
          // is keyed by that id, so ytdl's existence check answers locally:
          // skip source discovery entirely. Every way this can be wrong -
          // deleted file, dead video, wrong duration - clears this cache and
          // re-enters playTrack, which falls through to findCandidates below.
          candidates = [{ source: 'youtube', id: cached, dur: 0 }];
        } else candidates = await findCandidates(track, (id) => startStream(id, epoch));
        if (epoch !== playbackEpoch.current) return;
        if (!candidates.length) { toast(`No source found for ${track.t || 'track'}`); return; }
        const cachedIndex = cached ? candidates.findIndex((c) => c.id === cached) : -1;
        const orderedCandidates = candidates.slice();
        if (cachedIndex >= 0 && !track.source) {
          const cachedCandidate = candidates[cachedIndex];
          orderedCandidates.splice(cachedIndex, 1);
          orderedCandidates.unshift(cachedCandidate);
        } else if (cached && !track.source) orderedCandidates.unshift({ source: 'youtube', id: cached, dur: 0 });
        await startResolvedTrack(track, orderedCandidates, 0, key, !!cached, epoch);
      } catch (error) {
        if (epoch !== playbackEpoch.current) return;
        // The check turned down what was playing meanwhile, and nothing else
        // matched: silence beats another song under this title.
        if (streamRef.current) { streamRef.current = null; audio.pause(); audio.removeAttribute('src'); audio.load(); }
        toast(error.message || 'Could not find a source');
      }
      return;
    }
    // No preview URL is passed: a saved one is signed and expires, so the
    // server resolves the stream from the id each time.
    const url = `/api/play?src=${encodeURIComponent(track.source)}&id=${encodeURIComponent(track.id || '')}`;
    audio.src = url;
    audio.play().catch(async (error) => {
      if (epoch !== playbackEpoch.current || error?.name === 'AbortError') return;
      // The audio element hides the server's answer; ask again to show why.
      let why = '';
      try { const r = await fetch(url); if (!r.ok) why = (await r.text()).trim(); } catch {}
      if (epoch === playbackEpoch.current) toast(why || 'Playback could not start');
    });
  }, [findCandidates, startResolvedTrack, toast, applyVolume, startStream]);
  playTrackRef.current = playTrack;

  const startQueue = useCallback((tracks, name = '', index = 0) => {
    if (!tracks?.length || index < 0) return;
    const nextQueue = tracks.slice();
    shuffleRef.current = shuffle;
    const order = shuffle ? shuffledExcept(nextQueue.length, index) : [];
    setQueue(nextQueue); setPlayingPlaylist(name); setCurrentIndex(index); setShuffleOrder(order); setShufflePos(0);
    playTrack(nextQueue[index]);
  }, [shuffle, playTrack]);
  startQueueRef.current = startQueue;

  const playIndex = useCallback((i, sourceQueue = queue, name = playingPlaylist, advanceShuffle = false, shufflePass = null) => {
    if (!sourceQueue[i]) return;
    upNextGone.current = false;
    setUpNextDismissed(false);
    const order = shuffle ? shuffledExcept(sourceQueue.length, i) : [];
    shuffleRef.current = shuffle;
    const nextOrder = shufflePass || (advanceShuffle ? shuffleOrder : order);
    const nextPos = shufflePass ? 1 : advanceShuffle ? shufflePos + 1 : 0;
    setQueue(sourceQueue); setPlayingPlaylist(name); setCurrentIndex(i); setShuffleOrder(nextOrder); setShufflePos(nextPos);
    playTrack(sourceQueue[i]);
  }, [queue, playingPlaylist, shuffle, shuffleOrder, shufflePos, playTrack]);

  const playList = useCallback(async () => {
    if (!playlist.length) return;
    const link = links.find((item) => item.name === view.name);
    const key = link?.url || link?.name || '';
    const warmup = key && warmedPlaylists.current.get(key);
    if (warmup) {
      const epoch = playbackEpoch.current;
      const full = await warmup;
      if (epoch !== playbackEpoch.current) return;
      if (full?.choice) {
        const choiceIndex = playlist.findIndex((track) => trackKey(track) === trackKey(full.choice));
        if (choiceIndex >= 0) { startQueue(playlist, view.name || '', choiceIndex); return; }
      }
    }
    const index = shuffle ? Math.floor(Math.random() * playlist.length) : 0;
    startQueue(playlist, view.name || '', index);
  }, [playlist, view, shuffle, startQueue, links]);

  // Smart shuffle. A song skipped in its first SKIP_SECS is a "no": it is
  // remembered on the server (/api/skips), never seeds a pick and never comes
  // back as one, and the picks it seeded are dropped. A song played to the end
  // is a "yes" and becomes a seed. Picks are Spotify radios of those seeds,
  // dealt into the shuffle order after every PICK_EVERY songs of yours; two
  // early skips in a row hand the next few slots to the last song you finished.
  const SKIP_SECS = 30, PICK_EVERY = 3, LIKED_MAX = 12;
  const skipsRef = useRef({});
  const likedRef = useRef((() => { try { const v = JSON.parse(localStorage.getItem('kot_smart_liked') || '[]'); return Array.isArray(v) ? v : []; } catch { return []; } })());
  const poolRef = useRef([]);
  const sinceRecRef = useRef(0);
  const forceRef = useRef(0);
  const streakRef = useRef(0);
  const countedEpochRef = useRef(-1);
  const [poolVersion, setPoolVersion] = useState(0);
  useEffect(() => { API('/api/skips').then((m) => { if (m && typeof m === 'object') skipsRef.current = m; }).catch(() => {}); }, []);
  const skippedArtists = () => {
    const count = {};
    Object.keys(skipsRef.current).forEach((key) => { const artist = key.split('|')[1] || ''; if (artist) count[artist] = (count[artist] || 0) + 1; });
    return count;
  };
  const smartLoadingRef = useRef(false);
  const fillPool = useCallback(async (seed, replace = false) => {
    if (!seed || smartLoadingRef.current) return false;
    smartLoadingRef.current = true;
    try {
      const response = await API(`/api/recommend?t=${encodeURIComponent(seed.t || '')}&a=${encodeURIComponent(seed.a || '')}`);
      const seedKey = trackKey(seed);
      const artists = skippedArtists();
      const seen = new Set([...queue, ...(replace ? [] : poolRef.current)].map(trackKey));
      const picks = (response.results || [])
        .map((track) => ({ t: track.title, a: track.artist, ms: (track.dur || 0) * 1000, cover: track.cover || '', album: track.album || '', rec: true, seed: seedKey }))
        .filter((track) => { const key = trackKey(track); if (seen.has(key) || skipsRef.current[key] || (artists[track.a] || 0) >= 2) return false; seen.add(key); return true; });
      const order = shuffledExcept(picks.length, -1);
      poolRef.current = [...order.map((index) => picks[index]), ...(replace ? [] : poolRef.current)];
      setPoolVersion((v) => v + 1);
      return picks.length > 0;
    } catch { return false; }
    finally { smartLoadingRef.current = false; }
  }, [queue]);
  // Seed from a recent song you finished, else the one playing (unless it was
  // just rejected).
  const smartSeed = useCallback(() => {
    const liked = likedRef.current.filter((track) => !skipsRef.current[trackKey(track)]).slice(-5);
    if (liked.length) return liked[Math.floor(Math.random() * liked.length)];
    const current = queue[currentIndex];
    return current && !skipsRef.current[trackKey(current)] ? current : null;
  }, [queue, currentIndex]);
  // A new playlist is a new mood: start its picks from scratch.
  useEffect(() => { poolRef.current = []; forceRef.current = 0; sinceRecRef.current = 0; streakRef.current = 0; }, [playingPlaylist]);
  // Count songs since the last pick, once per started song.
  useEffect(() => {
    const track = queue[currentIndex];
    if (!track || countedEpochRef.current === playbackEpoch.current) return;
    countedEpochRef.current = playbackEpoch.current;
    if (track.rec) { sinceRecRef.current = 0; forceRef.current = Math.max(0, forceRef.current - 1); } else sinceRecRef.current += 1;
  }, [queue, currentIndex]);
  // Deal the next pick into the slot after the playing song when one is due.
  useEffect(() => {
    if (!smartShuffle || currentIndex < 0) return;
    if (poolRef.current.length < 2 && !smartLoadingRef.current) fillPool(smartSeed());
    const upcoming = shuffleOrder[shufflePos];
    if (upcoming === undefined || queue[upcoming]?.rec || queue[currentIndex]?.rec && !forceRef.current) return;
    if (!forceRef.current && sinceRecRef.current < PICK_EVERY) return;
    const inQueue = new Set(queue.map(trackKey));
    while (poolRef.current.length && inQueue.has(trackKey(poolRef.current[0]))) poolRef.current.shift();
    const pick = poolRef.current.shift();
    if (!pick) return;
    const at = queue.length;
    setQueue([...queue, pick]);
    setShuffleOrder([...shuffleOrder.slice(0, shufflePos), at, ...shuffleOrder.slice(shufflePos)]);
  }, [smartShuffle, queue, currentIndex, shuffleOrder, shufflePos, poolVersion, fillPool, smartSeed]);
  const noteFinished = useCallback((track) => {
    if (!track) return;
    const key = trackKey(track);
    streakRef.current = 0;
    likedRef.current = [...likedRef.current.filter((item) => trackKey(item) !== key), { t: track.t, a: track.a }].slice(-LIKED_MAX);
    try { localStorage.setItem('kot_smart_liked', JSON.stringify(likedRef.current)); } catch {}
    if (skipsRef.current[key]) {
      delete skipsRef.current[key];
      postJSON('/api/skips', { key, finished: true }).catch(() => {});
    }
  }, []);
  // Queue ran out: append a whole batch of picks rather than dealing the same
  // queue again.
  const fetchSmartShuffle = useCallback(async () => {
    const epoch = playbackEpoch.current;
    if (!poolRef.current.length) {
      const seed = smartSeed();
      if (!seed) return false;
      if (!await fillPool(seed)) { toast('Smart shuffle found nothing new'); return false; }
    }
    if (epoch !== playbackEpoch.current) return true;
    const seen = new Set(queue.map(trackKey));
    const fresh = poolRef.current.filter((track) => !seen.has(trackKey(track)) && seen.add(trackKey(track)));
    poolRef.current = [];
    if (!fresh.length) { toast('Smart shuffle found nothing new'); return false; }
    toast(`Smart shuffle added ${fresh.length} ${fresh.length === 1 ? 'song' : 'songs'}`);
    const first = queue.length;
    const order = [first, ...shuffledExcept(fresh.length, 0).map((index) => first + index)];
    playIndex(first, [...queue, ...fresh], playingPlaylist, false, order);
    return true;
  }, [queue, toast, playingPlaylist, playIndex, fillPool, smartSeed]);
  const next = useCallback(async () => {
    if (!queue.length) return;
    if (repeat === 2) { playIndex(currentIndex); return; }
    const n = chooseNext();
    if (n >= 0) { playIndex(n, queue, playingPlaylist, shuffle && queue.length > 1); return; }
    const epoch = playbackEpoch.current;
    if (smartShuffle && await fetchSmartShuffle()) return;
    if (epoch !== playbackEpoch.current) return;
    if (shuffle && queue.length > 1) {
      const order = shuffledExcept(queue.length, currentIndex);
      if (order.length) playIndex(order[0], queue, playingPlaylist, false, order);
    }
  }, [queue, chooseNext, repeat, playingPlaylist, playIndex, currentIndex, shuffle, smartShuffle, fetchSmartShuffle]);

  // Next pressed by the listener (button, media key), as opposed to a song
  // ending. Early on it is a skip; near the end it counts as finished.
  const skip = useCallback(() => {
    const audio = audioRef.current;
    const track = queue[currentIndex];
    const at = audio?.currentTime || 0;
    const length = Number.isFinite(audio?.duration) && audio.duration || (track?.ms || 0) / 1000;
    if (!track) { next(); return; }
    if (length && at >= length * 0.9) { noteFinished(track); next(); return; }
    if (at >= SKIP_SECS) { streakRef.current = 0; next(); return; }
    const key = trackKey(track);
    skipsRef.current[key] = { n: (skipsRef.current[key]?.n || 0) + 1, at: Math.floor(Date.now() / 1000) };
    postJSON('/api/skips', { key }).catch(() => {});
    likedRef.current = likedRef.current.filter((item) => trackKey(item) !== key);
    try { localStorage.setItem('kot_smart_liked', JSON.stringify(likedRef.current)); } catch {}
    if (!smartShuffle || repeat === 2) { next(); return; }
    streakRef.current += 1;
    // Whatever this song seeded - and, for a pick, whatever its own seed
    // seeded - is the same "no".
    const bad = new Set([key, track.rec ? track.seed : null].filter(Boolean));
    poolRef.current = poolRef.current.filter((item) => !bad.has(item.seed));
    if (streakRef.current >= 2) {
      const last = likedRef.current[likedRef.current.length - 1];
      if (last) { poolRef.current = []; forceRef.current = 3; fillPool(last, true); }
    }
    const rest = shuffleOrder.slice(shufflePos).filter((index) => !(queue[index]?.rec && bad.has(queue[index].seed)));
    if (rest.length && rest.length !== shuffleOrder.length - shufflePos) { playIndex(rest[0], queue, playingPlaylist, false, rest); return; }
    next();
  }, [queue, currentIndex, next, noteFinished, smartShuffle, repeat, shuffleOrder, shufflePos, playIndex, playingPlaylist, fillPool]);

  const togglePlay = useCallback(() => {
    const audio = audioRef.current;
    if (!audio?.src) { if (queue.length) playIndex(Math.max(0, currentIndex)); return; }
    if (audio.paused) audio.play().catch(() => toast('Playback could not start')); else audio.pause();
  }, [queue, currentIndex, playIndex, toast]);

  const toggleShuffle = useCallback(() => {
    const nextMode = (shuffleMode + 1) % 3;
    setShuffleMode(nextMode);
    try { localStorage.setItem('kot_shuf', String(nextMode)); } catch {}
    if (nextMode === 2) { toast('Smart shuffle on: mixes in similar songs and learns from your skips'); return; }
    const nextShuffle = nextMode === 1;
    warmedPlaylists.current.clear();
    prefetchJobsRef.current.clear();
    if (nextShuffle && currentIndex >= 0) {
      setShuffleOrder(shuffledExcept(queue.length, currentIndex)); setShufflePos(0);
    } else { setShuffleOrder([]); setShufflePos(0); }
    shuffleRef.current = nextShuffle;
    if (audioRef.current?.src && !audioRef.current.paused) {
      const next = nextShuffle ? shuffledExcept(queue.length, currentIndex)[0] : currentIndex + 1;
      if (next >= 0 && queue[next]) prefetchTrackRef.current?.(queue[next]);
    }
  }, [shuffleMode, queue, currentIndex, toast]);
  const toggleRepeat = useCallback(() => setRepeat((r) => { const v = (r + 1) % 3; try { localStorage.setItem('kot_repeat', String(v)); } catch {} return v; }), []);
  const previous = useCallback(() => {
    if (currentIndex > 0) playIndex(currentIndex - 1);
  }, [currentIndex, playIndex]);
  const setVolumePercent = useCallback((percent) => {
    const value = Math.max(0, Math.min(1, Number(percent) / 100));
    setVolume(value * value); setMuted(false);
    try { localStorage.setItem('kot_vol', String(value)); } catch {}
  }, []);
  const toggleVolume = useCallback(() => setMuted((wasMuted) => {
    const nextMuted = !wasMuted;
    if (audioRef.current) audioRef.current.muted = nextMuted;
    return nextMuted;
  }), []);
  const setVolumeAt = useCallback((element, event) => {
    const rect = element.getBoundingClientRect();
    const clientX = event.clientX;
    const value = Math.max(0, Math.min(1, (clientX - rect.left) / rect.width));
    setVolume(value * value); setMuted(false);
    try { localStorage.setItem('kot_vol', String(value)); } catch {}
  }, []);
  const seekAt = useCallback((element, event) => {
    if (!audioRef.current?.src || !duration) return;
    const rect = element.getBoundingClientRect();
    seekTo(Math.max(0, Math.min(1, (event.clientX - rect.left) / rect.width)) * duration);
  }, [duration, seekTo]);

  const prefetchTrack = useCallback((track) => {
    if (!track || (track.source && track.source !== 'youtube' && track.source !== 'newgrounds' && track.source !== 'soundcloud')) return Promise.resolve();
    const key = trackKey(track);
    if (prefetchJobsRef.current.has(key)) return prefetchJobsRef.current.get(key);
    prefetchRef.current.add(key);
    const pending = (async () => {
      try {
        const knownId = track.id && (track.source === 'youtube' || track.source === 'newgrounds' || track.source === 'soundcloud');
        const cachedId = !track.source && cacheRef.current[key];
        // Prefetching must not be the thing that pays for source discovery:
        // an id the track already carries needs no search, and a remembered
        // one names a file ytdl can answer locally.
        const candidates = knownId ? [track] : cachedId ? [{ source: 'youtube', id: cachedId, dur: 0 }] : await findCandidates(track);
        if (!candidates[0]?.id) { prefetchRef.current.delete(key); return; }
        const { file } = await runDownload(candidates[0].id, track.t);
        loadLoudness(file);
        rememberId(key, candidates[0].id);
        return undefined;
      } catch {
        prefetchRef.current.delete(key);
        return false;
      }
    })();
    prefetchJobsRef.current.set(key, pending);
    return pending;
  }, [findCandidates, rememberId, runDownload]);
  prefetchTrackRef.current = prefetchTrack;


  // The next-track identity is derived from the queue state, so changes to the
  // queue, current item, shuffle order, or repeat mode always reconsider it.
  const nextIndex = chooseNext();
  const nextTrack = nextIndex >= 0 && nextIndex !== currentIndex ? queue[nextIndex] : null;
  const displayNextTrack = nextTrack || (smartShuffle && currentIndex >= 0 ? queue[currentIndex] : null);
  const smartShuffleSearching = smartShuffle && !nextTrack;
  useEffect(() => { if (nextTrack) prefetchTrack(nextTrack); }, [nextTrack, prefetchTrack]);
  useEffect(() => {
    const key = trackKey(currentTrack);
    if (key !== lastUpNextTrack.current) {
      lastUpNextTrack.current = key;
      upNextGone.current = false;
      setUpNextDismissed(false);
    }
    // Read the audio clock on a slow tick instead of re-rendering the whole
    // app from every timeupdate: a4-times-a-second full render is what let
    // the web content process's heap grow to hundreds of megabytes.
    const check = () => {
      const pos = audioRef.current?.currentTime || 0;
      const shouldShow = !!(actualDuration && pos > 0 && actualDuration - pos <= 30 && (nextTrack || smartShuffle));
      if (!shouldShow) {
        setUpNextDismissed(false); upNextGone.current = false; setUpNext(false);
      } else if (!upNextGone.current) {
        setUpNext(true);
      }
    };
    check();
    const timer = setInterval(check, 1000);
    return () => clearInterval(timer);
  }, [actualDuration, nextTrack, currentTrack, smartShuffle]);

  useEffect(() => {
    let alive = true;
    loadLinks();
    API('/api/cover/index').then((m) => { if (alive && m && typeof m === 'object') { coverCacheRef.current = m; setCoverMap(m); } }).catch(() => {});
    if (/[?&]desktop=1/.test(location.search)) setTimeout(() => pollUpdate(), 1500);
    else {
      let mtime = 0;
      const check = () => API('/api/mtime').then((j) => { if (mtime && j.mtime && j.mtime !== mtime) location.reload(); mtime = j.mtime || mtime; }).catch(() => {});
      check(); const timer = setInterval(check, 2000);
      return () => {
        alive = false;
        clearInterval(timer);
        toastTimers.current.forEach(clearTimeout);
        toastTimers.current.clear();
      };
    }
    return () => {
      alive = false;
      toastTimers.current.forEach(clearTimeout);
      toastTimers.current.clear();
    };
  }, [loadLinks]);

  useEffect(() => {
    applyVolume();
    if (audioRef.current) audioRef.current.muted = muted;
  }, [volume, muted, applyVolume]);
  useEffect(() => {
    const audio = audioRef.current;
    audio?.addEventListener('timeupdate', applyVolume);
    return () => audio?.removeEventListener('timeupdate', applyVolume);
  }, [applyVolume]);

  useEffect(() => {
    links.forEach((link) => {
      const key = link.url || link.name || '';
      if (!key || warmedPlaylists.current.has(key)) return;
      const warmup = API(`/api/links/get?url=${encodeURIComponent(link.url || '')}`).then((full) => {
        const tracks = (full?.tracks || []).filter((t) => t?.t);
        if (!tracks.length) return null;
        const choiceIndex = shuffle ? Math.floor(Math.random() * tracks.length) : 0;
        const choice = tracks[choiceIndex];
        const result = { ...full, tracks, choice, choiceIndex };
        warmedPlaylists.current.set(key, result);
        prefetchTrackRef.current?.(choice);
        return result;
      }).catch(() => null);
      warmedPlaylists.current.set(key, warmup);
      // Keep only the newest few playlists' full track lists: retaining every
      // playlist forever let the page's heap grow without bound.
      while (warmedPlaylists.current.size > 6) warmedPlaylists.current.delete(warmedPlaylists.current.keys().next().value);
      warmup.then((full) => { if (!full && warmedPlaylists.current.get(key) === warmup) warmedPlaylists.current.delete(key); });
    });
  }, [links, shuffle]);

  useEffect(() => {
    try { setCollapsed(localStorage.getItem('kot_side_collapsed') === '1'); } catch {}
  }, []);
  useEffect(() => {
    document.body.classList.toggle('dfs', desktopPlayer);
    document.body.classList.toggle('dfsidle', desktopPlayer && desktopIdle);
    return () => { document.body.classList.remove('dfs', 'dfsidle'); };
  }, [desktopPlayer, desktopIdle]);

  useEffect(() => {
    if (!desktopPlayer) return;
    let timer = 0;
    const wake = () => { setDesktopIdle(false); clearTimeout(timer); timer = setTimeout(() => setDesktopIdle(true), 10000); };
    const blur = () => { clearTimeout(timer); setDesktopIdle(true); };
    const resize = () => { if (window.innerWidth <= 820) setDesktopPlayer(false); };
    const visibility = () => { if (document.hidden) blur(); };
    const escape = (event) => { if (event.key === 'Escape') setDesktopPlayer(false); };
    wake();
    for (const event of ['mousemove', 'keydown', 'pointerdown', 'pointermove', 'wheel', 'touchstart']) window.addEventListener(event, wake, { passive: true });
    window.addEventListener('blur', blur); window.addEventListener('resize', resize); window.addEventListener('keydown', escape);
    document.addEventListener('visibilitychange', visibility);
    return () => {
      clearTimeout(timer);
      for (const event of ['mousemove', 'keydown', 'pointerdown', 'pointermove', 'wheel', 'touchstart']) window.removeEventListener(event, wake);
      window.removeEventListener('blur', blur); window.removeEventListener('resize', resize); window.removeEventListener('keydown', escape);
      document.removeEventListener('visibilitychange', visibility);
    };
  }, [desktopPlayer]);


  useEffect(() => {
    if (!updateState || !['checking', 'downloading', 'installing'].includes(updateState.state)) return;
    const timer = setTimeout(async () => {
      const st = await API('/api/update').catch(() => null);
      // One dropped request must not end the polling: a fresh object re-arms it.
      if (!st) { setUpdateState((state) => ({ ...state })); return; }
      setUpdateState(st);
      if (st.state === 'downloading') setUpdateMessage(`downloading update ${Math.round(st.pct || 0)}%`);
      else if (st.state === 'installing') setUpdateMessage('installing update…');
      // Only a check the user asked for is announced; the one at launch just
      // spins the icon.
      else if (st.state === 'checking') { if (updateCheckManual.current) setUpdateMessage('Checking for updates…'); }
      // A check can finish with an answer the pill has to relay even though
      // nothing failed: the latest release carrying no build for this Mac is
      // reported as state=idle plus an error message, and the old condition
      // here matched neither branch - so the pill sat on "Checking for
      // updates…" for ever.
      else if (st.error || st.state === 'error') { updateCheckManual.current = false; setUpdateMessage(st.error || 'update failed'); }
      else if (st.available) setUpdateMessage(`Kotassium ${st.latest || 'A Kotassium update'} is available (${updateStepsText(st.version, st.latest)})${st.can_install === false ? ' — move it to Applications to update' : ''}`);
      else if (updateCheckManual.current) {
        updateCheckManual.current = false;
        setUpdateMessage(`Kotassium ${st.version || ''} is up to date`);
        clearTimeout(updateStatusTimer.current);
        updateStatusTimer.current = setTimeout(() => {
          setUpdateMessage((message) => message.startsWith('Kotassium ') && message.endsWith(' is up to date') ? '' : message);
        }, 4000);
      } else setUpdateMessage('');
    }, 700);
    return () => clearTimeout(timer);
  }, [updateState]);
  useEffect(() => {
    const audio = audioRef.current;
    if (!audio) return;
    const onPlay = () => setPaused(false);
    const onPause = () => setPaused(true);
    const onMeta = () => {
      const actual = audio.duration;
      if (!Number.isFinite(actual) || actual <= 0) return;
      let pending = null;
      try { pending = JSON.parse(audio.dataset.pending || 'null'); } catch {}
      if (pending && pending.epoch === playbackEpoch.current && pending.trackKey === trackKey(queue[currentIndex])) {
        delete audio.dataset.pending;
        const expected = (pending.expected || 0) / 1000;
        const badDuration = Boolean(expected && Math.abs(actual - expected) > Math.max(8, expected * 0.2));
        if (badDuration && pending.index + 1 < pending.candidates.length) {
          rememberId(pending.cacheKey, '');
          audio.pause(); audio.removeAttribute('src'); audio.load();
          startResolvedTrack(queue[currentIndex], pending.candidates, pending.index + 1, pending.cacheKey, false, playbackEpoch.current);
          return;
        }
        if (badDuration && pending.cached) {
          rememberId(pending.cacheKey, '');
          audio.pause(); audio.removeAttribute('src'); audio.load();
          const retryTrack = { ...queue[currentIndex], source: '', id: '' };
          setQueue((current) => current.map((track, index) => index === currentIndex ? retryTrack : track));
          playTrackRef.current?.(retryTrack);
          return;
        }
        // Only remember the id once the loaded audio passes the duration check
        // so a rejected or unvalidated candidate never poisons trackids.json.
        if (!badDuration && !pending.cached && pending.id) {
          rememberId(pending.cacheKey, pending.id);
        }
      }
      setActualDuration(actual);
      setQueue((q) => q.map((t, i) => i === currentIndex ? { ...t, ms: Math.round(actual * 1000) } : t));
    };
    const onEnded = () => {
      if (repeat === 2) { seekTo(0); audio.play().catch(() => {}); return; }
      noteFinished(queue[currentIndex]);
      next();
    };
    const onError = () => {
      const stream = liveStream();
      if (!stream) { if (audio.currentSrc) toast('Audio source could not be played'); return; }
      // WebKitGTK now and then refuses a stream it plays a moment later, so
      // open it once more. After that carry on from the library file.
      const at = audio.currentTime || 0;
      if (!at && !stream.again && !stream.whole) { stream.again = true; reopen(streamUrl(stream.id), 0); return; }
      const fromFile = () => { if (liveStream() === stream) reopen(`/lib/${encodeURIComponent(stream.file)}`, at || stream.at || 0); };
      if (stream.file) fromFile(); else stream.ready = fromFile;
    };
    audio.addEventListener('play', onPlay); audio.addEventListener('pause', onPause);
    audio.addEventListener('loadedmetadata', onMeta); audio.addEventListener('ended', onEnded); audio.addEventListener('error', onError);
    return () => { audio.removeEventListener('play', onPlay); audio.removeEventListener('pause', onPause); audio.removeEventListener('loadedmetadata', onMeta); audio.removeEventListener('ended', onEnded); audio.removeEventListener('error', onError); };
  }, [queue, currentIndex, repeat, next, noteFinished, playTrack, startResolvedTrack, shufflePos, shuffleOrder, rememberId, seekTo, liveStream, reopen]);

  useEffect(() => {
    if (!currentTrack) return undefined;
    // The server (MPRIS, notifications) only needs the position every few
    // seconds; posting on every timeupdate re-rendered the whole app.
    const send = () => {
      const state = paused ? 'paused' : 'playing';
      const key = `${trackKey(currentTrack)}|${state}`;
      const now = Date.now();
      if (key !== lastNowPlaying.current.key || now - lastNowPlaying.current.at >= 2500 || duration !== lastNowPlaying.current.duration) {
        lastNowPlaying.current = { key, at: now, duration };
        const payload = { t: currentTrack.t || '', a: currentTrack.a || '', album: currentTrack.album || '', cover: trackCover(currentTrack), ms: Math.round(duration * 1000) || currentTrack.ms || 0, pos: Math.round((audioRef.current?.currentTime || 0) * 1000), state, notify_track_changes: notifyTrackChanges };
        postJSON('/api/nowplaying', payload).catch(() => {});
      }
    };
    send();
    if ('mediaSession' in navigator && typeof MediaMetadata !== 'undefined') {
      try { navigator.mediaSession.metadata = new MediaMetadata({ title: currentTrack.t || '?', artist: currentTrack.a || '', album: currentTrack.album || '' }); } catch {}
    }
    const timer = setInterval(send, 2500);
    return () => clearInterval(timer);
  }, [currentTrack, duration, paused, notifyTrackChanges]);
  useEffect(() => {
    if (paused || !currentTrack) return undefined;
    const audio = audioRef.current;
    if (!audio) return undefined;
    let lastTime = audio.currentTime || 0;
    let stalledTicks = 0;
    let softRetries = 0;
    const timer = setInterval(() => {
      if (audio.paused || audio.ended || !audio.src) {
        stalledTicks = 0;
        lastTime = audio.currentTime || 0;
        return;
      }
      const now = audio.currentTime || 0;
      if (Math.abs(now - lastTime) > 0.05) {
        stalledTicks = 0;
        softRetries = 0;
        lastTime = now;
        return;
      }
      stalledTicks += 1;
      if (stalledTicks < 2) return;
      stalledTicks = 0;
      const stream = liveStream();
      if (stream && !stream.file) return;     // still downloading: the bytes are just late
      if (softRetries < 1) {
        softRetries += 1;
        const pos = now;
        if (stream) { reopen(`/lib/${encodeURIComponent(stream.file)}`, pos); return; }
        const src = audio.currentSrc || audio.src;
        const resume = () => {
          audio.removeEventListener('loadedmetadata', resume);
          if (pos > 0 && Number.isFinite(audio.duration)) {
            try { audio.currentTime = Math.min(pos, Math.max(0, audio.duration - 0.5)); } catch {}
          }
          audio.play().catch(() => {});
        };
        audio.addEventListener('loadedmetadata', resume);
        audio.src = src;
        audio.load();
        return;
      }
      const isDesktop = /[?&]desktop=1/.test(location.search);
      const lastReload = Number(sessionStorage.getItem('kot_stall_reload') || 0);
      if (isDesktop && Date.now() - lastReload > 30000) {
        try { sessionStorage.setItem('kot_stall_reload', String(Date.now())); } catch {}
        location.reload();
        return;
      }
      audio.pause();
      toast('Playback stalled — try reloading');
    }, 2000);
    return () => clearInterval(timer);
  }, [paused, currentTrack, toast, liveStream, reopen]);
  useEffect(() => {
    if (!('mediaSession' in navigator)) return;
    try {
      navigator.mediaSession.setActionHandler('play', () => { if (audioRef.current) audioRef.current.play().catch(() => {}); }); navigator.mediaSession.setActionHandler('pause', () => audioRef.current?.pause());
      navigator.mediaSession.setActionHandler('nexttrack', () => skip()); navigator.mediaSession.setActionHandler('previoustrack', () => previous());
    } catch {}
  }, [togglePlay, skip, previous]);
  // The desktop shell's media keys (MPRIS on Linux) arrive through
  // evaluate_js as `kotassium.<name>()`; tests/test_react_parity.py checks
  // that every name desktop.py sends is defined here.
  useEffect(() => {
    window.kotassium = {
      toggle: togglePlay,
      play: () => { if (audioRef.current?.src) audioRef.current.play().catch(() => {}); else togglePlay(); },
      pause: () => audioRef.current?.pause(),
      next: skip,
      previous,
    };
  }, [togglePlay, skip, previous]);
  useEffect(() => {
    const onKeyDown = (event) => {
      const focus = document.activeElement;
      const inEditable = /INPUT|TEXTAREA|SELECT/.test(focus?.tagName || '') || focus?.isContentEditable;
      if (event.code === 'Space' && !inEditable && !/BUTTON|A/.test(focus?.tagName || '') && !focus?.closest?.('[role=button],[role=link],[role=slider],[role=switch],[role=radio]')) {
        event.preventDefault(); togglePlay();
        return;
      }
      const openPlSearch = view.type === 'playlist' && playlist.length > 0 && !settingsOpen && !linkOpen && !mobilePlayer && !desktopPlayer && !saveOpen && !(drawerOpen && narrow) && (
        ((event.metaKey || event.ctrlKey) && !event.altKey && event.key.toLowerCase() === 'f') ||
        (event.key === '/' && !event.metaKey && !event.ctrlKey && !event.altKey && !inEditable)
      );
      if (openPlSearch) {
        event.preventDefault();
        setPlaylistSearchOpen(true);
        requestAnimationFrame(() => {
          plSearchInputRef.current?.focus();
          plSearchInputRef.current?.select();
        });
      }
    };
    document.addEventListener('keydown', onKeyDown);
    return () => document.removeEventListener('keydown', onKeyDown);
  }, [togglePlay, view.type, playlist.length, settingsOpen, linkOpen, mobilePlayer, desktopPlayer, saveOpen, drawerOpen, narrow, setPlaylistSearchOpen]);

  const search = useCallback(async () => {
    const q = query.trim(); if (!q) return;
    setView({ type: 'search', query: q }); setResults([]); setSearching(true);
    try { const j = await API(`/api/search?q=${encodeURIComponent(q)}`); setResults((j.results || []).map((t) => ({ t: t.title, a: t.artist, source: t.source, id: t.id, preview: t.preview, full: t.full, ms: (t.dur || 0) * 1000, cover: t.cover || '', album: '' }))); }
    catch { toast('Search failed'); }
    finally { setSearching(false); }
  }, [query, toast]);

  const addLink = useCallback(async () => {
    const url = linkValue.trim(); if (!url) return;
    setBusy(true);
    const resolving = setInterval(() => toast('Opening Spotify link…'), 2500);
    toast('Opening Spotify link…');
    try {
      const j = await API(`/api/spot/resolve?url=${encodeURIComponent(url)}`);
      if (j.error) throw new Error(j.error_description || j.error);
      setLinkValue(''); setLinkOpen(false);
      const updated = await loadLinks();
      toast(`Added ${j.name || 'playlist'} · ${(j.tracks || []).length} songs`);
      const ix = updated.findIndex((p) => p.url === url || p.name === j.name);
      if (ix >= 0) await loadPlaylist(ix, false, updated);
    } catch (error) { toast(`Could not open link: ${error.message || 'network error'}`); }
    finally {
      toastItemsRef.current.filter((item) => item.message.startsWith('Opening Spotify link')).forEach((item) => dismissToast(item.id));
      clearInterval(resolving); setBusy(false);
    }
  }, [dismissToast, linkValue, loadLinks, loadPlaylist, toast]);

  const goHome = useCallback(() => { setQuery(''); setView({ type: 'home' }); }, []);

  useEffect(() => {
    if (!settingsOpen) return undefined;
    let alive = true;
    const load = () => API('/api/sync').then((st) => { if (alive && st?.hub) setSyncStatus(st); }).catch(() => {});
    load();
    const timer = setInterval(load, 2000);
    return () => { alive = false; clearInterval(timer); };
  }, [settingsOpen]);

  const syncViewRef = useRef(view);
  const syncRevRef = useRef(null);
  useEffect(() => { syncViewRef.current = view; }, [view]);
  useEffect(() => {
    let alive = true;
    const check = () => {
      if (document.visibilityState !== 'visible') return;
      API('/api/sync').then(async (st) => {
        if (!alive || typeof st?.rev !== 'number') return;
        const previous = syncRevRef.current;
        syncRevRef.current = st.rev;
        if (previous === null || st.rev === previous) return;
        const rows = await loadLinks();
        const current = syncViewRef.current;
        if (!alive || current.type !== 'playlist') return;
        const row = rows.find((link) => link.name === current.name);
        if (!row) { goHome(); return; }
        warmedPlaylists.current.delete(row.url || row.name || '');
        const full = await API(`/api/links/get?url=${encodeURIComponent(row.url || '')}`);
        if (alive && !full?.error && syncViewRef.current === current) setPlaylist((full.tracks || []).filter((t) => t?.t));
      }).catch(() => {});
    };
    check();
    const timer = setInterval(check, 5000);
    return () => { alive = false; clearInterval(timer); };
  }, [loadLinks, goHome]);

  useEffect(() => {
    if (!linkOpen) return;
    document.getElementById('plink')?.focus();
    const closeOnEscape = (event) => { if (event.key === 'Escape' && !busy) setLinkOpen(false); };
    document.addEventListener('keydown', closeOnEscape);
    return () => document.removeEventListener('keydown', closeOnEscape);
  }, [linkOpen, busy]);

  const toggleSide = useCallback(() => {
    if (window.matchMedia('(max-width:820px)').matches) {
      const side = document.getElementById('side');
      if (side) { side.style.transition = ''; side.style.transform = ''; }
      setCollapsed(false);
      setDrawerOpen((x) => !x);
    } else setCollapsed((x) => { const v = !x; try { localStorage.setItem('kot_side_collapsed', v ? '1' : '0'); } catch {} return v; });
  }, []);
  const saveSidebarCollapsed = useCallback((value) => {
    setCollapsed(value);
    try { localStorage.setItem('kot_side_collapsed', value ? '1' : '0'); } catch {}
  }, []);
  const startSidebarResize = useCallback((event) => {
    if (window.matchMedia('(max-width:820px)').matches || event.button !== 0) return;
    const side = document.getElementById('side');
    if (!side) return;
    event.preventDefault();
    event.currentTarget.setPointerCapture(event.pointerId);
    const width = side.getBoundingClientRect().width;
    sideDrag.current = { pointerId: event.pointerId, startX: event.clientX, startWidth: width };
    setSideDragWidth(width);
    setSideResizePreview(null);
  }, []);
  const moveSidebarResize = useCallback((event) => {
    const drag = sideDrag.current;
    if (!drag || drag.pointerId !== event.pointerId) return;
    const width = Math.min(262, Math.max(68, drag.startWidth + event.clientX - drag.startX));
    setSideDragWidth(width);
    setSideResizePreview(width < 165);
  }, []);
  const finishSidebarResize = useCallback((event) => {
    const drag = sideDrag.current;
    if (!drag || drag.pointerId !== event.pointerId) return;
    const width = Math.min(262, Math.max(68, drag.startWidth + event.clientX - drag.startX));
    sideDrag.current = null;
    setSideDragWidth(null);
    setSideResizePreview(null);
    saveSidebarCollapsed(width < 165);
  }, [saveSidebarCollapsed]);
  const keySidebarResize = useCallback((event) => {
    if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
    event.preventDefault();
    saveSidebarCollapsed(event.key === 'ArrowLeft' || event.key === 'Home');
  }, [saveSidebarCollapsed]);
  const addLibraryLink = useCallback(() => {
    setLinkValue('');
    setLinkOpen(true);
    // The phone drawer hands over to the dialog: two open modals would each trap Tab.
    setDrawerOpen(false);
  }, []);
  const mobileOpen = useCallback(() => {
    if (!window.matchMedia('(max-width:820px)').matches) return;
    const fs = document.getElementById('fs');
    if (!fs) return;
    if (mobileGesture.current.closeTimer) {
      clearTimeout(mobileGesture.current.closeTimer);
      mobileGesture.current.closeTimer = 0;
      fs.style.transition = 'transform .3s cubic-bezier(.2,.8,.2,1)';
      fs.style.transform = 'translateY(0)';
      setMobilePlayer(true);
      return;
    }
    if (fs.classList.contains('on')) return;
    fs.style.transition = 'none'; fs.style.transform = 'translateY(100%)';
    fs.classList.add('on');
    void fs.offsetHeight;
    setMobilePlayer(true);
    const list = document.getElementById('fsQueue'); if (list) list.scrollTop = 0;
    requestAnimationFrame(() => { fs.style.transition = 'transform .3s cubic-bezier(.2,.8,.2,1)'; fs.style.transform = 'translateY(0)'; });
  }, []);
  const mobileClose = useCallback(() => {
    const fs = document.getElementById('fs');
    if (!fs || !fs.classList.contains('on')) { setMobilePlayer(false); return; }
    fs.style.transition = 'transform .25s cubic-bezier(.2,.8,.2,1)'; fs.style.transform = 'translateY(100%)';
    clearTimeout(mobileGesture.current.closeTimer);
    mobileGesture.current.closeTimer = setTimeout(() => {
      fs.classList.remove('on'); fs.style.transition = 'none'; fs.style.transform = '';
      mobileGesture.current.closeTimer = 0;
      setMobilePlayer(false);
    }, 300);
  }, []);
  const gestureStart = (event, owner) => {
    if (!window.matchMedia('(max-width:820px)').matches) return;
    const target = event.target;
    if (owner === 'bar' && target.closest?.('#prog,#vol,#rside')) return;
    if (owner === 'fs' && target.closest?.('#fsProg,#fsVolBar')) return;
    if (owner === 'side' && (target.closest?.('input') || !drawerOpen)) return;
    const touch = event.touches[0];
    const queue = owner === 'fs' && target.closest?.('#fsQueue');
    mobileGesture.current = {
      ...mobileGesture.current, owner, startX: touch.clientX, startY: touch.clientY,
      lastX: touch.clientX, lastY: touch.clientY, lastAt: Date.now(), moved: false,
      trail: [{ x: touch.clientX, y: touch.clientY, t: Date.now() }],
      dragging: owner === 'fs' && !queue, inQueue: !!queue,
      baseY: owner === 'fs' ? 0 : window.innerHeight, queueScrollTop: queue?.scrollTop || 0,
    };
  };
  const gestureMove = (event, owner) => {
    const g = mobileGesture.current;
    if (g.owner !== owner) return;
    const touch = event.touches[0], dx = touch.clientX - g.startX, dy = touch.clientY - g.startY;
    g.lastX = touch.clientX; g.lastY = touch.clientY; g.lastAt = Date.now();
    g.trail = g.trail.filter((s) => g.lastAt - s.t <= VELOCITY_WINDOW_MS).concat({ x: touch.clientX, y: touch.clientY, t: g.lastAt });
    if (!g.dragging) {
      if (owner === 'bar' && (dy >= -6 || Math.abs(dx) >= Math.abs(dy))) return;
      if (owner === 'side' && (dx >= -6 || Math.abs(dy) >= Math.abs(dx))) return;
      if (owner === 'fs') {
        if (!g.inQueue || dy < 6 || Math.abs(dx) >= Math.abs(dy)) return;
        const list = document.getElementById('fsQueue');
        if (list && list.scrollTop > 0) return;
      }
      g.dragging = true; g.moved = true;
      if (owner === 'bar') {
        const fs = document.getElementById('fs');
        if (!fs) return;
        fs.style.transition = 'none'; fs.style.transform = `translateY(${g.baseY}px)`;
        fs.classList.add('on'); setMobilePlayer(true);
      }
      if (owner === 'side') {
        const side = document.getElementById('side'); if (side) side.style.transition = 'none';
      }
    }
    event.preventDefault();
    g.moved = Math.abs(dx) > 6 || Math.abs(dy) > 6;
    if (owner === 'bar' || owner === 'fs') {
      const fs = document.getElementById('fs'); if (!fs) return;
      const y = Math.max(0, Math.min(window.innerHeight, g.baseY + dy));
      fs.style.transform = `translateY(${y}px)`; g.positionY = y;
    } else {
      const side = document.getElementById('side'); if (side) side.style.transform = `translateX(${Math.min(0, dx)}px)`;
    }
  };
  const gestureEnd = (event, owner) => {
    const g = mobileGesture.current;
    if (g.owner !== owner) return;
    const touch = event.changedTouches[0], dx = touch.clientX - g.startX, dy = touch.clientY - g.startY;
    const { vx, vy } = releaseVelocity(g.trail, Date.now());
    if (g.dragging && g.moved) suppressTapUntil.current = Date.now() + 400;
    if (owner === 'bar' && g.dragging) {
      const fs = document.getElementById('fs');
      // A slow drag has to reach the top fifth of the screen; a flick faster
      // than 0.6 px/ms expands from anywhere.
      if (fs && (g.positionY < window.innerHeight * 0.2 || vy < -0.6)) {
        fs.style.transition = 'transform .3s cubic-bezier(.2,.8,.2,1)'; fs.style.transform = 'translateY(0)';
        const list = document.getElementById('fsQueue'); if (list) list.scrollTop = 0;
      } else mobileClose();
    } else if (owner === 'fs' && g.dragging) {
      if (Math.max(0, g.baseY + dy) > 90) mobileClose();
      else { const fs = document.getElementById('fs'); if (fs) { fs.style.transition = 'transform .25s cubic-bezier(.2,.8,.2,1)'; fs.style.transform = 'translateY(0)'; } }
    } else if (owner === 'side' && g.dragging) {
      const side = document.getElementById('side');
      if (side && (dx < -(side.getBoundingClientRect().width || 280) * 0.4 || vx < -0.5)) {
        side.style.transition = 'transform .25s cubic-bezier(.2,.8,.2,1)'; side.style.transform = 'translateX(-100%)';
        setTimeout(() => { if (side.style.transform === 'translateX(-100%)') { side.style.transition = ''; side.style.transform = ''; setDrawerOpen(false); } }, 250);
      } else if (side) { side.style.transition = 'transform .25s cubic-bezier(.2,.8,.2,1)'; side.style.transform = 'translateX(0)'; setTimeout(() => { side.style.transition = ''; side.style.transform = ''; }, 250); }
    }
    mobileGesture.current.owner = null;
  };
  const suppressGestureClick = (event) => {
    if (Date.now() < suppressTapUntil.current) { event.preventDefault(); event.stopPropagation(); }
  };
  useEffect(() => {
    if (!mobilePlayer) return undefined;
    const onKey = (event) => { if (event.key === 'Escape') mobileClose(); };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [mobilePlayer, mobileClose]);
  useDialogFocus(settingsOpen, '.settings-close', '.settings-dialog');
  useDialogFocus(linkOpen, '#plink', '.link-dialog');
  useDialogFocus(mobilePlayer, '#fsGrip', '#fs');
  useDialogFocus(desktopPlayer, '#dfsExit', '#dfs, #bar');
  useDialogFocus(saveOpen, '.save-row', '.save-menu');
  useDialogFocus(drawerOpen && narrow, '#sideList [role=link]', '#side');
  useEffect(() => {
    if (!drawerOpen || !narrow) return undefined;
    const onKey = (event) => { if (event.key === 'Escape') setDrawerOpen(false); };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [drawerOpen, narrow]);
  // What an overlay covers cannot take focus or clicks while it is open.
  useEffect(() => {
    const covered = mobilePlayer ? ['skip', 'skip2', 'top', 'mid', 'bar'] : desktopPlayer ? ['skip', 'skip2', 'top', 'mid'] : drawerOpen && narrow ? ['skip', 'skip2', 'top', 'main', 'bar'] : [];
    covered.forEach((id) => document.getElementById(id)?.setAttribute('inert', ''));
    return () => covered.forEach((id) => document.getElementById(id)?.removeAttribute('inert'));
  }, [mobilePlayer, desktopPlayer, drawerOpen, narrow]);
  const toggleDesktop = useCallback(() => {
    if (!desktopPlayer && (window.innerWidth <= 820 || !currentTrack)) return;
    setDesktopPlayer((value) => !value);
    setDesktopIdle(false);
  }, [desktopPlayer, currentTrack]);
  const pollUpdate = useCallback(() => API('/api/update').then((st) => { setUpdateState(st); if (st.supported) setUpdateMessage(st.state === 'error' && st.error ? st.error : st.available ? `Kotassium ${st.latest} is available` : ''); return st; }).catch(() => {}), []);
  // Settings shows which version this is, and it can be opened before the
  // launch poll has run - or on a phone/browser, which never polls at all -
  // so the status is fetched again whenever the dialog opens. GET /api/update
  // is local: it asks the server, never GitHub.
  useEffect(() => { if (settingsOpen) pollUpdate(); }, [settingsOpen, pollUpdate]);
  const appVersion = useMemo(() => {
    const raw = String(updateState?.version ?? '').trim().replace(/^v/i, '');
    return /^\d/.test(raw) && raw !== '0' ? raw : '';
  }, [updateState]);
  const versionLabel = appVersion || (updateState ? 'development build' : '…');
  const versionNote = updateState?.available ? `Version ${updateState.latest} is available`
    : (updateState?.state === 'error' && updateState.error) ? updateState.error
    : updateState?.supported ? 'Updates are checked at launch' : '';
  const updateSteps = useCallback((current, latest) => {
    const from = String(current || '').match(/\d+/g), to = String(latest || '').match(/\d+/g);
    if (!from || !to) return 'a new version';
    const a = from.slice(0, 3).map(Number), b = to.slice(0, 3).map(Number);
    while (a.length < 3) a.push(0);
    while (b.length < 3) b.push(0);
    const count = a[0] !== b[0] || a[1] !== b[1] ? 1 : Math.max(1, b[2] - a[2]);
    return `${count} version${count === 1 ? '' : 's'} forward`;
  }, []);
  const checkUpdate = useCallback(async () => { updateCheckManual.current = true; clearTimeout(updateStatusTimer.current); setUpdateBusy(true); setUpdateMessage('Checking for updates…'); try { const st = await postJSON('/api/update/check', {}); setUpdateState(st); if (st.state === 'checking') setUpdateMessage('Checking for updates…'); else if (st.error || st.state === 'error') { updateCheckManual.current = false; setUpdateMessage(st.error || 'update failed'); } else if (st.available) { updateCheckManual.current = false; setUpdateMessage(`Kotassium ${st.latest || 'A Kotassium update'} is available (${updateStepsText(st.version, st.latest)})${st.can_install === false ? ' — move it to Applications to update' : ''}`); } else { updateCheckManual.current = false; setUpdateMessage(`Kotassium ${st.version || ''} is up to date`); updateStatusTimer.current = setTimeout(() => setUpdateMessage(''), 4000); } } catch { updateCheckManual.current = false; setUpdateMessage('could not check for updates'); clearTimeout(updateStatusTimer.current); updateStatusTimer.current = setTimeout(() => setUpdateMessage((message) => message === 'could not check for updates' ? '' : message), 4000); toast('Could not check for updates'); } finally { setUpdateBusy(false); } }, [toast]);
  const startUpdate = useCallback(async () => { setUpdateBusy(true); try { const started = await postJSON('/api/update', {}); const st = await pollUpdate(); if (st?.state === 'installing' || st?.state === 'downloading') setUpdateMessage(st.state === 'downloading' ? `downloading update ${Math.round(st.pct || 0)}%` : 'installing update…'); else { const why = started?.error || st?.error; if (why) { setUpdateMessage(why); toast(why); } } } catch { toast('Could not start the update'); } finally { setUpdateBusy(false); } }, [pollUpdate, toast]);

  const imageStyle = (url, name) => ({ background: url ? resolveCover(url) : gradient(name) });
  // One song count everywhere a playlist is named: a partial import says how far it got.
const songCount = (p) => (typeof p.total === 'number' && p.total > p.count ? `${p.count} of ${p.total} songs` : `${p.count} ${p.count === 1 ? 'song' : 'songs'}`);
// A playlist with no art shows its initial on every cover, so two similar hues still read apart.
const coverInitial = (name, url) => (url ? null : <span className="cover-initial" aria-hidden="true">{(name || '?').charAt(0)}</span>);
const linkCover = (link) => link?.cover || link?.tracks?.[0]?.cover;
  const coverBackground = (url, name) => url ? (coverMap[url] ? `url("/cover/${encodeURIComponent(coverMap[url])}") center/cover no-repeat padding-box` : escStyle(url)) : gradient(name);
  const volumeIcon = <><polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5"/>{muted ? <><line x1="23" y1="9" x2="17" y2="15"/><line x1="17" y1="9" x2="23" y2="15"/></> : volume <= 0.01 ? null : volume < 0.5 ? <path d="M15.54 8.46a5 5 0 0 1 0 7.07"/> : <><path d="M19.07 4.93a10 10 0 0 1 0 14.14"/><path d="M15.54 8.46a5 5 0 0 1 0 7.07"/></>}</>;
  const icon = (name, size = 20) => <Icon name={name} size={size}>{name === 'volume' ? volumeIcon : null}</Icon>;
  const seekHandlers = () => ({
    onPointerDown: (event) => { event.currentTarget.setPointerCapture(event.pointerId); seekAt(event.currentTarget, event); },
    onPointerMove: (event) => { if (event.buttons) seekAt(event.currentTarget, event); },
    onTouchStart: (event) => { event.preventDefault(); seekAt(event.currentTarget, event.touches[0]); },
    onTouchMove: (event) => { if (event.buttons || event.touches.length) seekAt(event.currentTarget, event.touches[0]); },
  });
  const volumeHandlers = () => ({
    onPointerDown: (event) => { event.currentTarget.setPointerCapture(event.pointerId); setVolumeAt(event.currentTarget, event); },
    onPointerMove: (event) => { if (event.buttons) setVolumeAt(event.currentTarget, event); },
    onTouchStart: (event) => { event.preventDefault(); setVolumeAt(event.currentTarget, event.touches[0]); },
    onTouchMove: (event) => { if (event.touches.length) setVolumeAt(event.currentTarget, event.touches[0]); },
  });
  const upcoming = useMemo(() => {
    const out = [], seen = new Set();
    const add = (index) => {
      if (index < 0 || index >= queue.length || index === currentIndex || seen.has(index)) return;
      seen.add(index); out.push(index);
    };
    if (currentIndex < 0) { queue.forEach((_, index) => add(index)); return out; }
    if (repeat === 2) return out;
    if (shuffle && queue.length > 1) {
      for (let pos = shufflePos; pos < shuffleOrder.length; pos++) add(shuffleOrder[pos]);
      return out;
    }
    for (let index = currentIndex + 1; index < queue.length; index++) add(index);
    if (repeat === 1 && currentIndex === queue.length - 1) {
      for (let index = 0; index < currentIndex; index++) add(index);
    }
    return out;
  }, [queue, currentIndex, shuffle, shuffleOrder, shufflePos, repeat]);

  // A list may hold the same song twice; only one row is the one playing. It is
  // the row at the queue's own index when the list is the queue, else the first match.
  const activeRow = (tracks, mode) => {
    const current = queue[currentIndex];
    if (!current || !(mode === 'search' || playingPlaylist === view.name)) return -1;
    const key = trackKey(current);
    return tracks[currentIndex] && trackKey(tracks[currentIndex]) === key ? currentIndex : tracks.findIndex((t) => trackKey(t) === key);
  };
  const trackRow = (tracks, mode, i, activeIndex, origIndex = i, fullTracks = tracks, isTabStop = i === 0, onTop = null, isLogicalFirst = i === 0) => {
    const track = tracks[i];
    const active = (mode === 'search' ? i : origIndex) === activeIndex;
    return <div className={`${mode === 'search' ? 'srow' : 'row'}${active ? ' playing' : ''}`} key={`${trackKey(track)}-${origIndex}`} role="button" tabIndex={isTabStop ? 0 : -1} aria-label={`Play ${track.t}${track.a ? ` by ${track.a}` : ''}`} onClick={() => mode === 'search' ? playIndex(i, tracks, '') : playIndex(origIndex, fullTracks, view.name)} onKeyDown={rowKeys(() => mode === 'search' ? playIndex(i, tracks, '') : playIndex(origIndex, fullTracks, view.name), onTop, isLogicalFirst)}>
      {mode === 'search' ? <><button className="rbtn" tabIndex={-1} data-tooltip="Play" aria-label="Play"><Icon name="play" size={16}/></button><div className="rtxt" style={{ flex: 1 }}><b>{track.t}</b><small>{track.a}</small></div><span className="stag">{track.source}</span>{track.full === false ? <span className="stream-only">stream only</span> : <span/>}<span/><span/></> : <><div><span className="trnum">{active ? <span className={`bars${paused ? ' paused' : ''}`}><i/><i/><i/><i/></span> : <><span className="trn">{origIndex + 1}</span><span className="trplay" aria-hidden="true"><Icon name="play" size={16}/></span></>}</span></div><div className="rt"><div className="track-cover" style={{ background: coverBackground(trackCover(track), track.album || track.t) }} onMouseEnter={() => warmCover(trackCover(track))}></div><div className="rtxt"><b>{track.t}</b><small>{track.a}</small></div></div><div className="ralb">{track.album || ''}</div><div className="rdura">{fmt(track.ms)}</div></>}
    </div>;
  };
  const trackRows = (tracks, mode) => { const activeIndex = activeRow(tracks, mode); return tracks.map((_, i) => trackRow(tracks, mode, i, activeIndex)); };

  const renderMain = () => {
    if (view.type === 'playlist') {
      const activeIndex = activeRow(playlist, 'playlist');
      const filterTrimmed = playlistFilter.trim();
      const deferredTrimmed = deferredPlaylistFilter.trim();
      const searchVisible = playlistSearchOpen || !!filterTrimmed;
      const focusPlSearch = () => {
        if (plSearchInputRef.current && (searchVisible || !narrow)) plSearchInputRef.current.focus();
      };
      const statusText = !deferredTrimmed ? '' : filteredPlaylist.length === 0 ? `No songs matching ${deferredTrimmed}` : `${filteredPlaylist.length} of ${playlist.length} song${playlist.length === 1 ? '' : 's'}`;
      return <><div id="plhead" style={{ background: `linear-gradient(180deg,hsl(${hue(view.name)},65%,30%),hsl(${(hue(view.name) + 40) % 360},60%,22%) 60%,#12121200)` }}><div id="plx" style={{ background: coverBackground(linkCover(links.find((l) => l.name === view.name)), view.name) }}>{coverInitial(view.name, linkCover(links.find((l) => l.name === view.name)))}</div><div className="plinfo"><h1>{view.name}</h1><p>{playlist.length} song{playlist.length === 1 ? '' : 's'}</p></div></div><div id="plactions" className={plStuck ? 'stuck' : ''}><button id="bigplay" onClick={(!!currentTrack && playingPlaylist === view.name) ? togglePlay : playList} data-tooltip={(!!currentTrack && playingPlaylist === view.name) && !paused ? 'Pause' : 'Play'} aria-label={(!!currentTrack && playingPlaylist === view.name) && !paused ? 'Pause' : 'Play'}><PillFace icon={(!!currentTrack && playingPlaylist === view.name) && !paused ? 'pause' : 'play'} label={(!!currentTrack && playingPlaylist === view.name) && !paused ? 'Pause' : 'Play'} labels={['Play', 'Pause']}/></button><b className="plstick">{view.name}</b>{shuffleButton('shuf2', 20)}<button id="rb2" className={`aicon ${repeat ? 'on' : ''}`} aria-pressed={repeat !== 0} onClick={toggleRepeat} data-tooltip="Repeat" aria-label="Repeat"><Icon name="repeat" size={20}/></button>{playlist.length > 0 && <><button id="plSearchToggle" type="button" className={`aicon${searchVisible ? ' on' : ''}`} aria-expanded={searchVisible} aria-controls="plSearch" data-tooltip={searchVisible ? 'Close playlist search' : 'Search in playlist'} aria-label={searchVisible ? 'Close playlist search' : 'Search in playlist'} onMouseDown={(e) => e.preventDefault()} onClick={() => { if (searchVisible) { setPlaylistFilter(''); setPlaylistSearchOpen(false); } else { setPlaylistSearchOpen(true); requestAnimationFrame(() => plSearchInputRef.current?.focus()); } }}><Icon name="search" size={20}/></button><div id="plSearch" className={`${filterTrimmed ? 'filled' : ''}${searchVisible ? ' open' : ''}`} onMouseDown={(e) => { if (!e.target.closest('input')) e.preventDefault(); }} onClick={(e) => { if (!e.target.closest('button')) plSearchInputRef.current?.focus(); }}><Icon name="search" size={16}/><input ref={plSearchInputRef} id="plSearchInput" type="text" role="searchbox" enterKeyHint="search" autoComplete="off" spellCheck={false} aria-label={`Search in ${view.name}`} placeholder="Search in playlist" value={playlistFilter} onChange={(e) => setPlaylistFilter(e.target.value)} onBlur={(e) => { if (!playlistFilter.trim() && !e.relatedTarget?.closest?.('#plSearchToggle,#plSearchClear,#tbl')) setPlaylistSearchOpen(false); }} onKeyDown={(e) => { if (e.nativeEvent.isComposing || e.keyCode === 229) return; if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); if (playlistFilter) setPlaylistFilter(''); else { setPlaylistSearchOpen(false); if (narrow) document.getElementById('plSearchToggle')?.focus(); else e.currentTarget.blur(); } } else if (e.key === 'Enter' && filterTrimmed) { e.preventDefault(); const top = filterPlaylist(indexedPlaylist, playlistFilter)[0]; if (top) playIndex(top.index, playlist, view.name); } else if (e.key === 'ArrowDown' && filteredPlaylist.length > 0) { e.preventDefault(); const main = document.getElementById('main'); const head = document.getElementById('plhead'); if (main && head && main.scrollTop > head.offsetHeight) { main.scrollTop = head.offsetHeight; requestAnimationFrame(() => requestAnimationFrame(() => document.querySelector('#tbl [role=button]')?.focus())); } else { document.querySelector('#tbl [role=button]')?.focus(); } } }} />{deferredTrimmed && <span className="pl-search-count" aria-hidden="true">{filteredPlaylist.length}/{playlist.length}</span>}<button id="plSearchClear" type="button" onClick={() => { setPlaylistFilter(''); plSearchInputRef.current?.focus(); }} data-tooltip="Clear filter" aria-label="Clear filter"><Icon name="close" size={16}/></button><span className="sr-only" role="status" aria-live="polite" aria-atomic="true">{statusText}</span></div></>}</div><div id="tbl" className={`${playlist.some((t) => t.album) ? '' : 'no-album'}${filterTrimmed || deferredTrimmed ? ' filtered' : ''}`}>{playlist.length > 0 && deferredTrimmed && filteredPlaylist.length === 0 ? <div className="pl-empty"><p>No songs matching “{deferredTrimmed}”</p><button type="button" className="pl-empty-clear" onClick={() => { setPlaylistFilter(''); plSearchInputRef.current?.focus(); }}>Clear search</button></div> : <><div className="tr-head"><span>#</span><span>Title</span><span>Album</span><span className="tdur" aria-label="Duration"><Icon name="clock" size={16}/></span></div>{filteredPlaylist.length > WINDOW_ROWS ? <WindowList count={filteredPlaylist.length} renderRow={(i, first) => trackRow([filteredPlaylist[i].track], 'playlist', 0, activeIndex, filteredPlaylist[i].index, playlist, first, focusPlSearch, i === 0)} /> : filteredPlaylist.map((item, i) => trackRow([item.track], 'playlist', 0, activeIndex, item.index, playlist, i === 0, focusPlSearch, i === 0))}</>}</div></>;
    }
    if (view.type === 'search') {
      const activeIndex = activeRow(results, 'search');
      return <div id="search-results">{searching ? <div id="homeView"><h2>Searching “{view.query}”…</h2></div> : <><div id="homeView"><h2>Results for “{view.query}”</h2></div><div id="tbl" style={{ paddingTop: 0 }}>{results.length ? <><div className="tr-head"><span></span><span>Title</span><span>Source</span><span></span></div>{results.length > WINDOW_ROWS ? <WindowList count={results.length} renderRow={(i, first) => trackRow(results, 'search', i, activeIndex, i, results, first)} /> : trackRows(results, 'search')}</> : <div id="empty">No results from any source.</div>}</div></>}</div>;
    }
    const featured = links.length ? Math.max(0, links.findIndex((l) => l.name === (playingPlaylist || lastPlaylist))) : -1;
    const feature = featured < 0 ? null : (() => {
      const p = links[featured];
      const live = !!currentTrack && playingPlaylist === p.name;
      const pausable = live && !paused;
      const verb = pausable ? 'Pause' : live ? 'Resume' : 'Play';
      const label = `${verb} ${p.name}`;
      const eyebrow = pausable ? 'Now playing' : '';
      return <section id="feature" role="link" tabIndex={0} aria-label={`Open ${p.name}`} style={{ background: `linear-gradient(180deg,hsl(${hue(p.name)},40%,18%),#121212)` }} onClick={() => loadPlaylist(featured)} onKeyDown={onActivate(() => loadPlaylist(featured))}>
        <div className="fcover" style={{ background: coverBackground(linkCover(p), p.name) }}>{coverInitial(p.name, linkCover(p))}</div>
        <div className="finfo">{eyebrow && <small>{eyebrow}</small>}<h1>{p.name}</h1><p>{songCount(p)}</p></div>
        <button className="fplay" data-tooltip={label} aria-label={label} onClick={(e) => { e.stopPropagation(); if (live) togglePlay(); else { loadPlaylist(featured, true); requestAnimationFrame(() => document.getElementById('bigplay')?.focus({ preventScroll: true })); } }}><PillFace icon={pausable ? 'pause' : 'play'} label={verb} labels={['Play', 'Pause', 'Resume']}/></button>
      </section>;
    })();
    return <div id="homeView">{feature}{links.length > 1 ? <><h2>Your playlists</h2><div className="cardgrid">{links.map((p, i) => i === featured ? null : <article className="card" key={p.url || p.name} role="link" tabIndex={0} aria-label={`Open ${p.name}`} onClick={() => loadPlaylist(i)} onKeyDown={onActivate(() => loadPlaylist(i))}><div className="ccover" style={{ background: coverBackground(linkCover(p), p.name) }} onMouseEnter={() => warmCover(linkCover(p))}>{coverInitial(p.name, linkCover(p))}<button className="card-play" data-tooltip={`Play ${p.name}`} aria-label={`Play ${p.name}`} onClick={(e) => { e.stopPropagation(); loadPlaylist(i, true); }}><Icon name="play" size={20}/></button></div><b>{p.name || '?'}</b><small>{songCount(p)}</small></article>)}</div></> : links.length ? null : <div className="empty-cta"><h2>Your library is empty</h2><button className="pill-cta" onClick={() => setLinkOpen(true)}><Icon name="add" size={20}/>Add a Spotify link</button></div>}</div>;
  };

  const repeatButton = (fullscreen = false) => <button id={fullscreen ? 'fsRepeat' : 'repeatb'} className={`aicon ${repeat ? 'on' : ''}`} aria-pressed={repeat !== 0} onClick={toggleRepeat} data-tooltip={`Repeat ${repeat === 0 ? 'off' : repeat === 1 ? 'all' : 'one'}`} aria-label={`Repeat ${repeat === 0 ? 'off' : repeat === 1 ? 'all' : 'one'}`}>{repeat === 2 ? <Repeat1 size={fullscreen ? 24 : 20} strokeWidth={2}/> : <Repeat size={fullscreen ? 24 : 20} strokeWidth={2}/>}</button>;
  const shuffleLabel = ['Shuffle off', 'Shuffle on', 'Smart shuffle'][shuffleMode];
  const shuffleButton = (id, size) => <button id={id} className={`aicon ${shuffle ? 'on' : ''}`} aria-pressed={shuffle} onClick={toggleShuffle} data-tooltip={shuffleLabel} aria-label={smartShuffle ? 'Smart shuffle' : 'Shuffle'}><Icon name={smartShuffle ? 'smartShuffle' : 'shuffle'} size={size}/></button>;
  const controls = (fullscreen = false) => <div className={fullscreen ? 'fs-controls' : ''} id={fullscreen ? 'fsBtns' : 'btns'}>{shuffleButton(fullscreen ? 'fsShuf' : 'shufb', fullscreen ? 24 : 20)}<button id={fullscreen ? 'fsprev' : 'prevb'} className="aicon" onClick={previous} disabled={!currentTrack || (currentIndex <= 0 && !(repeat === 1 && queue.length > 1))} data-tooltip="Previous" aria-label="Previous"><Icon name="prev" size={fullscreen ? 24 : 20}/></button><button id={fullscreen ? 'fsPlay' : 'playb'} className={fullscreen ? 'fs-play' : ''} onClick={togglePlay} disabled={!currentTrack} data-tooltip={paused ? 'Play' : 'Pause'} aria-label={paused ? 'Play' : 'Pause'}><Icon name={paused ? 'play' : 'pause'} size={fullscreen ? 24 : 20}/></button><button id={fullscreen ? 'fsnext' : 'nextb'} className="aicon" onClick={skip} data-tooltip="Next" aria-label="Next" disabled={!currentTrack || (nextIndex < 0 && !smartShuffle)}><Icon name="next" size={fullscreen ? 24 : 20}/></button>{repeatButton(fullscreen)}</div>;
  const volumeRow = (full = false) => <div id={full ? 'fsVol' : undefined} className={full ? 'fs-volume' : 'volume-row'}><button className="aicon" onClick={toggleVolume} data-tooltip={muted ? 'Unmute' : 'Mute'} aria-label={muted ? 'Unmute' : 'Mute'} aria-pressed={muted}><span id={full ? 'volIcon2' : 'volIcon'}>{icon('volume', full ? 24 : 20)}</span></button><div className={full ? 'fs-volume-bar' : ''} id={full ? 'fsVolBar' : 'vol'} {...volumeHandlers()} role="slider" tabIndex={0} aria-label="Volume level" aria-valuemin={0} aria-valuemax={100} aria-valuenow={Math.round((muted ? 0 : Math.sqrt(volume)) * 100)} aria-valuetext={`${Math.round((muted ? 0 : Math.sqrt(volume)) * 100)}%`} onKeyDown={(event) => {
    const now = (muted ? 0 : Math.sqrt(volume)) * 100;
    const to = { ArrowRight: now + 5, ArrowUp: now + 5, ArrowLeft: now - 5, ArrowDown: now - 5, PageUp: now + 20, PageDown: now - 20, Home: 0, End: 100 }[event.key];
    if (to === undefined) return;
    event.preventDefault();
    setVolumePercent(to);
  }}><i id={full ? 'fsVolFill' : 'volf'} style={{ width: `${(muted ? 0 : Math.sqrt(volume)) * 100}%` }} /></div></div>;
  const progress = (full = false) => <SeekBar audioRef={audioRef} duration={duration} seekTo={seekTo} handlers={seekHandlers()} full={full} decor={narrow && !full} />;

  return <>
    <a id="skip" className="skip" href="#main" onClick={(event) => { event.preventDefault(); document.getElementById('main')?.focus(); }}>Skip to content</a>{currentTrack && <a id="skip2" className="skip" href="#bar" onClick={(event) => { event.preventDefault(); document.getElementById('playb')?.focus(); }}>Skip to player</a>}<header id="top"><button id="libBtn" className={`top-lib${links.length ? '' : ' is-hidden'}`} onClick={toggleSide} data-tooltip={drawerOpen ? 'Close library' : 'Open library'} aria-label={drawerOpen ? 'Close library' : 'Open library'} aria-expanded={drawerOpen}><Icon name="library" size={20}/></button><button id="homeBtn" onClick={goHome} data-tooltip="Home" aria-label="Home"><Icon name="home"/></button><div id="searchwrap" className={query ? 'filled' : ''}><Icon name="search" size={20}/><input id="q" aria-label="Search" value={query} onChange={(e) => setQuery(e.target.value)} onKeyDown={(e) => e.key === 'Enter' && search()} placeholder={narrow ? 'Search' : 'What do you want to play?'}/><button id="qClear" onClick={() => { setQuery(''); document.querySelector('#q')?.focus(); }} data-tooltip="Clear search" aria-label="Clear search"><Icon name="close" size={16}/></button></div><button id="settingsBtn" onClick={() => setSettingsOpen(true)} data-tooltip="Settings" aria-label="Open settings"><Settings2 size={20} strokeWidth={1.8} aria-hidden="true"/></button>{updateState?.supported && <div id="upd" className={`${updateMessage ? 'on' : 'on icononly'}`}><span id="updtext">{updateMessage || (updateState.available ? `Kotassium ${updateState.latest} is available (${updateStepsText(updateState.version, updateState.latest)})${updateState.can_install === false ? ' — move it to Applications to update' : ''}` : '')}</span><button id="updbtn" className={updateState.available ? 'go' : ''} onClick={updateState.available ? startUpdate : checkUpdate} disabled={updateBusy} data-tooltip={updateState.available ? 'Restart & Update' : 'Check for updates'} aria-label={updateState.available ? 'Restart and install update' : 'Check for updates'}>{updateState.available ? <Download size={16} strokeWidth={2.2} aria-hidden="true"/> : <RefreshCw size={16} strokeWidth={2} className={updateBusy || updateState.state === 'checking' ? 'lucide-spin' : ''} aria-hidden="true"/>}</button>{updateState.available && <button id="updcheck" onClick={checkUpdate} disabled={updateBusy} data-tooltip="Check again" aria-label="Check for updates again"><RotateCw size={16} strokeWidth={1.9} aria-hidden="true"/></button>}</div>}</header>
    {settingsOpen && <div className="settings-backdrop" onMouseDown={(event) => { if (event.target === event.currentTarget) setSettingsOpen(false); }}>
      <section className="settings-dialog" role="dialog" aria-modal="true" aria-labelledby="settingsTitle">
        <header className="settings-head">
          <h2 id="settingsTitle">Settings</h2>
          <button className="settings-close" onClick={() => setSettingsOpen(false)} aria-label="Close settings"><Icon name="close" size={20}/></button>
        </header>
        <div className="settings-content">
          <section className="settings-group">
                        <div className="settings-card">
              <div className="setting-row" onClick={toggleRow}><div className="setting-copy"><b>Track change notifications</b></div><button className={`setting-switch ${notifyTrackChanges ? 'enabled' : ''}`} role="switch" aria-checked={notifyTrackChanges} aria-label="Track change notifications" onClick={() => setNotifyTrackChanges((value) => { const next = !value; try { localStorage.setItem('kot_notify_track_changes', next ? '1' : '0'); } catch {} return next; })}><i/></button></div>
            </div>
          </section>
          <SyncSettings status={syncStatus} setStatus={setSyncStatus} toast={toast}/>
          <CacheSettings audioRef={audioRef} cacheRef={cacheRef} toast={toast}/>
          <p className="settings-foot">{/^v?\d/.test(versionLabel || '') ? 'Version ' : ''}<span id="appVersion">{versionLabel}</span>{versionNote ? ` · ${versionNote}` : null}</p>
          {updateState?.supported && <section className="settings-group">
            <h3 className="settings-label">Updates</h3>
            <div className="settings-card">
              <div className="setting-row"><div className="setting-copy"><b>Restore previous version</b><small>{updateState.rollback_available ? 'Reinstall the version saved before the last update — the app closes and reopens' : 'No earlier version is saved on this Mac'}</small></div><button id="rollbackBtn" className="setting-act" disabled={!updateState.rollback_available} onClick={async () => { if (!window.confirm('Restore the previous Kotassium version? The app will close and reopen.')) return; try { await postJSON('/api/update/rollback', {}); } catch { toast('Could not start rollback'); } }}>Restore</button></div>
            </div>
          </section>}
        </div>
      </section>
    </div>}
    {linkOpen && <div className="link-backdrop" onMouseDown={(event) => { if (event.target === event.currentTarget && !busy) setLinkOpen(false); }}>
      <section className="link-dialog" role="dialog" aria-modal="true" aria-labelledby="linkTitle">
        <header className="link-dialog-head"><h2 id="linkTitle">Add a Spotify link</h2><button className="settings-close" onClick={() => setLinkOpen(false)} disabled={busy} aria-label="Close add link dialog"><Icon name="close" size={20}/></button></header>
        <form className="link-form" onSubmit={(event) => { event.preventDefault(); if (!busy) addLink(); }}><label htmlFor="plink" className="sr-only">Playlist, album or track link</label><div className="link-input-wrap"><input id="plink" type="url" value={linkValue} onChange={(event) => setLinkValue(event.target.value)} placeholder="https://open.spotify.com/…" autoComplete="url" required disabled={busy}/></div><button className="link-submit" type="submit" disabled={busy || !linkValue.trim()}>{busy ? <><i className="link-spinner"/>Adding to library…</> : 'Add'}</button></form>
      </section>
    </div>}
    <div id="mid" className={sideDragWidth !== null ? 'resizing' : ''}>{drawerOpen && narrow && <div className="scrim" onClick={() => setDrawerOpen(false)}/>}<aside id="side" role={drawerOpen && narrow ? 'dialog' : undefined} aria-modal={drawerOpen && narrow ? true : undefined} aria-label="Library" className={`${(sideResizePreview !== null ? sideResizePreview : collapsed) ? 'collapsed' : ''} ${drawerOpen ? 'open' : ''} ${links.length ? '' : 'bare'}`} onTouchStart={(e) => gestureStart(e, 'side')} onTouchMove={(e) => gestureMove(e, 'side')} onTouchEnd={(e) => gestureEnd(e, 'side')} onTouchCancel={(e) => gestureEnd(e, 'side')} onClickCapture={suppressGestureClick}><div id="sideHead"><button id="libToggle" onClick={toggleSide} data-tooltip={narrow ? 'Close library' : collapsed ? 'Expand library' : 'Collapse library'} aria-label={narrow ? 'Close library' : collapsed ? 'Expand library' : 'Collapse library'}><Icon name="library" size={20}/><b>Your library</b></button><button id="addBtn" onClick={addLibraryLink} data-tooltip="Add Spotify link" aria-label="Add Spotify link"><Icon name="add" size={20}/></button></div><div id="sideList">{links.length ? links.map((p, i) => <div className={`pitem ${view.type === 'playlist' && view.name === p.name ? 'active' : ''}`} key={p.url || p.name} data-tooltip={collapsed ? p.name : undefined} role="link" tabIndex={0} aria-label={`Open ${p.name}`} onClick={() => loadPlaylist(i)} onKeyDown={onActivate(() => loadPlaylist(i))}><div className="pcover" data-tooltip={collapsed ? p.name || '?' : undefined} style={{ background: coverBackground(p.cover || p.tracks?.[0]?.cover, p.name) }} onMouseEnter={() => warmCover(p.cover || p.tracks?.[0]?.cover)} onClick={(e) => { if (window.matchMedia('(hover: none)').matches) return; e.stopPropagation(); loadPlaylist(i, true); }}>{coverInitial(p.name, p.cover || p.tracks?.[0]?.cover)}<button className="pcoverPlay" tabIndex={-1} data-tooltip={`Play ${p.name}`} aria-label={`Play ${p.name}`} onClick={(e) => { e.stopPropagation(); loadPlaylist(i, true); }}><Icon name="play" size={20}/></button></div><div className="pmeta"><b>{p.name || '?'}</b><small>{songCount(p)}</small></div></div>) : null}</div></aside><div id="sideResize" role="separator" aria-label="Resize library" aria-orientation="vertical" aria-valuemin={68} aria-valuemax={262} aria-valuenow={sideDragWidth ?? (collapsed ? 68 : 262)} tabIndex={0} onPointerDown={startSidebarResize} onPointerMove={moveSidebarResize} onPointerUp={finishSidebarResize} onPointerCancel={finishSidebarResize} onKeyDown={keySidebarResize}/><main id="main" tabIndex={-1}>{renderMain()}</main></div>
    <footer id="bar" className={currentTrack ? '' : 'idle'} onTouchStart={(e) => gestureStart(e, 'bar')} onTouchMove={(e) => gestureMove(e, 'bar')} onTouchEnd={(e) => gestureEnd(e, 'bar')} onTouchCancel={(e) => gestureEnd(e, 'bar')} onClickCapture={suppressGestureClick}><div className="barfull" style={{ display: 'contents' }}><div id="nowp"><button id="nowc" onClick={narrow ? mobileOpen : toggleDesktop} data-tooltip="Open player" aria-label="Open player" style={{ background: currentTrack ? coverBackground(trackCover(currentTrack), currentTrack.t) : '#282828' }} onMouseEnter={() => warmCover(trackCover(currentTrack))} /><div id="nowt" onClick={narrow ? mobileOpen : undefined}><b>{currentTrack?.t || 'Nothing playing'}</b><small>{currentTrack ? currentTrack.a : links.length ? 'Pick a playlist' : ''}</small></div>{currentTrack && <div className="nowsave-wrap"><button id="nowsave" className={inCurrentPlaylist ? 'on' : ''} onClick={toggleSaveMenu} aria-label={inCurrentPlaylist ? 'Saved' : 'Add to playlist'} aria-expanded={saveOpen} data-tooltip={inCurrentPlaylist ? 'Saved' : 'Add to playlist'}><Icon name={inCurrentPlaylist ? 'check' : 'add'} size={16}/></button>{saveOpen && <div className="save-menu" role="dialog" aria-modal="true" aria-label="Add to playlist"><div className="save-head"><b>Add to playlist</b><button className="save-close" onClick={() => setSaveOpen(false)} aria-label="Close"><Icon name="close" size={16}/></button></div><div className="save-list">{links.length ? links.map((l) => { const inIt = !!(saveContains && saveContains[l.url || l.name]); return <button key={l.url || l.name} className={`save-row ${inIt ? 'in' : ''}`} onClick={() => togglePlaylistMembership(l)} aria-pressed={inIt}><span className="save-name">{l.name || '?'}</span><span className="save-mark"><Icon name={inIt ? 'check' : 'add'} size={16}/></span></button>; }) : <div className="save-empty"><p>No playlists yet</p><button className="pill-cta" onClick={() => { setSaveOpen(false); setLinkOpen(true); }}><Icon name="add" size={20}/>Add a Spotify link</button></div>}</div></div>}</div>}</div><div id="ctr">{controls()}{progress()}</div><div id="rside">{volumeRow()}<button id="dfsBtn" disabled={!currentTrack} className={`aicon desktop-fullscreen ${desktopPlayer ? 'is-open' : ''}`} onClick={toggleDesktop} data-tooltip={desktopPlayer ? 'Exit full screen' : 'Full screen'} aria-label={desktopPlayer ? 'Exit full screen' : 'Full screen'}><Icon name={desktopPlayer ? 'exitFullscreen' : 'fullscreen'}/></button></div></div></footer>
    <div id="fs" className={mobilePlayer ? 'on' : ''} role="dialog" aria-modal={mobilePlayer ? true : undefined} aria-label="Now playing" onTouchStart={(e) => gestureStart(e, 'fs')} onTouchMove={(e) => gestureMove(e, 'fs')} onTouchEnd={(e) => gestureEnd(e, 'fs')} onTouchCancel={(e) => gestureEnd(e, 'fs')} onClickCapture={suppressGestureClick}><div id="fsHead"><button id="fsGrip" onClick={mobileClose} aria-label="Close player"><Icon name="chevronDown" size={24}/></button><span id="fsPl">{playingPlaylist || 'Now playing'}</span><span className="fsHeadEnd" aria-hidden="true"/></div><div id="fsArt" style={{ background: currentTrack ? coverBackground(trackCover(currentTrack), currentTrack.t) : '#282828' }} onMouseEnter={() => warmCover(trackCover(currentTrack))}/><div id="fsTxt"><b>{currentTrack?.t || 'Nothing playing'}</b><small>{currentTrack?.a || 'Pick a playlist'}</small></div><div id="fsQueue" style={{ display: upcoming.length ? '' : 'none' }}><div id="fsQhead"><b>Up next</b></div><div id="fsQrows">{mobilePlayer && upcoming.map((i, n) => <div className="fsQrow" key={`${trackKey(queue[i])}-${i}`} role="button" tabIndex={n === 0 ? 0 : -1} aria-label={`Play ${queue[i]?.t || ''}`} onClick={() => playIndex(i)} onKeyDown={rowKeys(() => playIndex(i))}><span className="fsQn">{n + 1}</span><span className="fsQcov" style={{ background: coverBackground(trackCover(queue[i]), queue[i]?.t) }}/><span className="fsQt"><b>{queue[i]?.t}</b><small>{queue[i]?.a}</small></span><span className="fsQtime">{fmt(queue[i]?.ms)}</span></div>)}</div></div><div id="fsIsland">{progress(true)}{controls(true)}{volumeRow(true)}</div></div>
    {desktopPlayer && <div id="dfs" role="dialog" aria-modal="true" aria-label="Now playing" className={`open ${desktopIdle ? 'idle' : ''}`} onMouseMove={() => setDesktopIdle(false)}><div id="dfsMain"><div id="dfsTop"><span id="dfsTopTitle">{playingPlaylist || 'Now playing'}</span><button id="dfsExit" onClick={() => setDesktopPlayer(false)} data-tooltip="Exit full screen" aria-label="Exit full screen"><Icon name="exitFullscreen" size={20}/></button></div><div id="dfsArt" style={{ background: currentTrack ? coverBackground(trackCover(currentTrack), currentTrack.t) : '#282828' }}/><div id="dfsInfo"><b id="dfsTitle">{currentTrack?.t || 'Nothing playing'}</b><small id="dfsArtist">{currentTrack?.a || 'Pick a playlist'}</small></div></div><div id="dfsQueue" style={{ display: queue.length ? '' : 'none' }}><div id="dfsQhead"><b>Queue</b><span id="dfsQcount">{queue.length} {queue.length === 1 ? 'track' : 'tracks'}</span></div><div id="dfsQrows">{currentTrack ? <><div className="dfsQsect">Now Playing</div><QueueRow track={currentTrack} cover={coverBackground(trackCover(currentTrack), currentTrack.t)} active onClick={() => playIndex(currentIndex)} />{upcoming.length > 0 && <div className="dfsQsect">Next Up</div>}{upcoming.map((i) => <QueueRow key={`${trackKey(queue[i])}-${i}`} track={queue[i]} cover={coverBackground(trackCover(queue[i]), queue[i]?.t)} onClick={() => playIndex(i)}/>)}</> : queue.map((track, index) => <QueueRow key={`${trackKey(track)}-${index}`} track={track} cover={coverBackground(trackCover(track), track.t)} onClick={() => playIndex(index)}/>)}</div></div></div>}
    <ToastStack items={[
      ...toastItems.map((item) => ({
        key: item.id, variant: item.variant, role: item.variant === 'error' ? 'alert' : 'status',
        icon: item.variant === 'loading' ? <i className="toast-spinner"/> : <Icon name={item.variant === 'success' ? 'check' : item.variant === 'error' ? 'alert' : 'info'} size={18}/>,
        body: <p className="toast-message">{item.message}</p>,
        onClose: () => dismissToast(item.id), closeLabel: 'Dismiss notification',
        onTap: item.variant === 'error' ? () => copyText(item.message) : undefined,
      })),
      ...((upNext || (smartShuffleSearching && currentTrack)) && currentTrack && !desktopPlayer && !upNextDismissed ? [{
        key: 'upnext', variant: 'upnext', role: 'status', icon: <Icon name="next" size={16}/>,
        body: <div className="toast-body"><small className="toast-eyebrow">Up next</small>{smartShuffleSearching ? <b>Smart shuffle is finding songs…</b> : <b className="toast-track">{displayNextTrack?.t || ''}{displayNextTrack?.a && <span> · {displayNextTrack.a}</span>}</b>}</div>,
        onClose: () => { upNextGone.current = true; setUpNext(false); setUpNextDismissed(true); }, closeLabel: 'Dismiss up next notification',
      }] : []),
      ...(download ? [{
        key: 'download', variant: download.status === 'done' ? 'success' : 'download', role: 'status',
        icon: download.status === 'done' ? <Icon name="check" size={18}/> : <Download size={18} strokeWidth={2} aria-hidden="true"/>,
        body: <div className="toast-body"><div className="toast-title"><b>{download.status === 'done' ? 'Download ready' : download.status === 'queued' ? 'Starting download' : download.tries > 1 ? 'Trying another upload' : download.pct >= 100 ? (download.pick ? 'Checking the song…' : 'Finishing…') : 'Downloading'}</b>{download.pct > 0 && download.pct < 100 && <small className="toast-percent">{Math.round(download.pct)}%</small>}</div><span>{download.label || 'Track'}</span></div>,
        footer: <div className={`toast-progress${download.pct > 0 && (download.pct < 100 || download.status === 'done') ? '' : ' waiting'}`} role="progressbar" aria-label="Download progress" aria-valuemin="0" aria-valuemax="100" aria-valuenow={Math.round(download.pct)}><i style={{ width: `${download.pct}%` }}/></div>,
      }] : []),
    ]}/>
    <audio ref={audioRef} preload="auto" />

  </>;
}

// A labelled play pill. The hidden sizer holds every label the pill can show, so
// the pill keeps one width whichever state it is in.
function PillFace({ icon, label, labels }) { return <><span className="pill-now"><Icon name={icon} size={24}/><span className="pill-label">{label}</span></span><span className="pill-size" aria-hidden="true">{labels.map((l) => <span key={l}>{l}</span>)}</span></>; }
function QueueRow({ track, cover, active = false, onClick }) { return <div className={`dfsQrow ${active ? 'cur' : ''}`} role="button" tabIndex={active ? 0 : -1} aria-label={`Play ${track?.t || ''}`} onClick={onClick} onKeyDown={rowKeys(onClick)}><span className="dfsQcov" style={{ background: cover || (track?.cover ? escStyle(track.cover) : gradient(track?.t)) }}/><span className="dfsQt"><b>{track?.t}</b><small>{track?.a}</small></span></div>; }

// Toasts stack like Sonner: the newest sits nearest the anchor edge, the next
// two peek out behind it at the front card's height, and hovering, focusing or
// tapping the stack fans every card out at its own measured height. A card that
// leaves keeps its last render for the length of its exit animation.
const TOAST_GAP = 8, TOAST_PEEK = 12, TOAST_VISIBLE = 3, TOAST_EXIT_MS = 180;
// The async Clipboard API exists only in a secure context, and an Android
// WebView pointed at a LAN address is not one, so fall back to execCommand
// while the tap's user activation is still live.
function copyText(text) {
  const legacy = () => {
    const area = document.createElement('textarea');
    area.value = text;
    area.setAttribute('readonly', '');
    area.style.cssText = 'position:fixed;top:0;left:0;opacity:0;pointer-events:none';
    document.body.appendChild(area);
    area.select();
    let ok = false;
    try { ok = document.execCommand('copy'); } catch { ok = false; }
    area.remove();
    return ok;
  };
  if (window.isSecureContext && navigator.clipboard?.writeText) return navigator.clipboard.writeText(text).then(() => true, legacy);
  return Promise.resolve(legacy());
}
function ToastStack({ items }) {
  const [expanded, setExpanded] = useState(false);
  const [copied, setCopied] = useState('');
  const copiedTimer = useRef(0);
  const [heights, setHeights] = useState({});
  const [leaving, setLeaving] = useState([]);
  const rows = useRef(new Map());
  const shown = useRef([]);
  const previous = useRef([]);
  useLayoutEffect(() => {
    const keys = new Set(items.map((item) => item.key));
    const gone = previous.current.filter((entry) => !keys.has(entry.item.key));
    previous.current = shown.current;
    if (!gone.length) return;
    setLeaving((list) => [...list.filter((entry) => !keys.has(entry.item.key)), ...gone]);
    setTimeout(() => setLeaving((list) => list.filter((entry) => !gone.includes(entry))), TOAST_EXIT_MS);
  }); // every render: hovering moves cards without changing `items`, and a leaving card must start where it was drawn
  useLayoutEffect(() => {
    const next = {};
    rows.current.forEach((el, key) => { next[key] = el.offsetHeight + 2; });
    if (Object.keys(next).some((key) => next[key] !== heights[key]) || Object.keys(next).length !== Object.keys(heights).length) setHeights(next);
  });
  useEffect(() => { if (!items.length) setExpanded(false); }, [items.length]);
  const front = heights[items[0]?.key] || 54;
  let offset = 0;
  const placed = items.map((item, index) => {
    const y = expanded ? offset : index * TOAST_PEEK;
    offset += (heights[item.key] || front) + TOAST_GAP;
    return { item, index, y };
  });
  shown.current = placed;
  const tall = expanded ? Math.max(0, offset - TOAST_GAP) : front + Math.min(items.length - 1, TOAST_VISIBLE - 1) * TOAST_PEEK;
  const card = ({ item, index, y }, exiting) => {
    const behind = !expanded && index > 0;
    const scale = behind ? 1 - index * 0.05 : 1;
    const isCopied = copied === item.key;
    // A peeking card leaves the tap to the stack, which fans the deck out.
    const tap = item.onTap && !behind && !exiting ? (event) => {
      event.stopPropagation();
      Promise.resolve(item.onTap()).then((ok) => {
        if (!ok) return;
        clearTimeout(copiedTimer.current);
        setCopied(item.key);
        copiedTimer.current = setTimeout(() => setCopied(''), 1600);
      });
    } : undefined;
    return <div key={item.key} className={`toast-card toast-${item.variant}${behind ? ' toast-behind' : ''}${exiting ? ' toast-leaving' : ''}${tap ? ' toast-tappable' : ''}${isCopied ? ' toast-copied' : ''}`} role={item.role} aria-hidden={exiting || undefined} data-depth={behind ? Math.min(index, TOAST_VISIBLE) : undefined}
      style={{ '--y': `${y}px`, '--s': scale, zIndex: 50 - index, height: behind ? front : heights[item.key] || 'auto', opacity: index >= TOAST_VISIBLE && !expanded ? 0 : undefined }}
      onClick={tap}>
      <div className="toast-inner" ref={(el) => { if (el && !exiting) rows.current.set(item.key, el); else if (!exiting) rows.current.delete(item.key); }}>
        <div className="toast-row">
          <span className="toast-icon" aria-hidden="true">{isCopied ? <Icon name="check" size={18}/> : item.icon}</span>
          {item.body}
          {isCopied && <span className="sr-only">Copied to clipboard</span>}
          {item.onClose && <button className="toast-close" type="button" aria-label={item.closeLabel} tabIndex={behind ? -1 : 0} onClick={(event) => { event.stopPropagation(); item.onClose(); }}><Icon name="close" size={14}/></button>}
        </div>
        {item.footer}
      </div>
    </div>;
  };
  return <section id="toast" className={`toast-viewport${expanded ? ' expanded' : ''}`} aria-label="Notifications" aria-live="polite" style={{ height: items.length ? tall : 0 }}
    onMouseEnter={() => setExpanded(true)} onMouseLeave={() => setExpanded(false)}
    onFocus={() => setExpanded(true)} onBlur={(event) => { if (!event.currentTarget.contains(event.relatedTarget)) setExpanded(false); }}
    onClick={() => { if (window.matchMedia('(hover: none)').matches) setExpanded((value) => !value); }}>
    {placed.map((entry) => card(entry, false))}
    {leaving.map((entry) => card(entry, true))}
  </section>;
}

class AppBoundary extends React.Component {
  constructor(props) { super(props); this.state = { failed: false, rollbackError: '' }; }
  static getDerivedStateFromError() { return { failed: true }; }
  componentDidCatch() { this.showRecovery(); }
  componentDidUpdate() { if (this.state.failed) this.showRecovery(); }
  showRecovery() {
    const panel = document.getElementById('recovery');
    if (panel) panel.classList.add('visible');
    window.__kotShowRecovery?.();
  }
  rollback = async () => {
    this.setState({ rollbackError: '' });
    try {
      const response = await fetch('/api/update/rollback', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
      const result = await response.json();
      this.setState({ rollbackError: result.error || 'No recovery instructions were returned.' });
    } catch {
      this.setState({ rollbackError: 'Could not get recovery instructions. Close and reopen the app, then try again.' });
    }
  };
  render() {
    if (this.state.failed) return <main style={{ minHeight: '100vh', display: 'grid', placeItems: 'center', padding: 24, background: '#090909', color: '#fff', fontFamily: 'system-ui,sans-serif', textAlign: 'center' }}><div><h1 style={{ fontSize: 22 }}>Kotassium couldn’t start</h1><p style={{ color: '#aaa' }}>The player hit a problem. Reload it, or follow the recovery instructions to restore the previous app version if available.</p>{window.__kotRollbackAvailable && <button onClick={this.rollback} style={{ margin: '12px 8px 0', padding: '10px 18px', borderRadius: 24, background: '#1ed760', color: '#07140a', fontWeight: 700 }}>Restore previous version</button>}<button onClick={() => location.reload()} style={{ margin: '12px 8px 0', padding: '10px 18px', borderRadius: 24, background: '#292929', color: '#fff', fontWeight: 700 }}>Reload player</button>{this.state.rollbackError && <p role="status" style={{ color: '#aaa', maxWidth: 560 }}>{this.state.rollbackError}</p>}</div></main>;
    return this.props.children;
  }
}

// Touch + pointer gestures work on Android WebView and desktop browsers.
function bootstrap() {
  createRoot(document.getElementById('root')).render(<AppBoundary><><App/><TooltipLayer/></></AppBoundary>);
  if ('serviceWorker' in navigator && (location.protocol === 'https:' || location.hostname === '127.0.0.1' || location.hostname === 'localhost')) navigator.serviceWorker.register('/sw.js').catch(() => {});
}

bootstrap();
