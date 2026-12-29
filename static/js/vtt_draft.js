/*
 * Draft of the WebVTT editor: the text is kept in the browser (localStorage) while it is edited, so a power failure,
 * a crashed browser or a closed tab does not lose the work. At the next opening of the editor the draft is offered
 * ("Restore" / "Discard"); it is never put into the text by itself. Saving the text removes the draft.
 * A draft of a file that was changed on the server since (a normalization or correction job) is dropped as obsolete.
 */
(function () {
  "use strict";
  var ta = document.getElementById("vtt-textarea");
  var form = document.getElementById("vtt-form");
  if (!ta || !form) return;
  var relEl = form.querySelector("input[name=rel_vtt]");
  var KEY = "vtt_draft:" + (relEl ? relEl.value : location.pathname);
  var original = ta.value;

  function hash(s) {
    var h = 5381;
    for (var i = 0; i < s.length; i++) h = ((h << 5) + h + s.charCodeAt(i)) | 0;
    return String(h) + ":" + s.length;
  }
  var baseHash = hash(original);

  function load() { try { return JSON.parse(localStorage.getItem(KEY) || "null"); } catch (e) { return null; } }
  function drop() { try { localStorage.removeItem(KEY); } catch (e) {} }
  function hhmmss(d) {
    function z(n) { return (n < 10 ? "0" : "") + n; }
    return z(d.getHours()) + ":" + z(d.getMinutes()) + ":" + z(d.getSeconds());
  }

  var bar = document.getElementById("vtt-toolbar");
  var wrap = document.getElementById("vtt-editor-wrap");
  var mark = null;
  if (bar && wrap) {                                    // the status line is under the text, the toolbar stays one row
    mark = document.createElement("div");
    mark.style.cssText = "height:16px;font-size:11px;line-height:16px;color:#999;text-align:right;";
    mark.title = "The text is kept in this browser while you edit; after a failure it is offered at the next opening";
    wrap.parentNode.insertBefore(mark, wrap.nextSibling);
  }

  function store() {
    if (ta.value === original) {
      drop();
      if (mark) mark.textContent = "";
      return;
    }
    try {
      localStorage.setItem(KEY, JSON.stringify({ ts: Date.now(), base: baseHash, text: ta.value }));
      if (mark) mark.textContent = "draft " + hhmmss(new Date());
    } catch (e) {
      if (mark) mark.textContent = "draft not saved";
    }
  }

  // an offer to restore
  var d = load();
  if (d && typeof d.text === "string") {
    if (d.base !== baseHash || d.text === original) {
      drop();                                           // the file has changed since, or nothing differs
    } else if (bar) {
      var box = document.createElement("div");
      box.style.cssText = "margin-bottom:4px;padding:4px 8px;border:1px solid #e0c060;background:#fff8dc;font-size:12px;color:#444;";
      var when = new Date(d.ts || 0);
      box.appendChild(document.createTextNode("Unsaved text from " + when.toLocaleString() + " was found in this browser. "));
      var b1 = document.createElement("button");
      b1.type = "button";
      b1.textContent = "Restore";
      var b2 = document.createElement("button");
      b2.type = "button";
      b2.textContent = "Discard";
      b2.style.marginLeft = "6px";
      b1.onclick = function () {
        ta.focus();
        ta.setSelectionRange(0, ta.value.length);
        var ok = false;
        try { ok = document.execCommand("insertText", false, d.text); } catch (e) {}
        if (!ok || ta.value !== d.text) {
          ta.value = d.text;
          ta.dispatchEvent(new Event("input", { bubbles: true }));
        }
        ta.setSelectionRange(0, 0);
        ta.scrollTop = 0;
        box.remove();
        store();
      };
      b2.onclick = function () { drop(); box.remove(); };
      box.appendChild(b1);
      box.appendChild(b2);
      bar.parentNode.insertBefore(box, bar);
    }
  }

  var timer = null;
  ta.addEventListener("input", function () {
    if (timer) clearTimeout(timer);
    timer = setTimeout(store, 1500);
  });
  window.addEventListener("pagehide", store);
  document.addEventListener("visibilitychange", function () { if (document.hidden) store(); });
  setInterval(function () { if (ta.value !== original) store(); }, 20000);
  form.addEventListener("submit", drop);                // Save: the text is on the server now
})();
