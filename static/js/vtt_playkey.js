// WebVTT editor: a lone press of Ctrl (pressed and released without any other key or mouse button in between)
// toggles play / pause of the player, so the hand does not have to leave the keyboard.
// Ctrl+C, Ctrl+Z, Ctrl+click and the like do not count: they cancel the "lone press".
(function () {
  "use strict";

  var KEY = "yt_vtt_ctrl_toggle";
  var wrap = document.getElementById("editor-player-wrap");
  var chk = document.getElementById("vtt-ctrl-chk");
  if (!wrap) return;

  function enabled() {
    return !chk || chk.checked;
  }

  if (chk) {
    try {
      var saved = localStorage.getItem(KEY);
      if (saved === "0") chk.checked = false;
    } catch (e) {}
    chk.addEventListener("change", function () {
      try { localStorage.setItem(KEY, chk.checked ? "1" : "0"); } catch (e) {}
    });
  }

  function getVideo() {
    return wrap.querySelector("video");
  }

  function toggle() {
    var v = getVideo();
    if (!v) return;
    if (v.paused) {
      var p = v.play();
      if (p && typeof p.catch === "function") p.catch(function () {});
    } else {
      v.pause();
    }
  }

  var armed = false;

  function isCtrl(e) {
    return e.key === "Control" || e.code === "ControlLeft" || e.code === "ControlRight";
  }

  window.addEventListener("keydown", function (e) {
    if (isCtrl(e)) {
      // e.repeat: holding Ctrl must not re-arm; AltGr (Ctrl+Alt on Windows) is not a lone Ctrl
      if (!e.repeat) armed = !e.altKey && !e.shiftKey && !e.metaKey;
    } else {
      armed = false;
    }
  }, true);

  window.addEventListener("mousedown", function () { armed = false; }, true);
  window.addEventListener("wheel", function () { armed = false; }, { capture: true, passive: true });
  window.addEventListener("blur", function () { armed = false; });

  window.addEventListener("keyup", function (e) {
    if (!isCtrl(e)) return;
    var fire = armed;
    armed = false;
    if (fire && enabled()) toggle();
  }, true);
})();
