// WebVTT editor sync with "Follow player time" toggle.
// Rules:
// - When Follow is ON: editor auto-scrolls and highlights active cue; clicking a cue seeks the player.
// - When Follow is OFF: editor does NOT follow player; player time changes do NOT move editor; clicking in editor does NOT control player.
// The player is rendered asynchronously (player.js builds <video> after fetching a template),
// so the <video> element is looked up lazily and events are bound as soon as it appears.

(function () {
  function ready(fn) {
    if (document.readyState !== "loading") fn();
    else document.addEventListener("DOMContentLoaded", fn);
  }

  ready(function () {
    function qs(id){ return document.getElementById(id); }

    var ta = qs("vtt-textarea");
    var wrap = qs("vtt-editor-wrap");
    var hi = qs("vtt-highlight");
    var playerWrap = qs("editor-player-wrap");
    var followChk = qs("vtt-follow-chk");

    if (!ta || !wrap || !hi || !playerWrap || !followChk) return;

    var followMode = !!followChk.checked;
    var playChk = qs("vtt-play-chk");

    // "Play after jump" is remembered between visits
    try {
      var saved = localStorage.getItem("vtt_play_after_jump");
      if (playChk && saved !== null) playChk.checked = (saved === "1");
    } catch (e) {}
    if (playChk) {
      playChk.addEventListener("change", function () {
        try { localStorage.setItem("vtt_play_after_jump", playChk.checked ? "1" : "0"); } catch (e) {}
      });
    }

    // line height detection
    var lh = parseFloat(getComputedStyle(ta).lineHeight || "0");
    if (!lh || isNaN(lh)) lh = 18;

    function parseTimeToSeconds(s) {
      try {
        var parts = String(s).trim().split(":");
        var h = 0, m = 0, sec = 0;
        if (parts.length === 3) {
          h = parseInt(parts[0], 10) || 0;
          m = parseInt(parts[1], 10) || 0;
          sec = parseFloat(parts[2]) || 0;
        } else if (parts.length === 2) {
          m = parseInt(parts[0], 10) || 0;
          sec = parseFloat(parts[1]) || 0;
        } else {
          sec = parseFloat(parts[0]) || 0;
        }
        return h * 3600 + m * 60 + sec;
      } catch (e) { return 0; }
    }

    function findCueRanges(text) {
      var lines = text.split(/\r?\n/);
      var ranges = [];
      for (var i = 0; i < lines.length; i++) {
        var L = lines[i];
        if (L.indexOf("-->") !== -1) {
          var seg = L.split("-->");
          var startStr = seg[0].trim().split(" ")[0];
          var endStr = seg[1].trim().split(" ")[0];
          var start = parseTimeToSeconds(startStr);
          var end = parseTimeToSeconds(endStr);
          var j = i + 1;
          while (j < lines.length && lines[j].trim() !== "") j++;
          ranges.push({ start: start, end: end, lineStartIdx: i, lineEndIdx: j - 1 });
        }
      }
      return { lines: lines, ranges: ranges };
    }

    // After a seek the player often stops a few ms BEFORE the requested time; with neighbouring cues
    // (end of one == start of the next) that selects the previous cue. Look slightly ahead.
    var SEEK_EPS = 0.12;

    function nearestCueIndex(ranges, t) {
      t = t + SEEK_EPS;
      var best = -1, bestDist = 1e9;
      for (var k = 0; k < ranges.length; k++) {
        var r = ranges[k];
        var dist = 0;
        if (t < r.start) dist = r.start - t;
        else if (t > r.end) dist = t - r.end;
        else dist = 0;
        if (dist < bestDist) { bestDist = dist; best = k; }
      }
      return best;
    }

    // Wrapped lines: one VTT line can take several rows in the textarea, so positions cannot be computed as
    // "line number * line height". The real top/height of every line is measured with a hidden mirror element
    // that wraps the text exactly like the textarea does.
    var mirror = document.createElement("div");
    mirror.setAttribute("aria-hidden", "true");
    document.body.appendChild(mirror);
    var lineTops = [], lineHs = [];
    var metricsW = -1, metricsDirty = true;

    function measureLines() {
      var cs = getComputedStyle(ta);
      mirror.style.cssText =
        "position:absolute;left:-99999px;top:0;visibility:hidden;box-sizing:border-box;" +
        "white-space:pre-wrap;overflow-wrap:break-word;word-wrap:break-word;border:0;margin:0;" +
        "width:" + ta.clientWidth + "px;" +
        "padding:" + cs.paddingTop + " " + cs.paddingRight + " 0 " + cs.paddingLeft + ";" +
        "font-family:" + cs.fontFamily + ";font-size:" + cs.fontSize + ";font-weight:" + cs.fontWeight + ";" +
        "letter-spacing:" + cs.letterSpacing + ";line-height:" + cs.lineHeight + ";tab-size:" + cs.tabSize + ";";
      var lines = ta.value.split(/\r?\n/);
      var frag = document.createDocumentFragment();
      for (var i = 0; i < lines.length; i++) {
        var d = document.createElement("div");
        d.textContent = lines[i] === "" ? "\u200b" : lines[i];
        frag.appendChild(d);
      }
      mirror.textContent = "";
      mirror.appendChild(frag);
      lineTops = new Array(lines.length);
      lineHs = new Array(lines.length);
      var kids = mirror.children;
      for (var k = 0; k < kids.length; k++) {
        lineTops[k] = kids[k].offsetTop;
        lineHs[k] = kids[k].offsetHeight || lh;
      }
      metricsW = ta.clientWidth;
      metricsDirty = false;
    }

    function ensureMetrics() {
      // the width changes with window size and when the vertical scrollbar appears
      if (metricsDirty || metricsW !== ta.clientWidth) measureLines();
    }

    function lineTop(i) { return lineTops[Math.min(Math.max(0, i), lineTops.length - 1)] || 0; }
    function lineBottom(i) {
      var j = Math.min(Math.max(0, i), lineTops.length - 1);
      return (lineTops[j] || 0) + (lineHs[j] || lh);
    }

    function isCueVisible(r) {
      ensureMetrics();
      var vt = ta.scrollTop || 0;
      return lineTop(r.lineStartIdx) >= vt && lineBottom(r.lineEndIdx) <= vt + ta.clientHeight;
    }

    function caretPosForLine(text, lineIdx) {
      var pos = 0, count = 0;
      while (count < lineIdx && pos < text.length) {
        var p = text.indexOf("\n", pos);
        if (p === -1) break;
        pos = p + 1;
        count++;
      }
      return pos;
    }

    function scrollToLine(lineIdx) {
      ensureMetrics();
      ta.scrollTop = Math.max(0, Math.round(lineTop(lineIdx) - lh));
    }

    function updateHighlight(lineStart, lineEnd) {
      ensureMetrics();
      var vt = ta.scrollTop || 0;
      var top = lineTop(lineStart) - vt;
      var bottom = lineBottom(lineEnd) - vt;
      var viewH = ta.clientHeight;
      if (bottom <= 0 || top >= viewH) {
        hi.style.opacity = "0";
        return;
      }
      top = Math.max(0, top);
      bottom = Math.min(viewH, bottom);
      hi.style.transform = "translateY(" + Math.round(top) + "px)";
      hi.style.height = Math.max(lh, Math.round(bottom - top)) + "px";
      hi.style.opacity = "1";
    }

    var parsed = findCueRanges(ta.value);
    var lastIdx = -1;

    // Time sources (the <video> appears later: player.js builds it asynchronously)
    var nativeVideo = null;
    var bridgeLastTime = 0;
    var BRIDGE_TAG = "yrp-time";

    function getVideo() {
      if (nativeVideo && playerWrap.contains(nativeVideo)) return nativeVideo;
      var v = playerWrap.querySelector("video");
      if (v && v !== nativeVideo) {
        nativeVideo = v;
        bindVideo(v);
      }
      return nativeVideo;
    }

    function bindVideo(v) {
      ["timeupdate", "seeking", "seeked", "loadeddata", "play", "pause"].forEach(function (ev) {
        v.addEventListener(ev, function () {
          // a jump of the player (seek) must move the text even when the user scrolled recently
          if (ev === "seeking" || ev === "seeked") userHoldUntil = 0;
          syncEditorToPlayer(false);
        });
      });
    }

    function getCurrentTime() {
      var v = getVideo();
      if (v && !isNaN(v.currentTime)) return v.currentTime || 0;
      try {
        if (window.player && typeof window.player.currentTime === "function") {
          var ct = window.player.currentTime();
          if (typeof ct === "number") return ct || 0;
        }
      } catch (e) {}
      return bridgeLastTime || 0;
    }

    // After the user scrolls the text by hand, do not pull it back for a few seconds
    var userHoldUntil = 0;
    var lastTime = -1;
    var lastScrolledIdx = -1;
    // The cue the user has just clicked stays selected while the player settles after the seek
    var pin = null; // {idx, start, until}
    function holdUser() { userHoldUntil = Date.now() + 4000; }

    function syncEditorToPlayer(forceScroll) {
      // If follow is OFF and we didn't explicitly request to force scroll (user action), do nothing at all.
      if (!followMode && !forceScroll) return;

      var t = getCurrentTime();
      var jumped = Math.abs(t - lastTime) > 1.0;
      lastTime = t;

      var idx = nearestCueIndex(parsed.ranges, t);
      if (pin) {
        if (Date.now() < pin.until && Math.abs(t - pin.start) < 2.5 && parsed.ranges[pin.idx]) {
          idx = pin.idx;
          jumped = false;
        } else {
          pin = null;
        }
      }
      if (idx === -1) return;

      var r = parsed.ranges[idx];

      var held = Date.now() < userHoldUntil && !jumped && !forceScroll;
      var changed = (idx !== lastScrolledIdx) || jumped || forceScroll;
      if (changed && !held) {
        if (!isCueVisible(r) || jumped || forceScroll) {
          scrollToLine(r.lineStartIdx);
        }
        lastScrolledIdx = idx;
      }
      updateHighlight(r.lineStartIdx, r.lineEndIdx);
      lastIdx = idx;
    }

    // Checkbox control — update internal flag
    followChk.addEventListener("change", function () {
      followMode = !!followChk.checked;
      // When turning OFF, leave current highlight but stop any automatic sync
      if (!followMode) return;
      // When turning ON, resync immediately
      syncEditorToPlayer(true);
    });

    // Custom player events (if a global player object exists)
    try {
      if (window.player && typeof window.player.on === "function") {
        ["timeupdate", "seeked", "loadeddata", "play", "pause"].forEach(function (ev) {
          window.player.on(ev, function () { syncEditorToPlayer(false); });
        });
      }
    } catch (e) {}

    // PostMessage bridge
    window.addEventListener("message", function (ev) {
      try {
        var data = ev && ev.data;
        if (!data) return;
        if (typeof data === "string") {
          try { data = JSON.parse(data); } catch (_) {}
        }
        if (data && (data.type === BRIDGE_TAG || data.event === BRIDGE_TAG)) {
          var ct = data.currentTime;
          if (typeof ct === "number") {
            bridgeLastTime = ct;
            syncEditorToPlayer(false); // ignored when followMode=false
          }
        }
      } catch (e) {}
    });

    // Polling fallback — respect followMode; ignored when followMode=false
    var pollTimer = setInterval(function () { getVideo(); syncEditorToPlayer(false); }, 200);

    // Manual scrolling: do not fight the user
    ta.addEventListener("wheel", holdUser, { passive: true });
    ta.addEventListener("touchmove", holdUser, { passive: true });
    ta.addEventListener("keydown", holdUser);
    ta.addEventListener("mousedown", function (ev) {
      // click on the scrollbar area
      if (ev.offsetX > ta.clientWidth) holdUser();
    });

    // User scroll: keep highlight consistent
    ta.addEventListener("scroll", function () {
      if (lastIdx >= 0 && parsed.ranges[lastIdx]) {
        var r = parsed.ranges[lastIdx];
        updateHighlight(r.lineStartIdx, r.lineEndIdx);
      }
    });

    window.addEventListener("resize", function () {
      lh = parseFloat(getComputedStyle(ta).lineHeight || "0") || lh;
      metricsDirty = true;
      if (lastIdx >= 0 && parsed.ranges[lastIdx]) {
        var r = parsed.ranges[lastIdx];
        updateHighlight(r.lineStartIdx, r.lineEndIdx);
      }
    });

    // Re-parse on edit
    ta.addEventListener("input", function () {
      parsed = findCueRanges(ta.value);
      metricsDirty = true;
      lastIdx = -1;
      lastScrolledIdx = -1;
      holdUser();
      // Do not force scroll on typing; if followMode=true, highlight will update in next tick
      syncEditorToPlayer(false);
    });

    // Click in editor — only control player when followMode=true
    ta.addEventListener("click", function () {
      var text = ta.value;
      var pos = ta.selectionStart || 0;
      var lineIdx = 0, i = 0;
      while (true) {
        var p = text.indexOf("\n", i);
        if (p === -1 || p >= pos) break;
        lineIdx++;
        i = p + 1;
      }
      var lines = parsed.lines;
      if (lines[lineIdx] && lines[lineIdx].indexOf("-->") !== -1) {
        var seg = lines[lineIdx].split("-->");
        var startStr = seg[0].trim().split(" ")[0];
        var start = parseTimeToSeconds(startStr);

        var clickedIdx = -1;
        for (var q0 = 0; q0 < parsed.ranges.length; q0++) {
          if (parsed.ranges[q0].lineStartIdx === lineIdx) { clickedIdx = q0; break; }
        }

        if (followMode) {
          if (clickedIdx >= 0) pin = { idx: clickedIdx, start: start, until: Date.now() + 1500 };
          var wantPlay = playChk ? !!playChk.checked : false;
          var vv = getVideo();
          if (vv) {
            try {
              vv.currentTime = start + 0.01;
              if (wantPlay) {
                var pr = vv.play();
                if (pr && typeof pr.catch === "function") pr.catch(function () {});
              } else {
                vv.pause();
              }
            } catch (e) {}
          }
          try {
            if (window.player && typeof window.player.currentTime === "function") {
              window.player.currentTime(start);
            }
          } catch (e) {}
        }

        // Keep viewport around the clicked cue; force scroll only if followMode=true
        var caretPos = caretPosForLine(text, lineIdx);
        try { ta.setSelectionRange(caretPos, caretPos); } catch (e) {}
        if (followMode) {
          // the clicked cue is already on screen: do not scroll the text under the user's hands
          lastTime = start;
          if (clickedIdx >= 0) lastScrolledIdx = clickedIdx;
          syncEditorToPlayer(false);
        } else {
          // Just highlight clicked cue without moving player
          var r = null;
          for (var q = 0; q < parsed.ranges.length; q++) {
            if (parsed.ranges[q].lineStartIdx === lineIdx) { r = parsed.ranges[q]; break; }
          }
          if (r) updateHighlight(r.lineStartIdx, r.lineEndIdx);
        }
      }
    });

    // Initial sync — if followMode=true, sync; else do nothing
    setTimeout(function () {
      if (followMode) syncEditorToPlayer(true);
    }, 250);

    // the textarea can be resized by the user (resize handle) or by the layout
    try {
      if (window.ResizeObserver) {
        new ResizeObserver(function () { metricsDirty = true; }).observe(ta);
      }
    } catch (e) {}

    // Cleanup
    window.addEventListener("beforeunload", function () {
      try { clearInterval(pollTimer); } catch (e) {}
      try { mirror.remove(); } catch (e) {}
    });
  });
})();