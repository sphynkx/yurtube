/**
 * Cue text -> DOM, with a small safe subset of markup (no innerHTML: text always goes through text nodes).
 *   <b> <i> <u> <s> <sub> <sup> <ruby> <rt>   as they are
 *   <a href="https://...">                     a link (http, https, mailto only)
 *   <c.spk1.other> and <v Name>                a span with the classes (speaker colours) / a title
 * Everything else (unknown tags, timestamps) is dropped, its text stays.
 * The browser's own cue.getCueAsHTML() knows only b/i/u/c/v/ruby/rt/lang, so sub, sup, s and a need this.
 */
const PLAIN = { b: 1, i: 1, u: 1, s: 1, sub: 1, sup: 1, ruby: 1, rt: 1 };
const ENT = { '&amp;': '&', '&lt;': '<', '&gt;': '>', '&nbsp;': '\u00a0', '&lrm;': '\u200e', '&rlm;': '\u200f' };
const TOKEN = /<(\/?)([A-Za-z][A-Za-z0-9]*)((?:\.[^\s.>]+)*)(?:\s+([^>]*))?>|<\/?[^<>]*>|[^<]+|</g;

function decode(t) {
  return t.replace(/&(?:amp|lt|gt|nbsp|lrm|rlm);/g, (m) => ENT[m]);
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
    } else if (name === 'a') {
      const href = safeHref(m[4]);
      if (href) {
        el = document.createElement('a');
        el.href = href;
        el.target = '_blank';
        el.rel = 'noopener noreferrer';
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
