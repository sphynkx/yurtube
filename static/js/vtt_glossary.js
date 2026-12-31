// "Correct terms" button of the WebVTT editor: sends the text of the editor (it is saved first), waits for the ytcms
// job (similar-sounding words -> terms of the glossary), reloads the page and shows the list of replacements.
(function () {
  function ready(fn) {
    if (document.readyState !== "loading") fn();
    else document.addEventListener("DOMContentLoaded", fn);
  }

  ready(function () {
    var btn = document.getElementById("btn-glossary");
    var ta = document.getElementById("vtt-textarea");
    var stEl = document.getElementById("glos-status");
    var repEl = document.getElementById("glos-report");
    var stopBtn = document.getElementById("btn-glos-stop");
    if (!btn || !ta || !stEl) return;

    var vid = btn.getAttribute("data-video-id");
    var rel = btn.getAttribute("data-rel-vtt");
    var base = "/manage/video/" + encodeURIComponent(vid) + "/vtt/glossary";
    var csrfInput = document.querySelector("#vtt-form input[name=csrf_token]");
    var timer = null;

    function mmss(t) {
      t = Math.max(0, Math.floor(t));
      var m = Math.floor(t / 60), s = t % 60;
      return (m < 10 ? "0" : "") + m + ":" + (s < 10 ? "0" : "") + s;
    }

    function showReport(rep) {
      if (!repEl || !rep) return;
      repEl.textContent = "";
      var head = document.createElement("div");
      var n = rep.changes_total || 0;
      var extra = (rep.case_fixes || 0) + (rep.space_fixes || 0) + (rep.sentence_fixes || 0) + ((rep.punct && rep.punct.marks) || 0);
      head.textContent = "Terms: " + n + " replacement(s)"
        + (rep.case_fixes ? ", " + rep.case_fixes + " letter case" : "")
        + (rep.space_fixes ? ", " + rep.space_fixes + " spaces before hyphen" : "")
        + (rep.subst_fixes ? ", " + rep.subst_fixes + " by the substitution rules" : "")
        + (rep.sentence_fixes ? ", " + rep.sentence_fixes + " capitals after a sentence end" : "")
        + (rep.punct && rep.punct.marks ? ", " + rep.punct.marks + " punctuation marks put in " + rep.punct.runs + " stretch(es)" : "")
        + (rep.punct && rep.punct.rejected ? " (" + rep.punct.rejected + " answers of the model refused: the words were changed)" : "")
        + (rep.rejected_by_model ? ", " + rep.rejected_by_model + " rejected by the model check" : "")
        + (rep.active_topics && rep.active_topics.length ? ". Topics in use: " + rep.active_topics.join(", ") : "")
        + (rep.lead_topic ? " (leading: " + rep.lead_topic + ")" : "")
        + (rep.terms === 0 ? ". The glossary of the server is empty" : "") + "."
        + (rep.topic_hits && Object.keys(rep.topic_hits).length
           ? " Hits of the topics: " + Object.keys(rep.topic_hits).map(function (k) { return k + " " + rep.topic_hits[k]; }).join(", ") + "." : "");
      repEl.appendChild(head);
      var list = rep.changes || [];
      for (var i = 0; i < list.length && i < 60; i++) {
        var c = list[i];
        var row = document.createElement("div");
        row.textContent = mmss(c.t) + "  " + c.from + "  \u2192  " + c.to
          + (c.kind === "space" ? "   (space)" : c.kind === "subst" ? "   (substitution rule)" : c.kind === "case" ? "   (case: " + c.term + ")"
             : "   (" + c.term + ", " + c.topic + ", " + c.score + ")");
        repEl.appendChild(row);
      }
      if (list.length > 60) {
        var more = document.createElement("div");
        more.textContent = "... and " + (list.length - 60) + " more";
        repEl.appendChild(more);
      }
      var rej = rep.rejected || [];
      if (rej.length) {
        var rh = document.createElement("div");
        rh.style.marginTop = "6px";
        rh.textContent = "Rejected by the model check (" + (rep.rejected_by_model || rej.length) + "):";
        repEl.appendChild(rh);
        for (var k = 0; k < rej.length && k < 40; k++) {
          var r = rej[k];
          var rr = document.createElement("div");
          rr.style.color = "#999";
          rr.textContent = mmss(r.t) + "  " + r.from + "  \u2192  " + r.to + "   (" + r.term + ", " + r.score + ")";
          repEl.appendChild(rr);
        }
      }
      if (n + extra > 0) {
        var tip = document.createElement("div");
        tip.style.marginTop = "4px";
        tip.textContent = "The text before the correction is kept as *.preglos.vtt. Translations made earlier keep the old words: translate again.";
        repEl.appendChild(tip);
      }
    }

    try {
      var saved = sessionStorage.getItem("vtt_glos_" + vid);
      if (saved) {
        sessionStorage.removeItem("vtt_glos_" + vid);
        showReport(JSON.parse(saved));
      }
    } catch (e) {}

    function showStop(on) { if (stopBtn) { stopBtn.style.display = on ? "" : "none"; stopBtn.disabled = false; } }

    function poll() {
      fetch(base + "/status", { credentials: "same-origin" })
        .then(function (r) { return r.json(); })
        .then(function (d) {
          if (!d || !d.active) { stEl.textContent = ""; btn.disabled = false; showStop(false); return; }
          if (d.state === "canceled") {
            stEl.style.color = "#555";
            stEl.textContent = "Stopped. The text you saved is kept as it is.";
            btn.disabled = false; showStop(false);
            return;
          }
          if (d.state === "done") {
            stEl.style.color = "#0a8a66";
            stEl.textContent = "Done, reloading...";
            try { sessionStorage.setItem("vtt_glos_" + vid, JSON.stringify(d.report || {})); } catch (e) {}
            setTimeout(function () { location.replace(location.pathname + location.search); }, 600);
            return;
          }
          if (d.state === "failed") {
            stEl.style.color = "#a00";
            stEl.textContent = "Failed: " + (d.message || "");
            btn.disabled = false; showStop(false);
            return;
          }
          showStop(d.state !== "canceling");
          stEl.style.color = "#0070cc";
          stEl.textContent = (d.state === "canceling" ? "Stopping" : "Correcting terms: " + d.state)
            + (d.percent >= 0 ? " (" + d.percent + "%)" : "");
          timer = setTimeout(poll, 2000);
        })
        .catch(function () { timer = setTimeout(poll, 4000); });
    }

    btn.addEventListener("click", function () {
      if (!confirm("Save the text and correct the terms by the glossary?\nThe version before the correction is kept as *.preglos.vtt.")) return;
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
            var err = (x.j && x.j.error) || x.st;
            stEl.style.color = "#a00";
            stEl.textContent = err === "already_running" ? "Already running"
              : err === "stale_text" ? "Not started: the file on the server is newer than this page. Copy your text, reload the page."
              : ("Failed: " + err);
            btn.disabled = false;
            if (err === "already_running") poll();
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

    if (stopBtn) {
      stopBtn.addEventListener("click", function () {
        if (!confirm("Stop the correction? The text that was saved before it started stays as it is.")) return;
        stopBtn.disabled = true;
        var fd = new FormData();
        if (csrfInput) fd.append("csrf_token", csrfInput.value);
        fetch(base + "/cancel", { method: "POST", body: fd, credentials: "same-origin" })
          .then(function (r) { return r.json(); })
          .then(function (d) {
            if (!d || !d.ok) {
              stEl.style.color = "#a00";
              stEl.textContent = "Stop failed: " + ((d && d.error) || "unknown");
              stopBtn.disabled = false;
              return;
            }
            if (d.state === "idle") { stEl.textContent = ""; btn.disabled = false; showStop(false); return; }
            if (timer) clearTimeout(timer);
            poll();
          })
          .catch(function (e) {
            stEl.style.color = "#a00";
            stEl.textContent = "Stop failed: " + e;
            stopBtn.disabled = false;
          });
      });
    }

    // a job started earlier (the page was reopened while it was running)
    fetch(base + "/status", { credentials: "same-origin" }).then(function (r) { return r.json(); }).then(function (d) {
      if (d && d.active && (d.state === "queued" || d.state === "running")) { btn.disabled = true; poll(); }
    }).catch(function () {});
  });
})();
