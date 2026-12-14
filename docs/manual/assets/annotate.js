/* HERD manual: annotation + canvas-edge engine.
   Measures the LIVE DOM so marks, pins and arrows stay locked to
   elements regardless of viewport size or font reflow.

   Annotations (declare on any element inside a .shot-stage):
     data-anno="1"                 number to show
     data-anno-shape="rect|ellipse|bracket"  mark shape (default rect, a ring);
                                   bracket: a thin line along one edge of a large
                                   block, `pad` out from it, the pin on its middle
     data-anno-pad="8"             px between the element and its ring or bracket, and
                                   the box a pin is placed out from (default 7; 14 for
                                   a bracket, so its pin clears the element)
     data-anno-pin="tr|tl|br|bl|t|b|l|r"  where the pin sits (default tr); for a
                                   bracket, the edge it sits on (t, b, l, r; a corner
                                   uses its left or right letter)
     data-anno-arrow               (presence) draw arrow pin to element (not on a bracket)
     data-anno-noring              (presence) a plain pin, no ring

   Every pin and mark is one colour, the manual's --anno; there is no colour option.
   The geometry constants below are the ones scripts/manual_shots.py checks a real
   screenshot's pins against (PIN_RADIUS, PIN_HALO, PIN_OFFSET, DEFAULT_PAD,
   BRACKET_PAD, BRACKET_ARM there).

   Pins and legends: a figure's legend is the <ol class="legend"> right after the
   <figure> (the rule tests/unit/test_manual_figure_legends.py enforces), and pin N
   explains legend item N. A pin whose item exists and is pictured is a link to that
   item, named "Pin N: <lead>, go to its legend item", where <lead> is the item's
   first bold text (its text up to the first colon or full stop when it has none),
   without trailing punctuation. Hovering or focusing a pin, hovering its legend item,
   or focusing inside the item from the keyboard highlights the pin, its mark and the
   item and dims the figure's other marks (focus that a mouse press puts inside an
   item does not, so clicking or selecting its text leaves the figure as it was);
   following a pin scrolls to the item and focuses it; each pictured item gets a
   button over its number that scrolls to the pin and focuses it. A pin with no item,
   or a figure with no legend, is drawn but not linked.

   Keyboard: a stage's pins sit in one <div class="anno-pins" role="toolbar">, named
   "Pins: <the caption's first bold text, without trailing punctuation>" (or "Figure
   pins" when the figure's .shotcap has no bold text), so each figure's group has its
   own name, in pin-number order whatever the order of the annotated
   elements, and are ONE tab stop (a roving tabindex: the current pin has tabindex 0,
   the others -1). Right or Down moves to the next pin, Left or Up to the previous
   one, wrapping at either end; Home and End go to the first and last. A legend's
   buttons are one tab stop the same way. Following a pin makes its item's button the
   legend's stop, so Tab from the item reaches it, and the button makes its pin the
   figure's stop. Any key press drops a mouse hover's highlight, so keyboard focus
   wins over a resting mouse.

   Canvas edges (inside a .hd-canvas):
     <script type="application/json" class="hd-edges">
       [{ "from":"#a", "to":"#b", "layer":"l2", "status":"ok" }]
     </script>
   layer: l1|l2|l3 ; status: ok|nopath|none (overrides color red when nopath)
*/
(function () {
  var ANNO = "#dc2626"; // the fallback for var(--anno), set in manual.css
  var LAYER = { l1: "#9ca3af", l2: "#3b82f6", l3: "#22c55e" };
  var PIN_R = 11, PIN_HALO = 2, PIN_OFF = 17, PAD = 7, ARM = 6;
  // a bracket's default pad: its pin, white ring included, stays 1 px clear of the element
  var BRACKET_PAD = PIN_R + PIN_HALO + 1;
  var SMALL = 560, PIN_R_SMALL = 9;

  function svgEl(tag, attrs) {
    var e = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (var k in attrs) e.setAttribute(k, attrs[k]);
    return e;
  }

  function rel(target, host) {
    var t = target.getBoundingClientRect(), h = host.getBoundingClientRect();
    return { x: t.left - h.left, y: t.top - h.top, w: t.width, h: t.height,
             cx: t.left - h.left + t.width / 2, cy: t.top - h.top + t.height / 2 };
  }

  function reducedMotion() {
    return !!(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches);
  }

  // ---------- canvas edges ----------
  function drawEdges(canvas) {
    var cfgNode = canvas.querySelector("script.hd-edges");
    if (!cfgNode) return;
    var edges;
    try { edges = JSON.parse(cfgNode.textContent); } catch (e) { return; }
    var old = canvas.querySelector("svg.hd-edge-layer");
    if (old) old.remove();
    var W = canvas.clientWidth, H = canvas.clientHeight;
    var svg = svgEl("svg", { class: "hd-edge-layer", width: W, height: H,
      viewBox: "0 0 " + W + " " + H });
    svg.style.cssText = "position:absolute;inset:0;pointer-events:none;z-index:1;";

    edges.forEach(function (ed) {
      var a = canvas.querySelector(ed.from), b = canvas.querySelector(ed.to);
      if (!a || !b) return;
      var ra = rel(a, canvas), rb = rel(b, canvas);
      // choose anchor sides by dominant axis
      var dx = rb.cx - ra.cx, dy = rb.cy - ra.cy, p1, p2, c1, c2;
      if (Math.abs(dx) >= Math.abs(dy)) {
        var s = dx >= 0 ? 1 : -1;
        p1 = { x: ra.cx + s * ra.w / 2, y: ra.cy };
        p2 = { x: rb.cx - s * rb.w / 2, y: rb.cy };
        var mx = (p1.x + p2.x) / 2; c1 = { x: mx, y: p1.y }; c2 = { x: mx, y: p2.y };
      } else {
        var sv = dy >= 0 ? 1 : -1;
        p1 = { x: ra.cx, y: ra.cy + sv * ra.h / 2 };
        p2 = { x: rb.cx, y: rb.cy - sv * rb.h / 2 };
        var my = (p1.y + p2.y) / 2; c1 = { x: p1.x, y: my }; c2 = { x: p2.x, y: my };
      }
      var color = ed.status === "nopath" ? "#ef4444" : (LAYER[ed.layer] || "#9ca3af");
      var dash = ed.layer === "l1" ? "7 4" : (ed.layer === "l3" ? "3 4" : (ed.status === "nopath" ? "7 5" : null));
      var d = "M" + p1.x + "," + p1.y + " C" + c1.x + "," + c1.y + " " + c2.x + "," + c2.y + " " + p2.x + "," + p2.y;
      var path = svgEl("path", { d: d, fill: "none", stroke: color, "stroke-width": ed.status === "nopath" ? 2.5 : 2 });
      if (dash) path.setAttribute("stroke-dasharray", dash);
      if (ed.status === "nopath") path.setAttribute("opacity", "0.95");
      svg.appendChild(path);
    });
    canvas.insertBefore(svg, canvas.firstChild);
  }

  // ---------- annotations: geometry ----------
  // b: the padded box {x0, y0, x1, y1}. A plain or ringed pin sits PIN_OFF out from it
  // on its side (both ways for a corner); (ax, ay) is where an arrow points.
  function pinPos(b, side) {
    var cx = (b.x0 + b.x1) / 2, cy = (b.y0 + b.y1) / 2, o = PIN_OFF;
    switch (side) {
      case "tl": return { x: b.x0 - o, y: b.y0 - o, ax: b.x0, ay: b.y0 };
      case "bl": return { x: b.x0 - o, y: b.y1 + o, ax: b.x0, ay: b.y1 };
      case "br": return { x: b.x1 + o, y: b.y1 + o, ax: b.x1, ay: b.y1 };
      case "t":  return { x: cx, y: b.y0 - o, ax: cx, ay: b.y0 };
      case "b":  return { x: cx, y: b.y1 + o, ax: cx, ay: b.y1 };
      case "l":  return { x: b.x0 - o, y: cy, ax: b.x0, ay: cy };
      case "r":  return { x: b.x1 + o, y: cy, ax: b.x1, ay: cy };
      default:   return { x: b.x1 + o, y: b.y0 - o, ax: b.x1, ay: b.y0 };
    }
  }

  // A bracket: a line `pad` out from one edge of the element r, as long as that edge (so
  // brackets on stacked blocks never touch), with an ARM back toward the element at each
  // end: arm, corner, corner, arm. Its pin is the middle of the line.
  function bracketOf(r, pad, side) {
    var edge = side.length === 2 ? side.charAt(1) : side;
    var x0 = r.x, y0 = r.y, x1 = r.x + r.w, y1 = r.y + r.h, cx = r.cx, cy = r.cy, v;
    if (edge === "l") { v = x0 - pad; return { pts: [[v + ARM, y0], [v, y0], [v, y1], [v + ARM, y1]], x: v, y: cy }; }
    if (edge === "t") { v = y0 - pad; return { pts: [[x0, v + ARM], [x0, v], [x1, v], [x1, v + ARM]], x: cx, y: v }; }
    if (edge === "b") { v = y1 + pad; return { pts: [[x0, v - ARM], [x0, v], [x1, v], [x1, v - ARM]], x: cx, y: v }; }
    v = x1 + pad;
    return { pts: [[v - ARM, y0], [v, y0], [v, y1], [v - ARM, y1]], x: v, y: cy };
  }

  // ---------- annotations: legend links ----------
  function legendOf(figure) {
    var next = figure && figure.nextElementSibling;
    return next && next.tagName === "OL" && next.classList.contains("legend") ? next : null;
  }

  function itemFor(figure, n) {
    var legend = legendOf(figure);
    if (!legend || !/^[1-9][0-9]*$/.test(n)) return null;
    var items = [];
    for (var i = 0; i < legend.children.length; i++)
      if (legend.children[i].tagName === "LI") items.push(legend.children[i]);
    var li = items[Number(n) - 1];
    return li && !li.hasAttribute("data-not-pictured") ? li : null;
  }

  function leadOf(li) {
    var b = li.querySelector("b, strong");
    var text = (b ? b.textContent : li.textContent).replace(/\s+/g, " ").trim();
    if (!b) text = text.split(/[:.]/)[0];
    return text.replace(/[.:;,]+$/, "").trim();
  }

  var figureCount = 0;
  function idFor(li, figure, n) {
    if (li.id) return li.id;
    if (!figure.hasAttribute("data-anno-figure")) figure.setAttribute("data-anno-figure", String(++figureCount));
    var base = "legend-" + figure.getAttribute("data-anno-figure") + "-" + n, id = base, k = 2;
    while (document.getElementById(id)) id = base + "-" + k++;
    li.id = id;
    return id;
  }

  function scrollTo(el) {
    if (el.scrollIntoView) el.scrollIntoView({ block: "center", behavior: reducedMotion() ? "auto" : "smooth" });
  }

  // One state per figure: the number the mouse is over and the number that holds focus.
  // Hover wins while it lasts, so the mouse can preview while focus stays put.
  function stateOf(figure) {
    if (!figure._anno) figure._anno = { hover: null, focus: null };
    return figure._anno;
  }

  function render(figure) {
    var st = stateOf(figure), active = st.hover !== null ? st.hover : st.focus;
    figure.classList.toggle("anno-dim", active !== null);
    figure.querySelectorAll(".anno-pin, .anno-mark").forEach(function (node) {
      node.classList.toggle("is-active", node.getAttribute("data-anno-n") === active);
    });
    var legend = legendOf(figure);
    if (!legend) return;
    for (var i = 0; i < legend.children.length; i++) {
      var li = legend.children[i];
      li.classList.toggle("is-active", li.getAttribute("data-anno-n") === active && active !== null);
    }
  }

  function track(node, figure, n) {
    node.addEventListener("mouseenter", function () { stateOf(figure).hover = n; render(figure); });
    node.addEventListener("mouseleave", function () {
      var st = stateOf(figure);
      if (st.hover === n) { st.hover = null; render(figure); }
    });
    // A mouse press inside a legend item (on its text, a link, its button) may move focus
    // there; that focus does not hold the highlight, which hover already shows.
    if (node.tagName === "LI") {
      node.addEventListener("mousedown", function () {
        node._annoPress = true;
        setTimeout(function () { node._annoPress = false; }, 0);
      });
    }
    node.addEventListener("focusin", function () {
      if (node._annoPress) return;
      stateOf(figure).focus = n;
      render(figure);
    });
    node.addEventListener("focusout", function () {
      var st = stateOf(figure);
      if (st.focus === n) { st.focus = null; render(figure); }
    });
  }

  // ---------- annotations: one tab stop per group (roving tabindex) ----------
  var ROVE_KEYS = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1, Home: "first", End: "last" };

  function setStop(list, el) {
    list.forEach(function (x) { x.setAttribute("tabindex", x === el ? "0" : "-1"); });
  }

  // `members()` lists the group in order; focus on a member makes it the group's stop.
  function rove(node, members) {
    node.addEventListener("focus", function () { setStop(members(), node); });
    node.addEventListener("keydown", function (ev) {
      var k = ROVE_KEYS[ev.key];
      if (!k || ev.altKey || ev.ctrlKey || ev.metaKey || ev.shiftKey) return;
      var list = members(), i = list.indexOf(node);
      if (i < 0) return;
      var j = k === "first" ? 0 : k === "last" ? list.length - 1 : (i + k + list.length) % list.length;
      ev.preventDefault();
      list[j].focus();
    });
  }

  // Keep exactly one member of the group at tabindex 0: the current one, else the first.
  function keepStop(list) {
    var cur = null;
    list.forEach(function (x) { if (!cur && x.getAttribute("tabindex") === "0") cur = x; });
    setStop(list, cur || list[0]);
  }

  function chipsOf(legend) {
    return legend ? [].slice.call(legend.querySelectorAll("button.anno-chip")) : [];
  }

  function linkItem(li, figure, n, pin) {
    if (li._annoPin) { li._annoPin = pin; return; }
    li._annoPin = pin;
    li.setAttribute("data-anno-n", n);
    var chip = document.createElement("button");
    chip.type = "button";
    chip.className = "anno-chip";
    chip.setAttribute("aria-label", "Show pin " + n + ", " + leadOf(li) + ", in the figure");
    chip.addEventListener("click", function () {
      var target = li._annoPin;
      if (!target) return;
      scrollTo(target);
      target.focus({ preventScroll: true });
    });
    li.insertBefore(chip, li.firstChild);
    li._annoChip = chip;
    var legend = legendOf(figure);
    rove(chip, function () { return chipsOf(legend); });
    // The item is focusable only while a pin has sent focus to it, so a click on its text
    // never focuses it.
    li.addEventListener("blur", function () {
      if (li._annoTabindex) { li.removeAttribute("tabindex"); li._annoTabindex = false; }
    });
    track(li, figure, n);
  }

  function followPin(li, figure) {
    if (!li.hasAttribute("tabindex")) { li.setAttribute("tabindex", "-1"); li._annoTabindex = true; }
    if (li._annoChip) setStop(chipsOf(legendOf(figure)), li._annoChip);
    scrollTo(li);
    li.focus({ preventScroll: true });
  }

  function pinsOf(group) {
    return [].slice.call(group.querySelectorAll("a.anno-pin"));
  }

  function makePin(el, stage, group) {
    var n = el.getAttribute("data-anno");
    var figure = stage.closest("figure");
    var li = figure ? itemFor(figure, n) : null;
    var pin;
    if (li) {
      pin = document.createElement("a");
      // The id is page text: encode it so the link is a fragment whatever it holds.
      pin.href = "#" + encodeURIComponent(idFor(li, figure, n));
      pin.setAttribute("aria-label", "Pin " + n + ": " + leadOf(li) + ", go to its legend item");
      pin.addEventListener("click", function (ev) {
        ev.preventDefault();
        followPin(li, figure);
      });
      rove(pin, function () { return pinsOf(group); });
      track(pin, figure, n);
      linkItem(li, figure, n, pin);
    } else {
      pin = document.createElement("span");
      pin.setAttribute("aria-hidden", "true");
    }
    pin.className = "anno-pin";
    pin.setAttribute("data-anno-n", n);
    pin.textContent = n;
    el._annoPin = pin;
    return pin;
  }

  // ---------- annotations: drawing ----------
  function annotate(stage) {
    var old = stage.querySelector("svg.anno-layer");
    if (old) old.remove();

    // Pins in pin-number order, whatever the order of the annotated elements, so the
    // reading order and the arrow keys go 1, 2, 3.
    var marks = [].slice.call(stage.querySelectorAll("[data-anno]"));
    var num = function (el) {
      var v = Number(el.getAttribute("data-anno"));
      return isNaN(v) ? 1e9 : v;
    };
    marks.sort(function (a, b) { return num(a) - num(b); });
    var group = stage._annoPins;
    if (!group || group.parentNode !== stage) {
      group = document.createElement("div");
      group.className = "anno-pins";
      stage._annoPins = group;
    }
    var keep = [];
    var W = stage.clientWidth, H = stage.clientHeight;
    // a stage narrower than SMALL px (a phone) gets 18 px pins (manual.css .anno-small)
    var small = W > 0 && W < SMALL;
    stage.classList.toggle("anno-small", small);
    var svg = svgEl("svg", { class: "anno-layer", width: W, height: H, viewBox: "0 0 " + W + " " + H,
      "aria-hidden": "true" });
    svg.style.cssText = "position:absolute;inset:0;pointer-events:none;z-index:20;overflow:visible;";

    marks.forEach(function (el) {
      var n = el.getAttribute("data-anno");
      var shape = el.getAttribute("data-anno-shape") || "rect";
      var defPad = shape === "bracket" ? BRACKET_PAD : PAD;
      var pad = parseFloat(el.getAttribute("data-anno-pad") || String(defPad));
      if (isNaN(pad)) pad = defPad;
      var side = el.getAttribute("data-anno-pin") || "tr";
      var r = rel(el, stage);
      var b = { x0: r.x - pad, y0: r.y - pad, x1: r.x + r.w + pad, y1: r.y + r.h + pad };
      var g = svgEl("g", { class: "anno-mark", "data-anno-n": n });
      var pp;

      if (shape === "bracket") {
        var br = bracketOf(r, pad, side);
        g.appendChild(svgEl("polyline", {
          class: "anno-bracket", points: br.pts.map(function (p) { return p[0] + "," + p[1]; }).join(" "),
          fill: "none", stroke: ANNO, "stroke-width": 2, "stroke-linecap": "round", "stroke-linejoin": "round"
        }));
        pp = { x: br.x, y: br.y };
      } else {
        if (!el.hasAttribute("data-anno-noring")) {
          if (shape === "ellipse") {
            g.appendChild(svgEl("ellipse", {
              class: "anno-ring", cx: r.cx, cy: r.cy, rx: r.w / 2 + pad + 4, ry: r.h / 2 + pad,
              fill: "none", stroke: ANNO, "stroke-width": 2
            }));
          } else {
            var rad = Math.min(12, r.h / 2 + pad);
            g.appendChild(svgEl("rect", {
              class: "anno-ring", x: b.x0, y: b.y0, width: b.x1 - b.x0, height: b.y1 - b.y0,
              rx: rad, ry: rad, fill: "none", stroke: ANNO, "stroke-width": 2
            }));
          }
        }
        pp = pinPos(b, side);
      }
      // keep the pin, its white ring included, inside the stage
      var edge = (small ? PIN_R_SMALL : PIN_R) + PIN_HALO;
      pp.x = Math.max(edge, Math.min(W - edge, pp.x));
      pp.y = Math.max(edge, Math.min(H - edge, pp.y));

      if (shape !== "bracket" && el.hasAttribute("data-anno-arrow")) {
        g.appendChild(svgEl("path", {
          class: "anno-arrow", d: "M" + pp.x + "," + pp.y + " L" + pp.ax + "," + pp.ay,
          stroke: ANNO, "stroke-width": 2, fill: "none"
        }));
        var ang = Math.atan2(pp.ay - pp.y, pp.ax - pp.x), ah = 8;
        var p = pp.ax + "," + pp.ay
          + " " + (pp.ax - ah * Math.cos(ang - 0.5)) + "," + (pp.ay - ah * Math.sin(ang - 0.5))
          + " " + (pp.ax - ah * Math.cos(ang + 0.5)) + "," + (pp.ay - ah * Math.sin(ang + 0.5));
        g.appendChild(svgEl("polygon", { class: "anno-arrow", points: p, fill: ANNO }));
      }
      svg.appendChild(g);

      // a pin is made once and moved on every redraw, so focus on it survives a redraw
      var pin = el._annoPin && el._annoPin.parentNode === group ? el._annoPin : makePin(el, stage, group);
      pin.style.left = pp.x + "px";
      pin.style.top = pp.y + "px";
      keep.push(pin);
    });

    stage.querySelectorAll(".anno-pin").forEach(function (p) {
      if (keep.indexOf(p) < 0) p.remove();
    });
    // Put the pins in order; a pin already in its place is not moved, so it keeps focus.
    keep.forEach(function (pin, i) {
      if (group.children[i] !== pin) group.insertBefore(pin, group.children[i] || null);
    });
    var linked = pinsOf(group);
    if (linked.length) {
      group.setAttribute("role", "toolbar");
      var fig = stage.closest("figure");
      var cap = fig && fig.querySelector(".shotcap b, .shotcap strong");
      var capText = cap ? cap.textContent.replace(/\s+/g, " ").trim().replace(/[.:;,]+$/, "") : "";
      group.setAttribute("aria-label", capText ? "Pins: " + capText : "Figure pins");
      group.removeAttribute("aria-hidden");
      keepStop(linked);
    } else {
      group.removeAttribute("role");
      group.removeAttribute("aria-label");
      group.setAttribute("aria-hidden", "true");
    }
    if (marks.length) {
      stage.insertBefore(svg, stage.firstChild);
      if (group.parentNode !== stage) stage.appendChild(group);
    } else if (group.parentNode === stage) {
      group.remove();
    }
    var figure = stage.closest("figure");
    if (figure) {
      var chips = chipsOf(legendOf(figure));
      if (chips.length) keepStop(chips);
      render(figure);
    }
  }

  function redrawAll() {
    document.querySelectorAll(".hd-canvas").forEach(drawEdges);
    document.querySelectorAll(".shot-stage").forEach(annotate);
  }

  var t;
  function schedule() { clearTimeout(t); t = setTimeout(redrawAll, 60); }

  if (document.readyState === "loading")
    document.addEventListener("DOMContentLoaded", redrawAll);
  else redrawAll();
  window.addEventListener("load", redrawAll);
  window.addEventListener("resize", schedule);
  if (document.fonts && document.fonts.ready) document.fonts.ready.then(redrawAll);
  // observe each stage/canvas for size changes (collapsibles, image load)
  if (window.ResizeObserver) {
    var ro = new ResizeObserver(schedule);
    document.querySelectorAll(".shot-stage, .hd-canvas").forEach(function (n) { ro.observe(n); });
  }
  // A key press hands the highlight back to keyboard focus: a mouse resting on a pin or
  // an item would otherwise keep its own pair lit while focus moves elsewhere.
  document.addEventListener("keydown", function () {
    document.querySelectorAll("figure").forEach(function (figure) {
      if (figure._anno && figure._anno.hover !== null) { figure._anno.hover = null; render(figure); }
    });
  }, true);
  // expose for manual re-trigger (e.g. when an <details> opens)
  window.HERDannotate = redrawAll;
  document.addEventListener("toggle", function (e) {
    if (e.target && e.target.tagName === "DETAILS") schedule();
  }, true);
})();
