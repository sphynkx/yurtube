// "Normalize" button of the WebVTT editor: sends the text of the editor (it is saved first), waits for the
// ytcms job and reloads the page with the result.
(function () {
  function ready(fn) {
    if (document.readyState !== "loading") fn();
    else document.addEventListener("DOMContentLoaded", fn);
  }

  ready(function () {
    var btn = document.getElementById("btn-normalize");
    var ta = document.getElementById("vtt-textarea");
    var stEl = document.getElementById("norm-status");
    var repEl = document.getElementById("norm-report");
    if (!btn || !ta || !stEl) return;

    var vid = btn.getAttribute("data-video-id");
    var rel = btn.getAttribute("data-rel-vtt");
    var base = "/manage/video/" + encodeURIComponent(vid) + "/vtt/normalize";
    var csrfInput = document.querySelector("#vtt-form input[name=csrf_token]");

    function mmss(t) {
      t = Math.max(0, Math.floor(t));
      var m = Math.floor(t / 60), s = t % 60;
      return (m < 10 ? "0" : "") + m + ":" + (s < 10 ? "0" : "") + s;
    }

    function showReport(rep) {
      if (!repEl || !rep) return;
      var html = "";
      if (rep.cues_in !== undefined) {
        html += "Normalized: " + rep.cues_in + " &rarr; " + rep.cues_out + " cues"
          + " (+ " + (rep.plus || 0) + ", &minus; " + (rep.minus || 0) + ", overlong " + (rep.soft || 0)
          + ", split " + (rep.split || 0) + ", merged " + (rep.merged || 0) + ").";
      }
      var w = rep.warnings || [];
      if (w.length) {
        html += "<br>Check these places (" + (rep.warnings_total || w.length) + "):";
        for (var i = 0; i < w.length && i < 10; i++) {
          var span = document.createElement("span");
          span.textContent = mmss(w[i].t) + " " + w[i].msg;
          html += "<br>" + span.innerHTML;
        }
      }
      repEl.innerHTML = html;
    }

    // result of the previous run (the page was reloaded after it)
    try {
      var saved = sessionStorage.getItem("vtt_norm_" + vid);
      if (saved) {
        sessionStorage.removeItem("vtt_norm_" + vid);
        showReport(JSON.parse(saved));
      }
    } catch (e) {}

    var cancelBtn = document.getElementById("btn-norm-cancel");
    var timer = null;
    function showCancel(on) { if (cancelBtn) { cancelBtn.style.display = on ? "" : "none"; cancelBtn.disabled = false; } }
    function poll() {
      fetch(base + "/status", { credentials: "same-origin" })
        .then(function (r) { return r.json(); })
        .then(function (d) {
          if (!d || !d.active) { stEl.textContent = ""; btn.disabled = false; showCancel(false); return; }
          if (d.state === "canceled") {
            stEl.style.color = "#555";
            stEl.textContent = "Canceled. The text you saved is kept as it is.";
            btn.disabled = false;
            showCancel(false);
            return;
          }
          if (d.state === "done") {
            stEl.style.color = "#0a8a66";
            stEl.textContent = "Done, reloading...";
            try { sessionStorage.setItem("vtt_norm_" + vid, JSON.stringify(d.report || {})); } catch (e) {}
            setTimeout(function () { location.replace(location.pathname + location.search); }, 600);
            return;
          }
          if (d.state === "failed") {
            stEl.style.color = "#a00";
            stEl.textContent = "Failed: " + (d.message || "");
            btn.disabled = false;
            showCancel(false);
            return;
          }
          showCancel(d.state !== "canceling");
          stEl.style.color = "#0070cc";
          stEl.textContent = (d.state === "canceling" ? "Canceling" : "Normalizing: " + d.state) + (d.percent >= 0 ? " (" + d.percent + "%)" : "");
          timer = setTimeout(poll, 2000);
        })
        .catch(function () { timer = setTimeout(poll, 4000); });
    }

    btn.addEventListener("click", function () {
      if (!confirm("Save the text and normalize the captions?\nThe version before normalization is kept as *.prenorm.vtt.")) return;
      btn.disabled = true;
      stEl.style.color = "#555";
      stEl.textContent = "Starting...";
      var fd = new FormData();
      fd.append("rel_vtt", rel);
      fd.append("content", ta.value);
      var baseEl = document.querySelector("#vtt-form input[name=base]");
      if (baseEl) fd.append("base", baseEl.value);
      if (csrfInput) fd.append("csrf_token", csrfInput.value);
      fetch(base, { method: "POST", body: fd, credentials: "same-origin" })
        .then(function (r) { return r.json().then(function (j) { return { st: r.status, j: j }; }); })
        .then(function (x) {
          if (!x.j || !x.j.ok) {
            stEl.style.color = "#a00";
            stEl.textContent = x.j && x.j.error === "already_running" ? "Already running"
              : x.j && x.j.error === "stale_text" ? "Not started: the file on the server is newer than this page. Copy your text, reload the page."
              : ("Failed: " + ((x.j && x.j.error) || x.st));
            btn.disabled = false;
            if (x.j && x.j.error === "already_running") poll();
            return;
          }
          poll();
        })
        .catch(function (e) {
          stEl.style.color = "#a00";
          stEl.textContent = "Failed: " + e;
          btn.disabled = false;
        });
    });

    if (cancelBtn) {
      cancelBtn.addEventListener("click", function () {
        if (!confirm("Cancel the normalization? The text that was saved before it started stays as it is.")) return;
        cancelBtn.disabled = true;
        var fd = new FormData();
        if (csrfInput) fd.append("csrf_token", csrfInput.value);
        fetch(base + "/cancel", { method: "POST", body: fd, credentials: "same-origin" })
          .then(function (r) { return r.json(); })
          .then(function (d) {
            if (!d || !d.ok) {
              stEl.style.color = "#a00";
              stEl.textContent = "Cancel failed: " + ((d && d.error) || "unknown");
              cancelBtn.disabled = false;
              return;
            }
            if (d.state === "idle") { stEl.textContent = ""; btn.disabled = false; showCancel(false); return; }
            if (timer) clearTimeout(timer);
            poll();
          })
          .catch(function (e) {
            stEl.style.color = "#a00";
            stEl.textContent = "Cancel failed: " + e;
            cancelBtn.disabled = false;
          });
      });
    }

    // a job started earlier (page was reopened while it was running)
    fetch(base + "/status", { credentials: "same-origin" }).then(function (r) { return r.json(); }).then(function (d) {
      if (d && d.active && (d.state === "queued" || d.state === "running")) { btn.disabled = true; poll(); }
    }).catch(function () {});
  });
})();
