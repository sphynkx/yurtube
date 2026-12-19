(function () {
  'use strict';

  var root = document.getElementById('ask-root');
  if (!root) return;
  var VIDEO = root.getAttribute('data-video-id');
  var IS_OWNER = root.getAttribute('data-is-owner') === '1';
  // EMBED: block on the watch page - one chat per video and user, default model, no chat management
  var EMBED = root.getAttribute('data-mode') === 'embed';
  var BASE = '/ask/api';

  var $ = function (id) { return document.getElementById(id); };
  var elStatus = $('ask-status'), elNoDesc = $('ask-nodesc'), elDemoWrap = $('ask-demo-wrap'), elDemoBtn = $('ask-demo-btn'), elRegen = $('ask-regen-btn'), elCancelJob = $('ask-cancel-job');
  var elMain = $('ask-main'), elSessions = $('ask-sessions'), elModelWrap = $('ask-model-wrap'), elModel = $('ask-model');
  var elNew = $('ask-new'), elExport = $('ask-export'), elDelete = $('ask-delete');
  var elLog = $('ask-log'), elInput = $('ask-input'), elFile = $('ask-file'), elChips = $('ask-chips');
  var elSend = $('ask-send'), elStop = $('ask-stop');

  var session = null;      // current session object
  var attached = [];       // [{file_id, name}]
  var busy = false;
  var abortCtl = null;

  // CSRF (double submit): the token from the cookie goes into the X-CSRF-Token header.
  // Done here on purpose - this page must not depend on the global csrf_fetch.js patch.
  var CSRF_COOKIE = root.getAttribute('data-csrf-cookie') || 'yt_csrf';
  function csrfToken() {
    var parts = document.cookie ? document.cookie.split('; ') : [];
    for (var i = 0; i < parts.length; i++) {
      var p = parts[i], k = p.indexOf('=');
      if (k > 0 && p.slice(0, k) === CSRF_COOKIE) {
        try { return decodeURIComponent(p.slice(k + 1)); } catch (e) { return p.slice(k + 1); }
      }
    }
    return '';
  }
  function withCsrf(opts) {
    opts = opts || {};
    var h = {};
    var src = opts.headers || {};
    Object.keys(src).forEach(function (k) { h[k] = src[k]; });
    h['X-CSRF-Token'] = csrfToken();
    opts.headers = h;
    opts.credentials = 'same-origin';
    return opts;
  }

  function api(path, opts) {
    opts = withCsrf(opts);
    return fetch(BASE + path, opts).then(function (r) {
      return r.json().catch(function () { return { ok: false, error: 'bad_response', message: 'HTTP ' + r.status }; })
        .then(function (j) { j._http = r.status; return j; });
    });
  }
  function post(path, obj) {
    return api(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(obj || {}) });
  }

  function setStatus(text, isErr) {
    elStatus.textContent = text || '';
    elStatus.className = 'ask-status' + (isErr ? ' err' : '');
  }
  function errText(j) { return (j && (j.message || j.error)) || 'error'; }

  // ---------- rendering ----------
  var TC_RE = /\[(?:(\d{1,2}):)?(\d{1,3}):([0-5]\d)\]/g;

  function tcSeconds(m) {
    return (m[1] ? parseInt(m[1], 10) * 3600 : 0) + parseInt(m[2], 10) * 60 + parseInt(m[3], 10);
  }

  // Socionic aspects: ONLY this exact markup of the socio profile becomes a font element, built from our own table
  // (the model's attributes are never trusted); any other HTML stays plain text
  var ASPECTS = { P: '\u0427\u041b', L: '\u0411\u041b', E: '\u0427\u042d', R: '\u0411\u042d', F: '\u0427\u0421', S: '\u0411\u0421', I: '\u0427\u0418', T: '\u0411\u0418' };
  var ASPECT_RE = /<span title="([PLERFSIT]), [^"<>]{1,3}" class="socio-font">([PLERFSIT])<\/span>/g;

  function renderText(container, text, invalid) {
    var last = 0, m;
    ASPECT_RE.lastIndex = 0;
    while ((m = ASPECT_RE.exec(text)) !== null) {
      if (m[1] !== m[2]) continue;
      if (m.index > last) renderPlain(container, text.slice(last, m.index), invalid);
      var sp = document.createElement('span');
      sp.className = 'socio-font';
      sp.title = m[1] + ', ' + ASPECTS[m[1]];
      sp.textContent = m[1];
      container.appendChild(sp);
      last = m.index + m[0].length;
    }
    if (last < text.length) renderPlain(container, text.slice(last), invalid);
  }

  // rewind the video player of this page; returns false when there is none
  function seekPlayer(sec) {
    var v = document.querySelector('.yrp-container video') || document.querySelector('video.yrp-video');
    if (!v) return false;
    try {
      var d = v.duration;
      v.currentTime = (isFinite(d) && d > 0) ? Math.min(sec, Math.max(0, d - 0.1)) : sec;
      var pr = v.play();
      if (pr && pr.catch) pr.catch(function () { /* autoplay may be blocked: the video is just rewound */ });
    } catch (e) { return false; }
    var host = v.closest('.yrp-container') || v;
    try {
      var r = host.getBoundingClientRect();
      if (r.top < 0 || r.bottom > (window.innerHeight || document.documentElement.clientHeight)) {
        host.scrollIntoView({ behavior: 'smooth', block: 'center' });
      }
    } catch (e) { /* ignore */ }
    return true;
  }

  // text -> DOM: [mm:ss] become links to the video at that moment; everything else stays plain text
  function renderPlain(container, text, invalid) {
    invalid = invalid || [];
    var last = 0, m;
    TC_RE.lastIndex = 0;
    while ((m = TC_RE.exec(text)) !== null) {
      if (m.index > last) container.appendChild(document.createTextNode(text.slice(last, m.index)));
      var sec = tcSeconds(m);
      if (invalid.indexOf(sec) >= 0) {
        var bad = document.createElement('span');
        bad.className = 'tc-bad';
        bad.title = 'This time is beyond the video length';
        bad.textContent = m[0];
        container.appendChild(bad);
      } else {
        var a = document.createElement('a');
        a.className = 'tc';
        a.href = '/watch?v=' + encodeURIComponent(VIDEO) + '&t=' + sec;
        a.target = '_blank';
        a.rel = 'noopener';
        a.textContent = m[0];
        a.setAttribute('data-sec', String(sec));
        a.addEventListener('click', function (ev) {
          // on the watch page the link rewinds the player of this page; with Ctrl/Shift/middle click, or when there is
          // no player (the /ask page), it opens the video in a new tab as before.
          // The time is read from the clicked link itself: `sec` is a function-scope var shared by all links of a paragraph.
          if (ev.ctrlKey || ev.metaKey || ev.shiftKey || ev.button) return;
          var t = parseInt(ev.currentTarget.getAttribute('data-sec'), 10);
          if (isFinite(t) && seekPlayer(t)) ev.preventDefault();
        });
        container.appendChild(a);
      }
      last = m.index + m[0].length;
    }
    if (last < text.length) container.appendChild(document.createTextNode(text.slice(last)));
  }

  function fileUrl(fid) {
    return BASE + '/sessions/' + encodeURIComponent(session.session_id) + '/files/' + encodeURIComponent(fid);
  }

  var ICON_COPY = '<svg viewBox="0 0 24 24" width="14" height="14" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round"><rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5 15V6a2 2 0 0 1 2-2h9"/></svg>';
  var ICON_OK = '<svg viewBox="0 0 24 24" width="14" height="14" aria-hidden="true" fill="none" stroke="#1a7f37" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><path d="M5 12.5l4.5 4.5L19 7.5"/></svg>';
  var ICON_FAIL = '<svg viewBox="0 0 24 24" width="14" height="14" aria-hidden="true" fill="none" stroke="#b00020" stroke-width="2.5" stroke-linecap="round"><path d="M6 6l12 12M18 6L6 18"/></svg>';

  // "Copy" button in the top-right corner of a message block: copies the whole text of the block
  function copyText(text, btn) {
    function done(ok) {
      btn.innerHTML = ok ? ICON_OK : ICON_FAIL;
      btn.title = ok ? 'Copied' : 'Copy failed';
      setTimeout(function () { btn.innerHTML = ICON_COPY; btn.title = 'Copy this message'; }, 1500);
    }
    function fallback() {
      var ta = document.createElement('textarea');
      ta.value = text;
      ta.style.cssText = 'position:fixed;left:-9999px;top:0;opacity:0';
      document.body.appendChild(ta);
      ta.select();
      var ok = false;
      try { ok = document.execCommand('copy'); } catch (e) { ok = false; }
      document.body.removeChild(ta);
      done(ok);
    }
    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(text).then(function () { done(true); }, fallback);
    } else {
      fallback();
    }
  }

  function addMessage(role, parts, meta) {
    var wrap = document.createElement('div');
    wrap.className = 'ask-msg ' + role;
    var box = document.createElement('div');
    box.className = 'bbox';
    var bubble = document.createElement('div');
    bubble.className = 'bubble';
    var invalid = (meta && meta.invalid_timecodes) || [];
    (parts || []).forEach(function (p) {
      if (p.type === 'text') {
        var span = document.createElement('span');
        renderText(span, p.text || '', invalid);
        bubble.appendChild(span);
      } else if (p.type === 'attachment') {
        var a = document.createElement('a');
        a.className = 'att';
        a.href = fileUrl(p.file_id);
        a.textContent = '📎 ' + (p.name || 'file');
        bubble.appendChild(a);
      }
    });
    box.appendChild(bubble);
    var cp = document.createElement('button');
    cp.type = 'button';
    cp.className = 'ask-copy';
    cp.innerHTML = ICON_COPY;
    cp.title = 'Copy this message';
    cp.setAttribute('aria-label', 'Copy this message');
    cp.addEventListener('click', function () { copyText(bubble.textContent || '', cp); });
    box.appendChild(cp);
    wrap.appendChild(box);
    elLog.appendChild(wrap);
    elLog.scrollTop = elLog.scrollHeight;
    return bubble;
  }

  function addError(text) {
    var wrap = document.createElement('div');
    wrap.className = 'ask-msg error';
    var b = document.createElement('div');
    b.className = 'bubble';
    b.textContent = text;
    wrap.appendChild(b);
    elLog.appendChild(wrap);
    elLog.scrollTop = elLog.scrollHeight;
  }

  var ph0 = null;
  function setBusy(v) {
    busy = v;
    elStop.hidden = !v;
    if (ph0 === null) ph0 = elInput.placeholder;
    elInput.placeholder = v ? 'You can type the next message now, it will be sent when the answer is done' : ph0;
  }

  function renderChips() {
    elChips.textContent = '';
    attached.forEach(function (f, i) {
      var c = document.createElement('span');
      c.className = 'ask-chip';
      c.textContent = '📎 ' + f.name;
      var x = document.createElement('button');
      x.type = 'button';
      x.textContent = '×';
      x.title = 'Remove';
      x.onclick = function () { attached.splice(i, 1); renderChips(); };
      c.appendChild(x);
      elChips.appendChild(c);
    });
  }

  // ---------- sessions ----------
  function fillSessions(list, selectId) {
    elSessions.textContent = '';
    list.forEach(function (s) {
      var o = document.createElement('option');
      o.value = s.session_id;
      var when = (s.updated_at || s.created_at || '').replace('T', ' ').replace('Z', '').slice(0, 16);
      o.textContent = (s.title ? s.title + ' - ' : '') + when + ' (' + s.message_count + ')';
      elSessions.appendChild(o);
    });
    if (selectId) elSessions.value = selectId;
  }

  function showSessionControls() {
    var has = !!session;
    elExport.hidden = !has;
    elDelete.hidden = EMBED || !has;
    if (has) elExport.href = BASE + '/sessions/' + encodeURIComponent(session.session_id) + '/export';
  }

  function openSession(sid) {
    elLog.textContent = '';
    attached = []; renderChips();
    if (!sid) { session = null; showSessionControls(); return Promise.resolve(); }
    return api('/sessions/' + encodeURIComponent(sid) + '/history').then(function (j) {
      if (!j.ok) { setStatus(errText(j), true); return; }
      session = j.session;
      showSessionControls();
      (j.messages || []).forEach(function (m) { addMessage(m.role, m.parts, m.meta); });
      setStatus('');
    });
  }

  function newSession() {
    setStatus('Creating chat...');
    return post('/sessions', { v: VIDEO, model: elModel.value || '' }).then(function (j) {
      if (!j.ok) { setStatus(errText(j), true); return null; }
      session = j.session;
      var opt = document.createElement('option');
      opt.value = session.session_id;
      opt.textContent = 'New chat';
      elSessions.insertBefore(opt, elSessions.firstChild);
      elSessions.value = session.session_id;
      elLog.textContent = '';
      showSessionControls();
      setStatus('');
      return session;
    });
  }

  // ---------- sending ----------
  // messages typed while the model answers wait here and go out as ONE message when the answer is finished
  var waiting = { texts: [], ids: [] };

  function send() {
    var text = elInput.value.trim();
    if (!text && !attached.length) return;
    if (busy) {
      var parts0 = [];
      if (text) parts0.push({ type: 'text', text: text });
      attached.forEach(function (f) { parts0.push({ type: 'attachment', file_id: f.file_id, name: f.name }); });
      var b0 = addMessage('user', parts0);
      b0.style.opacity = '0.6';
      if (text) waiting.texts.push(text);
      attached.forEach(function (f) { waiting.ids.push(f.file_id); });
      elInput.value = ''; attached = []; renderChips();
      setStatus('Your message will be sent when the answer is finished');
      return;
    }
    doSend(text, attached.slice(), false);
  }

  function doSend(text, files, shown) {
    var go = session ? Promise.resolve(session) : newSession();
    go.then(function (s) {
      if (!s) return;
      if (!shown) {
        var parts = [];
        if (text) parts.push({ type: 'text', text: text });
        files.forEach(function (f) { parts.push({ type: 'attachment', file_id: f.file_id, name: f.name }); });
        addMessage('user', parts);
      }
      var ids = files.map(function (f) { return f.file_id; });
      if (!shown) { elInput.value = ''; attached = []; renderChips(); }
      setBusy(true);
      var bubble = null, acc = '';
      abortCtl = new AbortController();

      fetch(BASE + '/sessions/' + encodeURIComponent(s.session_id) + '/send', withCsrf({
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ text: text, file_ids: ids }), signal: abortCtl.signal
      })).then(function (resp) {
        if (!resp.ok || !resp.body) {
          return resp.json().catch(function () { return {}; }).then(function (j) { throw new Error(errText(j) || ('HTTP ' + resp.status)); });
        }
        var reader = resp.body.getReader(), dec = new TextDecoder('utf-8'), buf = '';
        function handle(ev) {
          if (ev.type === 'queued') {
            setStatus(ev.ahead > 0 ? 'Waiting in queue (' + ev.ahead + ' ahead)...' : (ev.ahead < 0 ? 'Preparing the video for the model (the first answer takes longer)...' : 'Waiting...'));
          } else if (ev.type === 'notice') {
            var nt = document.createElement('div');
            nt.className = 'ask-notice';
            nt.style.cssText = 'font-size:12px;opacity:.7;font-style:italic;margin:4px 0';
            nt.textContent = ev.text;
            elLog.appendChild(nt);
            elLog.scrollTop = elLog.scrollHeight;
          } else if (ev.type === 'started') {
            setStatus('');
            bubble = addMessage('assistant', []);
            bubble.classList.add('ask-typing');
          } else if (ev.type === 'delta') {
            if (!bubble) { bubble = addMessage('assistant', []); bubble.classList.add('ask-typing'); }
            acc += ev.text;
            bubble.textContent = '';
            renderText(bubble, acc, []);
            elLog.scrollTop = elLog.scrollHeight;
          } else if (ev.type === 'done') {
            if (bubble) {
              bubble.classList.remove('ask-typing');
              bubble.textContent = '';
              renderText(bubble, acc, ev.invalid_timecodes || []);
            }
          } else if (ev.type === 'error') {
            if (bubble) bubble.classList.remove('ask-typing');
            addError(ev.message || ev.code || 'error');
          }
        }
        function pump() {
          return reader.read().then(function (r) {
            if (r.done) return;
            buf += dec.decode(r.value, { stream: true });
            var nl;
            while ((nl = buf.indexOf('\n')) >= 0) {
              var line = buf.slice(0, nl).trim();
              buf = buf.slice(nl + 1);
              if (line) { try { handle(JSON.parse(line)); } catch (e) { /* ignore a broken line */ } }
            }
            return pump();
          });
        }
        return pump();
      }).catch(function (e) {
        if (e && e.name === 'AbortError') return;
        addError(String(e && e.message || e));
      }).then(function () {
        if (bubble) bubble.classList.remove('ask-typing');
        setBusy(false);
        abortCtl = null;
        setStatus('');
        elInput.focus();
        if (waiting.texts.length || waiting.ids.length) {
          var t = waiting.texts.join('\n\n'), fl = waiting.ids.map(function (id) { return { file_id: id, name: '' }; });
          waiting = { texts: [], ids: [] };
          Array.prototype.forEach.call(elLog.querySelectorAll('.ask-msg.user'), function (m) { m.style.opacity = ''; });
          doSend(t, fl, true);
        }
      });
    });
  }

  function uploadFile(file) {
    var go = session ? Promise.resolve(session) : newSession();
    return go.then(function (s) {
      if (!s) return;
      setStatus('Uploading ' + file.name + '...');
      var fd = new FormData();
      fd.append('file', file, file.name);
      return api('/sessions/' + encodeURIComponent(s.session_id) + '/files', { method: 'POST', body: fd }).then(function (j) {
        if (!j.ok) { setStatus(errText(j), true); return; }
        attached.push({ file_id: j.file.file_id, name: j.file.name });
        renderChips();
        setStatus('');
      });
    });
  }

  // ---------- init ----------
  function init() {
    api('/state?v=' + encodeURIComponent(VIDEO)).then(function (j) {
      if (!j.ok) { setStatus(errText(j), true); return; }
      setStatus('');
      IS_OWNER = !!j.is_owner;
      if (j.job && IS_OWNER) { beginJobUi(); pollJob(); }
      if (!j.description || !j.description.ready) {
        elNoDesc.hidden = false;
        elMain.hidden = true;
        elDemoWrap.hidden = !(IS_OWNER && j.can_describe);
        return;
      }
      elNoDesc.hidden = true;
      elMain.hidden = false;
      elRegen.hidden = EMBED || !(IS_OWNER && j.can_describe);

      var models = (j.models && j.models.models) || [];
      elModel.innerHTML = '';
      if (!EMBED && models.length > 1) {
        elModelWrap.hidden = false;
        models.forEach(function (m) {
          var o = document.createElement('option');
          o.value = m.id; o.textContent = m.title || m.id;
          if (m.is_default) o.selected = true;
          elModel.appendChild(o);
        });
      }
      var list = j.sessions || [];
      if (EMBED) {
        // one chat: continue the most recently created one (the list comes newest-used first, so sort by creation time)
        list = list.slice().sort(function (a, b) { return String(b.created_at || '').localeCompare(String(a.created_at || '')); });
      }
      fillSessions(list, list.length ? list[0].session_id : '');
      if (list.length) openSession(list[0].session_id);
    });
  }

  // ---------- description generation (owner) ----------
  var generating = false;
  function describe() {
    if (generating) return;
    generating = true;
    elDemoBtn.disabled = true; elRegen.disabled = true;
    setStatus('Building description...');
    // the server starts the work in the background (it may wait for the subtitles for hours) and answers at once;
    // the progress comes from the status, so the page can be closed or reloaded
    fetch(BASE + '/describe', withCsrf({
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ v: VIDEO })
    })).then(function (resp) {
      return resp.json().catch(function () { return {}; }).then(function (j) {
        if (!resp.ok || !j.ok) throw new Error(errText(j) || ('HTTP ' + resp.status));
      });
    }).then(function () {
      generating = false;
      beginJobUi();
      pollJob();
    }).catch(function (e) {
      generating = false; elDemoBtn.disabled = false; elRegen.disabled = false;
      setStatus(String(e && e.message || e), true);
    });
  }
  // ---------- the background job on the service: it goes on even if this page is closed ----------
  var pollTimer = null;
  function beginJobUi() {
    elDemoBtn.disabled = true; elRegen.disabled = true; elCancelJob.hidden = !IS_OWNER;
  }
  function endJobUi() {
    clearTimeout(pollTimer);
    elDemoBtn.disabled = false; elRegen.disabled = false; elCancelJob.hidden = true;
  }
  // Rough time left for the CURRENT stage: from how fast it moved since this page began to watch it
  // (every stage has its own speed, so there is no honest estimate for the whole job).
  var eta = { key: '', t0: 0, f0: 0 };
  function etaText(j) {
    var f = -1;
    if (j.total > 0) f = j.done / j.total;
    else if (j.percent >= 0) f = j.percent / 100;
    if (f < 0 || f >= 1) { eta.key = ''; return ''; }
    var key = String(j.stage || '');
    var now = Date.now();
    if (eta.key !== key || f < eta.f0) { eta = { key: key, t0: now, f0: f }; return ''; }
    var el = (now - eta.t0) / 1000;
    if (el < 45 || f - eta.f0 < 0.005) return '';
    var left = (1 - f) / ((f - eta.f0) / el);
    if (!isFinite(left) || left <= 0) return '';
    var txt = left < 90 ? 'less than 2 minutes' : left < 5400 ? Math.round(left / 60) + ' min' : (left / 3600).toFixed(1) + ' h';
    return ' Left for this step: about ' + txt + '.';
  }
  function jobText(j) {
    var tail = ' (you can leave this page, the work goes on)';
    var more = etaText(j);
    if (more) tail = more + tail;
    if (j.state === 'queued') return (j.queue_ahead > 0 ? 'Waiting in queue (' + j.queue_ahead + ' ahead)...' : 'Waiting for the start...') + tail;
    if (j.state === 'finalizing') return 'Saving the result...';
    var p = j.percent >= 0 ? ': ' + j.percent + '%' : '...';
    if (j.stage === 'captions') return (j.percent >= 0 ? 'Generating subtitles: ' + j.percent + '%' : (j.message === 'queued' ? 'Subtitles: waiting in queue...' : 'Generating subtitles...')) + ' The description starts after them' + tail;
    if (j.stage === 'download') return 'Downloading the video' + p + tail;
    if (j.stage === 'audio') return 'Analyzing the sound' + p + tail;
    if (j.stage === 'events') return 'Listening for laughter and other sounds: ' + j.done + ' / ' + j.total + tail;
    if (j.stage === 'emotion') return 'Listening to the voices: ' + j.done + ' / ' + j.total + tail;
    if (j.stage === 'vision') return 'Looking through the video: ' + j.done + ' / ' + j.total + tail;
    if (j.stage === 'frames') return 'Preparing the frames' + p + tail;
    if (j.stage === 'mechanics') return (j.message === 'measuring' ? 'Measuring the movement (a long video can take hours)...' : 'Tracking the body and face: ' + j.done + ' / ' + j.total) + tail;
    if (j.stage === 'windows') return 'Summarizing fragments: ' + j.done + ' / ' + j.total + tail;
    if (j.stage === 'summary') return 'Writing the overview...' + tail;
    if (j.stage === 'wait') return (j.message || 'Waiting') + tail;
    return 'Working...' + tail;
  }
  function pollJob() {
    clearTimeout(pollTimer);
    api('/describe/status?v=' + encodeURIComponent(VIDEO)).then(function (j) {
      if (!j.ok) { setStatus(errText(j), true); endJobUi(); return; }
      if (j.state === 'ready' || j.state === 'none') { endJobUi(); setStatus(''); resetUi(); init(); return; }
      if (j.state === 'failed') { endJobUi(); setStatus('The generation failed: ' + (j.error || 'unknown error'), true); return; }
      if (j.state === 'canceled') { endJobUi(); setStatus('The generation was canceled'); return; }
      setStatus(jobText(j));
      pollTimer = setTimeout(pollJob, 3000);
    }).catch(function () { pollTimer = setTimeout(pollJob, 6000); });
  }
  function resetUi() {
    session = null;
    Array.prototype.slice.call(elSessions.options).forEach(function (o) { elSessions.removeChild(o); });
  }
  elCancelJob.addEventListener('click', function () {
    if (!window.confirm('Cancel the generation?')) return;
    fetch(BASE + '/describe/cancel', withCsrf({
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ v: VIDEO })
    })).then(function () { pollJob(); });
  });
  elDemoBtn.addEventListener('click', describe);
  elRegen.addEventListener('click', function () {
    if (!busy && window.confirm('Generate the description again? Existing chats keep the old one, new chats will use the new one.')) describe();
  });
  elNew.addEventListener('click', function () { if (!busy) { session = null; openSession(''); newSession(); } });
  elSessions.addEventListener('change', function () { if (!busy) openSession(elSessions.value); });
  elDelete.addEventListener('click', function () {
    if (busy || !session || !window.confirm('Delete this chat with all its files?')) return;
    post('/sessions/' + encodeURIComponent(session.session_id) + '/delete').then(function (j) {
      if (!j.ok) { setStatus(errText(j), true); return; }
      var sid = session.session_id;
      Array.prototype.slice.call(elSessions.options).forEach(function (o) { if (o.value === sid) elSessions.removeChild(o); });
      session = null;
      openSession(elSessions.value || '');
    });
  });
  elSend.addEventListener('click', send);
  elStop.addEventListener('click', function () { if (abortCtl) abortCtl.abort(); });
  elInput.addEventListener('keydown', function (e) {
    if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) { e.preventDefault(); send(); }
  });
  elFile.addEventListener('change', function () {
    var f = elFile.files && elFile.files[0];
    elFile.value = '';
    if (f) uploadFile(f);
  });

  init();
})();
