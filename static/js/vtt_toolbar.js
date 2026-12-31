/*
 * Compact toolbar of the WebVTT editor: markup around the selected text and the ellipsis character.
 * Select a word and press a button: it is put between the tags (the selection stays on the word, so tags can be nested).
 * Without a selection an empty pair is inserted and the caret is placed between the tags.
 * Buttons "Signs" and "αΩ" open tables of symbols to insert (Esc or a click outside closes the table).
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

  // symbols: inserted instead of the selection, the caret goes after them.
  // Two drop-down tables: "Signs" (mathematics, physics, typography) and the Greek letters.
  var SIGNS = [
    ["\u2248", "Approximately equal"], ["\u2260", "Not equal"], ["\u2261", "Identical"], ["\u2264", "Less or equal"],
    ["\u2265", "Greater or equal"], ["\u00B1", "Plus-minus"], ["\u2213", "Minus-plus"], ["\u00D7", "Multiplication sign"],
    ["\u00F7", "Division sign"], ["\u2219", "Bullet operator (multiplication dot)"],
    ["\u00B7", "Middle dot"], ["\u221E", "Infinity"], ["\u221A", "Square root"], ["\u221B", "Cube root"],
    ["\u221D", "Proportional to"], ["\u2211", "Sum"], ["\u220F", "Product"], ["\u222B", "Integral"],
    ["\u2202", "Partial differential"], ["\u2207", "Nabla"],
    ["\u2208", "Element of"], ["\u2209", "Not an element of"], ["\u2282", "Subset of"], ["\u2283", "Superset of"],
    ["\u222A", "Union"], ["\u2229", "Intersection"], ["\u2205", "Empty set"], ["\u2200", "For all"],
    ["\u2203", "There exists"], ["\u00AC", "Not"],
    ["\u2227", "Logical and"], ["\u2228", "Logical or"], ["\u2192", "Right arrow"], ["\u2190", "Left arrow"],
    ["\u2194", "Left-right arrow"], ["\u21D2", "Implies"], ["\u21D4", "Equivalent"], ["\u2191", "Up arrow"],
    ["\u2193", "Down arrow"], ["\u2220", "Angle"],
    ["\u22A5", "Perpendicular"], ["\u2225", "Parallel"], ["\u00B0", "Degree"], ["\u2032", "Prime (minutes, feet)"],
    ["\u2033", "Double prime (seconds, inches)"], ["\u2030", "Per mille"], ["\u2103", "Degree Celsius"],
    ["\u2109", "Degree Fahrenheit"], ["\u00C5", "Angstrom"], ["\u0127", "h-bar (Planck)"],
    ["\u210F", "Reduced Planck constant"], ["\u2113", "Script l (litre)"], ["\u2115", "Natural numbers"],
    ["\u2124", "Integers"], ["\u211A", "Rational numbers"], ["\u211D", "Real numbers"], ["\u2102", "Complex numbers"],
    ["\u00B9", "Superscript 1"], ["\u00B2", "Superscript 2"], ["\u00B3", "Superscript 3"], ["\u2074", "Superscript 4"],
    ["\u207F", "Superscript n"], ["\u2080", "Subscript 0"], ["\u2081", "Subscript 1"], ["\u2082", "Subscript 2"],
    ["\u2083", "Subscript 3"], ["\u2099", "Subscript n"],
    ["\u00BC", "One quarter"], ["\u00BD", "One half"], ["\u00BE", "Three quarters"], ["\u2153", "One third"],
    ["\u2154", "Two thirds"], ["\u2014", "Em dash"], ["\u2013", "En dash"], ["\u00AB", "Left guillemet"],
    ["\u00BB", "Right guillemet"], ["\u201E", "Low double quote"],
    ["\u201C", "Left double quote"], ["\u201D", "Right double quote"], ["\u00A9", "Copyright"], ["\u00AE", "Registered"],
    ["\u2122", "Trade mark"], ["\u2116", "Numero"], ["\u00A7", "Section"], ["\u00B6", "Paragraph"],
    ["\u2020", "Dagger"], ["\u266A", "Music note"]
  ];
  var GNAMES = ["alpha", "beta", "gamma", "delta", "epsilon", "zeta", "eta", "theta", "iota", "kappa", "lambda", "mu",
    "nu", "xi", "omicron", "pi", "rho", "", "sigma", "tau", "upsilon", "phi", "chi", "psi", "omega"];
  var GREEK = (function () {
    var g = [], c, n;
    for (c = 0x391; c <= 0x3A9; c++) {
      if (c === 0x3A2) continue;
      n = GNAMES[c - 0x391]; g.push([String.fromCharCode(c), "Greek capital " + n]);
    }
    for (c = 0x3B1; c <= 0x3C9; c++) {
      n = c === 0x3C2 ? "final sigma" : GNAMES[c - 0x3B1]; g.push([String.fromCharCode(c), "Greek small " + n]);
    }
    [["\u03D1", "Greek theta symbol"], ["\u03D5", "Greek phi symbol"], ["\u03F5", "Greek lunate epsilon"],
     ["\u03F0", "Greek kappa symbol"], ["\u03F1", "Greek rho symbol"], ["\u03D6", "Greek pi symbol"]].forEach(function (x) { g.push(x); });
    return g;
  })();

  function code(ch) { return "U+" + ("0000" + ch.charCodeAt(0).toString(16).toUpperCase()).slice(-4); }

  var openMenu = null;
  function closeMenu() {
    if (openMenu) { openMenu.pop.style.display = "none"; openMenu.btn.style.background = ""; openMenu = null; }
  }
  document.addEventListener("mousedown", function (e) {
    if (openMenu && !openMenu.pop.contains(e.target) && e.target !== openMenu.btn) closeMenu();
  });
  document.addEventListener("keydown", function (e) { if (e.key === "Escape") closeMenu(); });

  // a button with a table of symbols under it (the table stays open: several symbols in a row; Esc or a click outside closes it)
  function menu(label, title, items, cols, gap) {
    var pop = document.createElement("div");
    pop.style.cssText = "display:none; position:absolute; z-index:50; background:#fff; border:1px solid #999; border-radius:4px; "
      + "box-shadow:0 3px 10px rgba(0,0,0,.25); padding:4px; grid-template-columns:repeat(" + cols + ",28px); gap:1px;";
    items.forEach(function (x) {
      var cell = document.createElement("button");
      cell.type = "button";
      cell.textContent = x[0];
      cell.title = x[1] + " (" + code(x[0]) + ")";
      cell.style.cssText = "width:28px; height:28px; padding:0; font-size:16px; cursor:pointer; border:1px solid #ddd; "
        + "border-radius:3px; background:#f6f6f6; color:#222;";
      cell.addEventListener("mousedown", function (e) { e.preventDefault(); });
      cell.addEventListener("mouseenter", function () { cell.style.background = "#dfe8ff"; });
      cell.addEventListener("mouseleave", function () { cell.style.background = "#f6f6f6"; });
      cell.addEventListener("click", function (e) { e.preventDefault(); put(x[0], ta.selectionStart, ta.selectionEnd); });
      pop.appendChild(cell);
    });
    bar.appendChild(pop);
    var b = btn(label, title, gap ? "margin-left:8px" : "", function () {
      if (openMenu && openMenu.pop === pop) { closeMenu(); return; }
      closeMenu();
      pop.style.display = "grid";
      var left = b.offsetLeft;
      if (left + pop.offsetWidth > bar.clientWidth) left = Math.max(0, bar.clientWidth - pop.offsetWidth);
      pop.style.left = left + "px";
      pop.style.top = (b.offsetTop + b.offsetHeight + 2) + "px";
      b.style.background = "#dfe8ff";
      openMenu = { pop: pop, btn: b };
    });
    return b;
  }
  menu("Signs \u25BE", "Signs: mathematics, physics, typography (a table to pick from)", SIGNS, 10, true);
  menu("\u03B1\u03A9 \u25BE", "Greek letters, capital and small (a table to pick from)", GREEK, 12, false);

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
