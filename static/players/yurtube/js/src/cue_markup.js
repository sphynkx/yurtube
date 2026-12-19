/**
 * Cue text -> DOM, with a small safe subset of markup (no innerHTML: text always goes through text nodes).
 *   <b> <i> <u> <s> <sub> <sup> <ruby> <rt>   as they are
 *   <a href="https://...">                     a link (http, https, mailto only)
 *   <c.spk1.other> and <v Name>                a span with the classes (speaker colours) / a title
 * Everything else (unknown tags, timestamps) is dropped, its text stays.
 * The browser's own cue.getCueAsHTML() knows only b/i/u/c/v/ruby/rt/lang, so sub, sup, s and a need this.
 */
const PLAIN = { b: 1, i: 1, u: 1, s: 1, sub: 1, sup: 1, ruby: 1, rt: 1, span: 1 };
const STYLABLE = { b: 1, i: 1, u: 1, s: 1, sub: 1, sup: 1, span: 1, font: 1, a: 1 };
const FONT_SIZES = [0.7, 0.85, 1, 1.2, 1.5, 1.8, 2];   // <font size=1..7>, 3 = normal
const COLOR_RE = /^(?:#[0-9a-f]{3,8}|[a-z]{3,30}|(?:rgb|hsl)a?\(\s*[\d.]+%?(?:\s*,\s*[\d.]+%?){2,3}\s*\))$/i;
const SIZE_RE = /^(\d*\.?\d+)(px|em|rem|%|pt)$/i;
const SIZE_LIMITS = { px: [10, 48], em: [0.6, 2.5], rem: [0.6, 2.5], '%': [60, 250], pt: [8, 36] };
const ENT = { '&amp;': '&', '&lt;': '<', '&gt;': '>', '&nbsp;': '\u00a0', '&lrm;': '\u200e', '&rlm;': '\u200f' };
const TOKEN = /<(\/?)([A-Za-z][A-Za-z0-9]*)((?:\.[^\s.>]+)*)(?:\s+([^>]*))?>|<\/?[^<>]*>|[^<]+|</g;

function decode(t) {
  return t.replace(/&(?:amp|lt|gt|nbsp|lrm|rlm);/g, (m) => ENT[m]);
}

function attrOf(attrs, name) {
  const re = new RegExp('(?:^|\\s)' + name + '\\s*=\\s*(?:"([^"]*)"|\'([^\']*)\'|([^\\s"\'>]+))', 'i');
  const m = re.exec(attrs || '');
  return m ? decode((m[1] != null ? m[1] : m[2] != null ? m[2] : m[3]).trim()) : null;
}

function clampSize(v) {
  const m = SIZE_RE.exec(v);
  if (!m) return null;
  const unit = m[2].toLowerCase();
  const lim = SIZE_LIMITS[unit];
  const n = Math.min(lim[1], Math.max(lim[0], parseFloat(m[1])));
  return n + unit;
}

/** A small whitelist of CSS: no url(), no expressions, sizes are clamped. */
function applyStyle(el, css) {
  String(css || '').split(';').forEach((decl) => {
    const k = decl.indexOf(':');
    if (k < 1) return;
    const prop = decl.slice(0, k).trim().toLowerCase();
    const val = decl.slice(k + 1).trim();
    if (!val) return;
    if (prop === 'color') {
      if (COLOR_RE.test(val)) el.style.color = val;
    } else if (prop === 'background' || prop === 'background-color') {
      if (COLOR_RE.test(val)) el.style.backgroundColor = val;
    } else if (prop === 'font-size') {
      const v = clampSize(val);
      if (v) el.style.fontSize = v;
    } else if (prop === 'font-weight') {
      if (/^(normal|bold|[1-9]00)$/i.test(val)) el.style.fontWeight = val.toLowerCase();
    } else if (prop === 'font-style') {
      if (/^(normal|italic)$/i.test(val)) el.style.fontStyle = val.toLowerCase();
    } else if (prop === 'text-decoration') {
      if (/^(none|underline|line-through)(\s+(underline|line-through))?$/i.test(val)) el.style.textDecoration = val.toLowerCase();
    }
  });
}

function applyAttrs(el, name, attrs) {
  if (!attrs) return;
  if (name === 'font') {
    const color = attrOf(attrs, 'color');
    if (color && COLOR_RE.test(color)) el.style.color = color;
    const size = attrOf(attrs, 'size');
    if (size) {
      let n = NaN;
      if (/^[+-]\d$/.test(size)) n = 3 + parseInt(size, 10);
      else if (/^\d$/.test(size)) n = parseInt(size, 10);
      if (!Number.isNaN(n)) {
        n = Math.min(7, Math.max(1, n));
        el.style.fontSize = FONT_SIZES[n - 1] + 'em';
      } else {
        const v = clampSize(size);
        if (v) el.style.fontSize = v;
      }
    }
  }
  if (STYLABLE[name]) {
    const st = attrOf(attrs, 'style');
    if (st) applyStyle(el, st);
    const title = attrOf(attrs, 'title');
    if (title) el.title = title;
  }
}

function safeHref(attrs) {
  const m = /href\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))/i.exec(attrs || '');
  const h = m ? decode((m[1] != null ? m[1] : m[2] != null ? m[2] : m[3]).trim()) : '';
  return /^(https?:|mailto:)/i.test(h) ? h : '';
}

export function cueMarkupToFragment(text) {
  const frag = document.createDocumentFragment();
  const stack = [];                 // {name, el}
  const top = () => (stack.length ? stack[stack.length - 1].el : frag);
  let m;
  TOKEN.lastIndex = 0;
  while ((m = TOKEN.exec(text)) !== null) {
    if (m[2] === undefined) {
      const s = m[0];
      if (s[0] !== '<' || s === '<') top().appendChild(document.createTextNode(decode(s)));   // text (a stray "<" is text too)
      continue;                                                                       // other tags: dropped
    }
    const name = m[2].toLowerCase();
    if (m[1]) {                                                                      // closing tag
      for (let k = stack.length - 1; k >= 0; k--) {
        if (stack[k].name === name) { stack.length = k; break; }
      }
      continue;
    }
    let el = null;
    if (PLAIN[name]) {
      el = document.createElement(name);
      applyAttrs(el, name, m[4]);
    } else if (name === 'font') {
      el = document.createElement('span');
      applyAttrs(el, name, m[4]);
    } else if (name === 'a') {
      const href = safeHref(m[4]);
      if (href) {
        el = document.createElement('a');
        el.href = href;
        el.target = '_blank';
        el.rel = 'noopener noreferrer';
        applyAttrs(el, name, m[4]);
        el.addEventListener('click', (e) => e.stopPropagation());
      }
    } else if (name === 'c' || name === 'v') {
      el = document.createElement('span');
      m[3].split('.').filter(Boolean).forEach((c) => el.classList.add(c));
      if (name === 'v' && m[4]) el.title = decode(m[4].trim());
    }
    if (!el) {
      stack.push({ name, el: top() });      // unknown tag: its content goes to the parent
      continue;
    }
    top().appendChild(el);
    stack.push({ name, el });
  }
  return frag;
}
