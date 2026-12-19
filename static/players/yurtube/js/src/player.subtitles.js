import { cueMarkupToFragment } from './cue_markup.js';
/**
 * Subtitles module - manages subtitle/caption tracks and UI
 */

/**
 * Get English display name for a language code using Intl.DisplayNames
 */
let _langNamesEn = null;
function _getLangNamesEn() {
  if (_langNamesEn) return _langNamesEn;
  try {
    if (typeof Intl !== 'undefined' && Intl.DisplayNames) {
      _langNamesEn = new Intl.DisplayNames(['en'], { type: 'language' });
    }
  } catch {}
  return _langNamesEn;
}

export function langDisplayNameEn(code, fallbackLabel) {
  const raw = String(code || '').trim();
  if (!raw) return String(fallbackLabel || '');
  if (raw.toLowerCase() === 'auto') return 'Auto';

  // for Intl.DisplayNames we pass primary language subtag only
  const base = raw.split('-', 1)[0].toLowerCase();
  try {
    const dn = _getLangNamesEn();
    if (dn && typeof dn.of === 'function') {
      const name = dn.of(base);
      if (name) return name.charAt(0).toUpperCase() + name.slice(1);
    }
  } catch {}
  return String(fallbackLabel || raw);
}

/**
 * Get all subtitle/caption tracks from a video element
 */
export function subtitleTracks(video) {
  try {
    return video.textTracks ? Array.prototype.filter.call(video.textTracks, function (tr) {
      return tr.kind === 'subtitles' || tr.kind === 'captions';
    }) : [];
  } catch {
    return [];
  }
}

/**
 * Check if video has any subtitle tracks
 */
export function anySubtitleTracks(video) {
  return subtitleTracks(video).length > 0;
}

/**
 * Get the currently active track based on activeTrackIndex
 */
export function chooseActiveTrack(video, activeTrackIndex) {
  const subs = subtitleTracks(video);
  if (subs.length === 0) return null;
  const idx = (activeTrackIndex < 0 || activeTrackIndex >= subs.length) ? 0 : activeTrackIndex;
  return subs[idx];
}

/**
 * Apply track modes - set active track to 'hidden', others to 'disabled'
 */
export function applyPageModes(video, activeTrackIndex, overlayActive) {
  const subs = subtitleTracks(video);
  subs.forEach(function (tr, i) {
    tr.mode = (i === activeTrackIndex && overlayActive) ? 'hidden' : 'disabled';
  });
}


/**
 * Speaker colours (diarization). Captions may contain <c.spkN>..</c> tags
 * (N = 1..32, numbered by first appearance in the video). The first 16 colours are fixed
 * (speaker 1 is always teal-green), further ones are generated on the golden angle of the hue
 * circle. Same colours as the fallbacks in the player CSS.
 */
const SPK_BASE = ['#4db6ac', '#ffd54f', '#5c9dff', '#f48fb1', '#81c784', '#ffb74d', '#ba68c8', '#e57373', '#aed581', '#7986cb', '#ff8a65', '#b39ddb', '#dce775', '#a1887f', '#f06292', '#90a4ae'];
const SPK_MAX = 32;

function spkColor(n) {
  if (n <= SPK_BASE.length) return SPK_BASE[n - 1];
  const h = Math.round(((n - SPK_BASE.length - 1) * 137.508 + 20) % 360);
  return 'hsl(' + h + ', 60%, 70%)';
}

/**
 * Set CSS variables --yrp-spk1..32 on the element (once per element)
 */
function applySpeakerPalette(el) {
  if (!el || el.__yrpSpkPal) return;
  el.__yrpSpkPal = true;
  try {
    for (let n = 1; n <= SPK_MAX; n++) el.style.setProperty('--yrp-spk' + n, spkColor(n));
  } catch {}
}

/**
 * Render a cue into the overlay box. Uses cue.getCueAsHTML() so WebVTT markup
 * (<c.spkN>, <i>, <b>, <u>, <s>, <sub>, <sup>, <a href>) is rendered by cue_markup.js; falls back to plain text.
 * Re-renders only when the cue changes (avoids DOM churn on every timeupdate).
 */
function renderCueInto(box, cue) {
  if (!box) return;
  if (box.__yrpCue === cue && box.__yrpCueInit) return;
  box.__yrpCue = cue;
  box.__yrpCueInit = true;
  box.textContent = '';
  if (!cue) return;
  let frag = null;
  try {
    frag = cueMarkupToFragment(String(cue.text || '').replace(/\r/g, ''));
  } catch {}
  try {
    if (!frag && typeof cue.getCueAsHTML === 'function') frag = cue.getCueAsHTML();
  } catch {}
  if (frag) box.appendChild(frag);
  else box.textContent = String(cue.text || '').replace(/\r/g, '');
}

/**
 * Get current cue object from active track at video's current time
 */
export function currentCue(video, activeTrackIndex) {
  const tr = chooseActiveTrack(video, activeTrackIndex);
  if (!tr || !tr.cues) return null;
  const ct = video.currentTime || 0;
  for (let i = 0; i < tr.cues.length; i++) {
    const c = tr.cues[i];
    if (ct >= c.startTime && ct <= c.endTime) return c;
  }
  return null;
}

/**
 * Get current cue text from active track at video's current time
 */
export function currentCueText(video, activeTrackIndex) {
  const c = currentCue(video, activeTrackIndex);
  return c ? (c.text || '').replace(/\r/g, '') : '';
}

/**
 * Get list of track info with language and labels
 */
export function trackInfoList(video) {
  const subs = subtitleTracks(video);
  return subs.map(function (tr, i) {
    // IMPORTANT: use srclang fallback (most browsers don't populate TextTrack.language reliably)
    const code = String(tr.language || tr.srclang || '').toLowerCase();
    const rawLabel = String(tr.label || code || ('Lang ' + (i + 1)));
    const label = langDisplayNameEn(code, rawLabel);
    return { index: i, lang: code, label: label };
  });
}

/**
 * Find track index by language code
 */
export function findTrackIndexByLang(video, code) {
  const c = String(code || '').toLowerCase();
  const list = trackInfoList(video);
  for (var i = 0; i < list.length; i++) {
    if (list[i].lang === c) return list[i].index;
    if (list[i].label.toLowerCase() === c) return list[i].index;
  }
  return -1;
}

/**
 * Build the subtitles submenu view (On/Off options)
 */
export function buildSubtitlesMenuView(menu, overlayActive, styleBackButton, ensureTransparentMenuButton) {
  if (!menu) return;

  while (menu.firstChild) menu.removeChild(menu.firstChild);

  const back = document.createElement('button');
  back.type = 'button';
  back.className = 'yrp-menu-item';
  back.setAttribute('data-action', 'back');
  back.textContent = '← Back';
  styleBackButton(back);
  menu.appendChild(back);

  const onBtn = document.createElement('button');
  onBtn.type = 'button';
  onBtn.className = 'yrp-menu-item';
  onBtn.setAttribute('data-action', 'subs-on');
  onBtn.textContent = 'On' + (overlayActive ? ' ✓' : '');
  ensureTransparentMenuButton(onBtn);
  menu.appendChild(onBtn);

  const offBtn = document.createElement('button');
  offBtn.type = 'button';
  offBtn.className = 'yrp-menu-item';
  offBtn.setAttribute('data-action', 'subs-off');
  offBtn.textContent = 'Off' + (!overlayActive ? ' ✓' : '');
  ensureTransparentMenuButton(offBtn);
  menu.appendChild(offBtn);
}

/**
 * Build the languages submenu view
 */
export function buildLangsMenuView(menu, video, activeTrackIndex, styleBackButton, ensureTransparentMenuButton, buildScrollableListContainer) {
  if (!menu) return;

  while (menu.firstChild) menu.removeChild(menu.firstChild);

  const back = document.createElement('button');
  back.type = 'button';
  back.className = 'yrp-menu-item';
  back.setAttribute('data-action', 'back');
  back.textContent = '← Back';
  styleBackButton(back);
  menu.appendChild(back);

  const sc = buildScrollableListContainer(back, menu);
  menu.appendChild(sc);

  const list = trackInfoList(video);
  const cur = chooseActiveTrack(video, activeTrackIndex);
  const curLang = (cur && (cur.language || cur.srclang)) ? String(cur.language || cur.srclang).toLowerCase() : '';

  const sorted = list.slice().sort(function (a, b) {
    const aa = (a.lang || '').toLowerCase();
    const bb = (b.lang || '').toLowerCase();
    if (aa === 'auto' && bb !== 'auto') return -1;
    if (bb === 'auto' && aa !== 'auto') return 1;
    return (a.label || '').localeCompare(b.label || '');
  });

  sorted.forEach(function (ti) {
    const it = document.createElement('button');
    it.type = 'button';
    it.className = 'yrp-menu-item';
    it.setAttribute('data-action', 'select-lang');
    it.setAttribute('data-lang', ti.lang || '');

    const suffix = ti.lang ? ` (${ti.lang})` : '';
    // Check if this is the current language - compare both by index and by language code
    const isCurrentLang = (ti.index === activeTrackIndex) || (ti.lang && curLang && ti.lang === curLang);
    it.textContent = ti.label + suffix + (isCurrentLang ? ' ✓' : '');

    ensureTransparentMenuButton(it);
    sc.appendChild(it);
  });

  if (!sorted.length) {
    const empty = document.createElement('div');
    empty.className = 'yrp-menu-title';
    empty.style.marginTop = '6px';
    empty.style.fontSize = '12px';
    empty.style.opacity = '0.8';
    empty.textContent = 'No subtitle tracks';
    sc.appendChild(empty);
  }
}

/**
 * Refresh the subtitles button state
 */
export function refreshSubtitlesBtn(btnSubtitles, video, overlayActive) {
  if (!btnSubtitles) return;
  const has = anySubtitleTracks(video);
  btnSubtitles.disabled = !has;
  btnSubtitles.style.visibility = has ? 'visible' : 'hidden';
  btnSubtitles.classList.toggle('no-tracks', !has);
  btnSubtitles.classList.toggle('has-tracks', has);
  btnSubtitles.classList.toggle('active', has && overlayActive);
  btnSubtitles.classList.toggle('disabled-track', has && !overlayActive);
  btnSubtitles.setAttribute('aria-pressed', overlayActive ? 'true' : 'false');
}

/**
 * Update overlay text with current cue
 */
export function updateOverlayText(hooks, video, activeTrackIndex, overlayActive) {
  if (!hooks || !hooks.textBox) return;
  applySpeakerPalette(hooks.textBox);
  renderCueInto(hooks.textBox, overlayActive ? currentCue(video, activeTrackIndex) : null);
}

/**
 * Log track information for debugging
 */
export function logTracks(video, d, prefix) {
  const subs = subtitleTracks(video);
  const info = subs.map(function (tr, i) {
    return {
      i: i,
      mode: tr.mode,
      label: tr.label,
      srclang: tr.language || tr.srclang,
      cues: tr.cues ? tr.cues.length : 0,
      kind: tr.kind
    };
  });
  d(prefix, info);
}
