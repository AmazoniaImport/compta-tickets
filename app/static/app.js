/* ---------- Thème clair / sombre ---------- */
(function () {
  const KEY = "theme";
  window.setTheme = function (t) {
    if (t === "auto") { localStorage.removeItem(KEY); document.documentElement.removeAttribute("data-theme"); }
    else { localStorage.setItem(KEY, t); document.documentElement.setAttribute("data-theme", t); }
    document.querySelectorAll("[data-theme-btn]").forEach(b => b.classList.toggle("on", b.dataset.themeBtn === t));
    const dark = t === "dark" || (t === "auto" && matchMedia("(prefers-color-scheme: dark)").matches);
    document.querySelector('meta[name="theme-color"]')?.setAttribute("content", dark ? "#191919" : "#ffffff");
    window.dispatchEvent(new Event("themechange"));
  };
  window.addEventListener("DOMContentLoaded", () => setTheme(localStorage.getItem(KEY) || "auto"));
  window.toggleTheme = function () {
    const cur = document.documentElement.getAttribute("data-theme")
      || (matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light");
    setTheme(cur === "dark" ? "light" : "dark");
  };
})();

/* ---------- PWA ---------- */
if ("serviceWorker" in navigator) {
  window.addEventListener("load", () => navigator.serviceWorker.register("/sw.js").catch(() => {}));
}
let deferredInstall = null;
window.addEventListener("beforeinstallprompt", e => {
  e.preventDefault(); deferredInstall = e;
  document.querySelectorAll("[data-install]").forEach(b => b.hidden = false);
});
window.installApp = async function () {
  if (deferredInstall) { deferredInstall.prompt(); await deferredInstall.userChoice; deferredInstall = null; }
};

/* ---------- Relève : indicateur ---------- */
window.pollSync = function () {
  const btn = document.querySelector("[data-sync]");
  if (!btn) return;
  fetch("/api/statut").then(r => r.json()).then(s => {
    btn.classList.toggle("syncing", s.syncing);
    if (s.syncing) setTimeout(pollSync, 3000);
    else if (btn.dataset.wasSyncing) location.reload();
    if (s.syncing) btn.dataset.wasSyncing = "1";
  }).catch(() => {});
};
window.addEventListener("DOMContentLoaded", pollSync);

/* ---------- Graphiques SVG (sans dépendance) ---------- */
const NS = "http://www.w3.org/2000/svg";
const fmtEur = (v, d = 0) => (v < 0 ? "−" : "") + Math.abs(v).toLocaleString("fr-FR", { minimumFractionDigits: d, maximumFractionDigits: d }) + " €";
const fmtShort = v => Math.abs(v) >= 1000 ? (v / 1000).toLocaleString("fr-FR", { maximumFractionDigits: 1 }) + " k€" : fmtEur(v);
const MOIS = ["janv.", "févr.", "mars", "avr.", "mai", "juin", "juil.", "août", "sept.", "oct.", "nov.", "déc."];
const monthLabel = (m, long) => { const [y, mm] = m.split("-"); return MOIS[+mm - 1] + (long ? " " + y : ""); };
function el(tag, attrs, parent) {
  const e = document.createElementNS(NS, tag);
  for (const k in attrs) e.setAttribute(k, attrs[k]);
  if (parent) parent.appendChild(e);
  return e;
}
function niceMax(v) {
  if (v <= 0) return 100;
  const p = Math.pow(10, Math.floor(Math.log10(v))), n = v / p;
  return (n <= 1 ? 1 : n <= 2 ? 2 : n <= 2.5 ? 2.5 : n <= 5 ? 5 : 10) * p;
}
function niceMin(v) { return v >= 0 ? 0 : -niceMax(-v); }
const cssVar = n => getComputedStyle(document.documentElement).getPropertyValue(n).trim();

/** Barres groupées (1 à 3 séries). series: [{name, var, values}] */
function barChart(root, labels, series, height = 260) {
  const draw = () => {
    root.querySelectorAll("svg,.tip").forEach(n => n.remove());
    const W = root.clientWidth || 600, H = height, padL = 52, padR = 8, padT = 10, padB = 26;
    const all = series.flatMap(s => s.values);
    const max = niceMax(Math.max(0, ...all)), min = niceMin(Math.min(0, ...all));
    const y = v => padT + (H - padT - padB) * (1 - (v - min) / (max - min));
    const svg = el("svg", { viewBox: `0 0 ${W} ${H}`, height: H, role: "img" }, root);
    for (let i = 0; i <= 4; i++) {
      const v = min + (max - min) * i / 4, yy = y(v);
      el("line", { x1: padL, x2: W - padR, y1: yy, y2: yy, class: v === 0 ? "grid-line zero" : "grid-line" }, svg);
      el("text", { x: padL - 8, y: yy + 4, "text-anchor": "end", class: "axis-label" }, svg).textContent = fmtShort(v);
    }
    const n = labels.length, band = (W - padL - padR) / n;
    const gap = 2, groupW = Math.min(band * 0.72, 22 * series.length + gap * (series.length - 1));
    const barW = (groupW - gap * (series.length - 1)) / series.length;
    const step = Math.ceil(n / Math.max(1, Math.floor((W - padL) / 52)));
    const tip = document.createElement("div"); tip.className = "tip"; root.appendChild(tip);
    const hover = el("rect", { class: "hover-band", y: padT, height: H - padT - padB, width: band, opacity: 0 }, svg);
    labels.forEach((lab, i) => {
      const x0 = padL + band * i + (band - groupW) / 2;
      series.forEach((s, j) => {
        const v = s.values[i] || 0; if (!v) return;
        const x = x0 + j * (barW + gap), y1 = y(Math.max(v, 0)), y0 = y(Math.min(v, 0)), h = Math.max(1, y0 - y1), r = Math.min(4, barW / 2, h);
        const top = v >= 0;
        const d = top
          ? `M${x},${y0} V${y1 + r} Q${x},${y1} ${x + r},${y1} H${x + barW - r} Q${x + barW},${y1} ${x + barW},${y1 + r} V${y0} Z`
          : `M${x},${y1} V${y0 - r} Q${x},${y0} ${x + r},${y0} H${x + barW - r} Q${x + barW},${y0} ${x + barW},${y0 - r} V${y1} Z`;
        el("path", { d, fill: cssVar(s.var) }, svg);
      });
      if (i % step === 0) el("text", { x: padL + band * i + band / 2, y: H - 8, "text-anchor": "middle", class: "axis-label" }, svg).textContent = monthLabel(lab, n <= 3);
      const hit = el("rect", { x: padL + band * i, y: padT, width: band, height: H - padT - padB, class: "hit" }, svg);
      const show = () => {
        hover.setAttribute("x", padL + band * i); hover.setAttribute("opacity", 1);
        tip.innerHTML = `<b>${monthLabel(lab, true)}</b>` + series.map(s => `<div class="row"><span><i style="background:${cssVar(s.var)}"></i>${s.name}</span><span>${fmtEur(s.values[i] || 0)}</span></div>`).join("");
        tip.classList.add("on");
        const tx = Math.min(W - tip.offsetWidth - 4, Math.max(4, padL + band * i + band / 2 - tip.offsetWidth / 2));
        tip.style.left = tx + "px"; tip.style.top = Math.max(0, y(Math.max(...series.map(s => s.values[i] || 0))) - tip.offsetHeight - 10) + "px";
      };
      hit.addEventListener("mouseenter", show); hit.addEventListener("touchstart", show, { passive: true });
      hit.addEventListener("mouseleave", () => { tip.classList.remove("on"); hover.setAttribute("opacity", 0); });
    });
  };
  draw();
  new ResizeObserver(draw).observe(root);
  window.addEventListener("themechange", draw);
}

/** Courbe (1 série) avec aire légère et réticule */
function lineChart(root, labels, values, v, height = 220) {
  const draw = () => {
    root.querySelectorAll("svg,.tip").forEach(n => n.remove());
    const W = root.clientWidth || 600, H = height, padL = 52, padR = 12, padT = 12, padB = 26;
    const max = niceMax(Math.max(0, ...values)), min = niceMin(Math.min(0, ...values));
    const y = val => padT + (H - padT - padB) * (1 - (val - min) / (max - min));
    const n = labels.length, x = i => padL + (n === 1 ? (W - padL - padR) / 2 : (W - padL - padR) * i / (n - 1));
    const svg = el("svg", { viewBox: `0 0 ${W} ${H}`, height: H, role: "img" }, root);
    for (let i = 0; i <= 4; i++) {
      const val = min + (max - min) * i / 4, yy = y(val);
      el("line", { x1: padL, x2: W - padR, y1: yy, y2: yy, class: val === 0 ? "grid-line zero" : "grid-line" }, svg);
      el("text", { x: padL - 8, y: yy + 4, "text-anchor": "end", class: "axis-label" }, svg).textContent = fmtShort(val);
    }
    const color = cssVar(v.var);
    const pts = values.map((val, i) => [x(i), y(val)]);
    const line = pts.map((p, i) => (i ? "L" : "M") + p[0] + "," + p[1]).join(" ");
    const gid = "g" + Math.random().toString(36).slice(2);
    const defs = el("defs", {}, svg), grad = el("linearGradient", { id: gid, x1: 0, x2: 0, y1: 0, y2: 1 }, defs);
    el("stop", { offset: "0%", "stop-color": color, "stop-opacity": .22 }, grad);
    el("stop", { offset: "100%", "stop-color": color, "stop-opacity": 0 }, grad);
    el("path", { d: `${line} L${pts[pts.length - 1][0]},${y(Math.max(min, 0))} L${pts[0][0]},${y(Math.max(min, 0))} Z`, fill: `url(#${gid})` }, svg);
    el("path", { d: line, fill: "none", stroke: color, "stroke-width": 2, "stroke-linejoin": "round", "stroke-linecap": "round" }, svg);
    const step = Math.ceil(n / Math.max(1, Math.floor((W - padL) / 52)));
    labels.forEach((lab, i) => { if (i % step === 0) el("text", { x: x(i), y: H - 8, "text-anchor": "middle", class: "axis-label" }, svg).textContent = monthLabel(lab, n <= 3); });
    const last = pts[pts.length - 1];
    el("circle", { cx: last[0], cy: last[1], r: 4, fill: color, stroke: cssVar("--surface"), "stroke-width": 2 }, svg);
    el("text", { x: last[0] - 6, y: last[1] - 10, "text-anchor": "end", class: "direct" }, svg).textContent = fmtEur(values[values.length - 1]);
    const cross = el("line", { y1: padT, y2: H - padB, class: "crosshair", opacity: 0 }, svg);
    const dot = el("circle", { r: 5, fill: color, stroke: cssVar("--surface"), "stroke-width": 2, opacity: 0 }, svg);
    const tip = document.createElement("div"); tip.className = "tip"; root.appendChild(tip);
    const hit = el("rect", { x: padL, y: padT, width: W - padL - padR, height: H - padT - padB, class: "hit" }, svg);
    const move = ev => {
      const r = svg.getBoundingClientRect(), cx = ((ev.touches ? ev.touches[0].clientX : ev.clientX) - r.left) * W / r.width;
      const i = Math.max(0, Math.min(n - 1, Math.round((cx - padL) / ((W - padL - padR) / Math.max(1, n - 1)))));
      cross.setAttribute("x1", x(i)); cross.setAttribute("x2", x(i)); cross.setAttribute("opacity", 1);
      dot.setAttribute("cx", x(i)); dot.setAttribute("cy", y(values[i])); dot.setAttribute("opacity", 1);
      tip.innerHTML = `<b>${monthLabel(labels[i], true)}</b><div class="row"><span><i style="background:${color}"></i>${v.name}</span><span>${fmtEur(values[i], 2)}</span></div>`;
      tip.classList.add("on");
      tip.style.left = Math.min(W - tip.offsetWidth - 4, Math.max(4, x(i) + 12)) + "px"; tip.style.top = Math.max(0, y(values[i]) - tip.offsetHeight - 12) + "px";
    };
    hit.addEventListener("mousemove", move); hit.addEventListener("touchmove", move, { passive: true });
    hit.addEventListener("mouseleave", () => { tip.classList.remove("on"); cross.setAttribute("opacity", 0); dot.setAttribute("opacity", 0); });
  };
  draw();
  new ResizeObserver(draw).observe(root);
  window.addEventListener("themechange", draw);
}
window.barChart = barChart; window.lineChart = lineChart;

/* Sélection multiple dans les tableaux */
window.toggleAll = function (src) {
  document.querySelectorAll('input[name="ids"]').forEach(c => c.checked = src.checked);
  updateBulk();
};
window.updateBulk = function () {
  const n = document.querySelectorAll('input[name="ids"]:checked').length;
  const bar = document.querySelector("[data-bulk]");
  if (bar) { bar.hidden = n === 0; bar.querySelector("[data-count]").textContent = n; }
};
