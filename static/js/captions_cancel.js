// "Cancel" buttons of the Media tools page: for captions generation (#btn-cancel-captions, next to #captions-status)
// and for speaker colouring (#btn-cancel-diarize, next to #diarize-status). A button is shown only while the status
// text says the job is queued / running (the status scripts of the page write that text), so there is no extra polling.
(function () {
  function post(videoId, kind, csrf) {
    var fd = new FormData();
    fd.append("video_id", videoId);
    fd.append("kind", kind);
    if (csrf) fd.append("csrf_token", csrf);
    return fetch("/internal/ytcms/captions/cancel", { method: "POST", body: fd, credentials: "same-origin" })
      .then(function (r) { return r.json().catch(function () { return { ok: false, error: "http " + r.status }; }); });
  }

  function wire(btnId, statusId, kind, activeRe) {
    var btn = document.getElementById(btnId);
    var st = document.getElementById(statusId);
    if (!btn || !st) return;
    var vid = st.getAttribute("data-video-id");
    var form = btn.closest("form");
    var csrfEl = form ? form.querySelector("input[name=csrf_token]") : null;
    var busy = false;

    function refresh() {
      var on = activeRe.test(st.textContent || "");
      btn.style.display = (on && !busy) ? "" : "none";
    }
    new MutationObserver(refresh).observe(st, { childList: true, characterData: true, subtree: true });
    refresh();

    btn.addEventListener("click", function () {
      if (!confirm("Cancel the job? A job that is already running stops within a few seconds; nothing is written.")) return;
      busy = true;
      btn.style.display = "none";
      st.style.color = "#555";
      st.textContent = "Canceling...";
      post(vid, kind, csrfEl ? csrfEl.value : "").then(function (d) {
        if (!d || !d.ok) {
          busy = false;
          st.style.color = "#a00";
          st.textContent = "Cancel failed: " + ((d && d.error) || "unknown");
          return;
        }
        // the status scripts take over: they show "canceled" as soon as the server confirms it
        setTimeout(function () { busy = false; refresh(); }, 15000);
      }).catch(function (e) {
        busy = false;
        st.style.color = "#a00";
        st.textContent = "Cancel failed: " + e;
      });
    });
  }

  function init() {
    wire("btn-cancel-captions", "captions-status", "captions", /queued|processing/i);
    wire("btn-cancel-diarize", "diarize-status", "label", /Speaker colours: (queued|running|unknown)/i);
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();
