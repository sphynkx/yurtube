/*
 * Compact toolbar of the WebVTT editor: markup around the selected text and the ellipsis character.
 * Select a word and press a button: it is put between the tags (the selection stays on the word, so tags can be nested).
 * Without a selection an empty pair is inserted and the caret is placed between the tags.
 * Ctrl+B / Ctrl+I / Ctrl+U do the same for bold / italic / underline.
 * The player renders: b i u s sub sup ruby rt a (and the speaker colours c.spkN).
 */
(function () {
  "use strict";
  var ta = document.getElementById("vtt-textarea");
  var bar = document.getElementById("vtt-toolbar");
  if (!ta || !bar) return;

  // label, title, before, after, caret ("in": between the tags; "rt": inside <rt>; "href": inside href="")
  var TAGS = [
    { l: "B", t: "Bold (Ctrl+B, in the Russian layout Ctrl+И: the same key)", o: "<b>", c: "</b>", css: "font-weight:bold" },
    { l: "I", t: "Italic (Ctrl+I, Ctrl+Ш)", o: "<i>", c: "</i>", css: "font-style:italic" },
    { l: "U", t: "Underline (Ctrl+U, Ctrl+Г)", o: "<u>", c: "</u>", css: "text-decoration:underline" },
    { l: "S", t: "Strikethrough", o: "<s>", c: "</s>", css: "text-decoration:line-through" },
    { l: "x\u2082", t: "Subscript", o: "<sub>", c: "</sub>" },
    { l: "x\u00B2", t: "Superscript", o: "<sup>", c: "</sup>" },
    { l: "link", t: "Link: <a href=\"\">text</a>", o: "<a href=\"", mid: "\">", c: "</a>", caret: "href" },
    { l: "ruby", t: "Ruby: <ruby>text<rt></rt></ruby> - a note above the text", o: "<ruby>", c: "<rt></rt></ruby>", caret: "rt" }
  ];

  function flash() {
    bar.style.background = "#fdd";
    setTimeout(function () { bar.style.background = ""; }, 350);
  }

  function put(text, a, b) {
    ta.focus();
    ta.setSelectionRange(a, b);
    var ok = false;
    try { ok = document.execCommand("insertText", false, text); } catch (e) {}
    if (!ok) {                         // keeps no undo history, but works everywhere
      ta.setRangeText(text, a, b, "end");
      ta.dispatchEvent(new Event("input", { bubbles: true }));
    }
  }

  function apply(tag) {
    var a = ta.selectionStart, b = ta.selectionEnd;
    var sel = ta.value.slice(a, b);
    if (sel.indexOf("-->") >= 0 || sel.indexOf("\n\n") >= 0) { flash(); return; }   // inside one cue only
    var open = tag.o + (tag.mid || "");
    put(open + sel + tag.c, a, b);
    var p;
    if (tag.caret === "href" && !sel) {
      p = a + tag.o.length;                                   // between the quotes of href=""
      ta.setSelectionRange(p, p);
    } else if (tag.caret === "href") {
      p = a + tag.o.length;
      ta.setSelectionRange(p, p);                             // the text is the link text: type the address
    } else if (tag.caret === "rt") {
      p = a + open.length + sel.length + "<rt>".length;       // inside <rt></rt>
      ta.setSelectionRange(p, p);
    } else {
      ta.setSelectionRange(a + open.length, a + open.length + sel.length);
    }
  }

  function ellipsis() {
    var a = ta.selectionStart, b = ta.selectionEnd;
    put("\u2026", a, b);
  }

  function btn(label, title, css, fn) {
    var el = document.createElement("button");
    el.type = "button";
    el.textContent = label;
    el.title = title;
    el.className = "vtt-tb-btn";
    if (css) el.style.cssText = css;
    el.addEventListener("mousedown", function (e) { e.preventDefault(); });   // the selection stays in the text
    el.addEventListener("click", function (e) { e.preventDefault(); fn(); });
    bar.appendChild(el);
    return el;
  }

  TAGS.forEach(function (tag) {
    btn(tag.l, tag.t, tag.css, function () { apply(tag); });
  });
  btn("\u2026", "Ellipsis character (U+2026): a pause INSIDE a sentence, no capital letter follows. "
    + "'..' and '...' end a sentence.", "", ellipsis);

  // symbols: inserted instead of the selection, the caret goes after them
  var SYMS = [
    ["\u2248", "Approximately equal"], ["\u2260", "Not equal"], ["\u0394", "Delta"], ["\u2030", "Per mille"],
    ["\u2219", "Bullet operator (multiplication dot)"], ["\u00D7", "Multiplication sign"], ["\u00F7", "Division sign"],
    ["\u00A9", "Copyright"], ["\u00B0", "Degree"], ["\u00B1", "Plus-minus"]
  ];
  SYMS.forEach(function (x, i) {
    var el = btn(x[0], x[1] + " (U+" + ("0000" + x[0].charCodeAt(0).toString(16).toUpperCase()).slice(-4) + ")", "",
      function () { put(x[0], ta.selectionStart, ta.selectionEnd); });
    if (i === 0) el.style.marginLeft = "8px";
  });

  var keys = { b: TAGS[0], i: TAGS[1], u: TAGS[2] };
  var codes = { KeyB: TAGS[0], KeyI: TAGS[1], KeyU: TAGS[2] };   // the key itself, whatever the layout is (Ctrl+И = Ctrl+B)
  ta.addEventListener("keydown", function (e) {
    if (!(e.ctrlKey || e.metaKey) || e.shiftKey || e.altKey) return;
    var tag = codes[e.code] || keys[(e.key || "").toLowerCase()];
    if (!tag) return;
    e.preventDefault();
    apply(tag);
  });
})();
