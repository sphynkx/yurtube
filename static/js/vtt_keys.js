// WebVTT editor: keys that keep the hands on the keyboard.
//   Ctrl+Up / Ctrl+Down     scroll the text of the editor (3 lines), the caret stays where it is
//   Ctrl+Left / Ctrl+Right  the player back / forward (5 seconds)
//   double click on a word  selects the word only, without the space after it
// Ctrl+Shift+arrows (select by words) and the other keys are not touched. The keys work in any layout (they are arrows).
(function () {
  "use strict";

  var LINES = 3;          // lines for one press of Ctrl+Up / Ctrl+Down
  var SEEK = 5;           // seconds for one press of Ctrl+Left / Ctrl+Right

  var ta = document.getElementById("vtt-textarea");
  var wrap = document.getElementById("editor-player-wrap");
  if (!ta) return;

  function lineHeight() {
    var lh = parseFloat(window.getComputedStyle(ta).lineHeight);
    return isFinite(lh) && lh > 0 ? lh : 20;
  }

  function seek(delta) {
    var v = wrap ? wrap.querySelector("video") : null;
    if (v && !isNaN(v.currentTime)) {
      var t = v.currentTime + delta;
      var max = isFinite(v.duration) && v.duration > 0 ? v.duration : Infinity;
      v.currentTime = Math.max(0, Math.min(max, t));
      return;
    }
    try {
      if (window.player && typeof window.player.currentTime === "function") {
        window.player.currentTime(Math.max(0, window.player.currentTime() + delta));
      }
    } catch (e) {}
  }

  ta.addEventListener("keydown", function (e) {
    if (!(e.ctrlKey || e.metaKey) || e.shiftKey || e.altKey) return;
    if (e.key === "ArrowUp" || e.key === "ArrowDown") {
      e.preventDefault();
      ta.scrollTop += (e.key === "ArrowUp" ? -1 : 1) * LINES * lineHeight();
    } else if (e.key === "ArrowLeft" || e.key === "ArrowRight") {
      e.preventDefault();
      seek(e.key === "ArrowLeft" ? -SEEK : SEEK);
    }
  });

  // a double click selects a word together with the space after it (Windows): leave the word only
  ta.addEventListener("dblclick", function () {
    var s = ta.selectionStart, e = ta.selectionEnd, v = ta.value;
    var n = e;
    while (n > s && /\s/.test(v.charAt(n - 1))) n--;
    if (n !== e && n > s) ta.setSelectionRange(s, n, ta.selectionDirection || "none");
  });
})();
