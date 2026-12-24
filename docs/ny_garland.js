/* Kanal 15 — New Year garland (decorative, no dependencies).
 * Active until 2027-01-14 00:00 MSK. Manual check: ?garland_test=1
 */
(function () {
  'use strict';

  var test = /[?&]garland_test=1(?:&|$)/.test(location.search);
  if (!test && new Date() >= new Date('2027-01-14T00:00:00+03:00')) return;

  var NS = 'http://www.w3.org/2000/svg';
  var BOX_ID = 'k15-garland';
  var STYLE_ID = 'k15-garland-style';
  var HEIGHT = 48;
  var TOP_Y = 7;
  var SAG = 21;
  var PER_ARC = 6;
  var COLORS = ['#e83b3b', '#f2b61d', '#1fb86b', '#2b86f6', '#9447f5'];
  var RHYTHMS = ['2.1s', '2.9s', '3.7s'];

  var CSS = ''
    + '#' + BOX_ID + '{position:fixed;top:0;left:0;width:100%;height:' + HEIGHT + 'px;pointer-events:none;z-index:9999;overflow:visible;}'
    + '#' + BOX_ID + ' svg{display:block;width:100%;height:' + HEIGHT + 'px;overflow:visible;}'
    + '#' + BOX_ID + ' .k15-bulb{opacity:.38;animation-name:k15-twinkle;animation-timing-function:ease-in-out;animation-iteration-count:infinite;}'
    + '@keyframes k15-twinkle{0%,100%{opacity:.38}50%{opacity:1}}'
    + '@media (prefers-reduced-motion: reduce){#' + BOX_ID + ' .k15-bulb{animation:none!important;opacity:1;}}';

  function el(tag, attrs) {
    var node = document.createElementNS(NS, tag);
    for (var k in attrs) {
      if (Object.prototype.hasOwnProperty.call(attrs, k)) node.setAttribute(k, attrs[k]);
    }
    return node;
  }

  function addStyle() {
    if (document.getElementById(STYLE_ID)) return;
    var st = document.createElement('style');
    st.id = STYLE_ID;
    st.appendChild(document.createTextNode(CSS));
    (document.head || document.documentElement).appendChild(st);
  }

  function getBox() {
    var box = document.getElementById(BOX_ID);
    if (box) return box;
    box = document.createElement('div');
    box.id = BOX_ID;
    box.setAttribute('aria-hidden', 'true');
    (document.body || document.documentElement).appendChild(box);
    return box;
  }

  function bezier(p0x, p0y, p1x, p1y, p2x, p2y, t) {
    var u = 1 - t;
    return {
      x: u * u * p0x + 2 * u * t * p1x + t * t * p2x,
      y: u * u * p0y + 2 * u * t * p1y + t * t * p2y
    };
  }

  function bulb(cx, cy, color, index) {
    var g = el('g', {
      'class': 'k15-bulb',
      'style': 'color:' + color + ';filter:drop-shadow(0 0 2.5px currentColor);'
        + 'animation-duration:' + RHYTHMS[index % RHYTHMS.length] + ';'
        + 'animation-delay:-' + (((index * 37) % 29) / 10).toFixed(1) + 's;'
    });
    g.appendChild(el('circle', { cx: cx, cy: cy + 6.4, r: 8.6, fill: color, opacity: '0.22' }));
    g.appendChild(el('circle', { cx: cx, cy: cy, r: 2.2, fill: '#232730' }));
    g.appendChild(el('ellipse', { cx: cx, cy: cy + 6.4, rx: 3.6, ry: 5.2, fill: color }));
    g.appendChild(el('ellipse', { cx: cx - 1.1, cy: cy + 4.9, rx: 1.1, ry: 1.7, fill: 'rgba(255,255,255,0.75)' }));
    return g;
  }

  function render() {
    var box = getBox();
    var W = Math.max(320, window.innerWidth || document.documentElement.clientWidth || 320);
    while (box.firstChild) box.removeChild(box.firstChild);

    var svg = el('svg', {
      viewBox: '0 0 ' + W + ' ' + HEIGHT,
      width: W,
      height: HEIGHT,
      focusable: 'false'
    });

    var arcs = Math.max(2, Math.round(W / 300));
    var span = W / arcs;

    for (var a = 0; a < arcs; a++) {
      var x0 = a * span;
      var x1 = x0 + span;
      var cx = (x0 + x1) / 2;
      var cy = TOP_Y + SAG * 2;

      svg.appendChild(el('path', {
        d: 'M ' + x0.toFixed(2) + ' ' + TOP_Y + ' Q ' + cx.toFixed(2) + ' ' + cy.toFixed(2)
          + ' ' + x1.toFixed(2) + ' ' + TOP_Y,
        stroke: 'rgba(36,40,48,0.72)',
        'stroke-width': '1.6',
        fill: 'none'
      }));

      for (var i = 0; i < PER_ARC; i++) {
        var t = (i + 0.5) / PER_ARC;
        var p = bezier(x0, TOP_Y, cx, cy, x1, TOP_Y, t);
        var index = a * PER_ARC + i;
        svg.appendChild(bulb(p.x, p.y, COLORS[index % COLORS.length], index));
      }
    }

    box.appendChild(svg);
  }

  var timer = null;
  function onResize() {
    if (timer) clearTimeout(timer);
    timer = setTimeout(render, 200);
  }

  function boot() {
    addStyle();
    render();
    window.addEventListener('resize', onResize, false);
  }

  if (document.body) {
    boot();
  } else {
    document.addEventListener('DOMContentLoaded', boot, false);
  }
})();
