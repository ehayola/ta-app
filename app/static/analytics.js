/* The Analytics page. Uses $, fmt, esc and api from app.js. */
// hourly heat grid: one box per hour, dates left to right, hours top to bottom; colour = band of the count
const BANDS = [[0, 0, '0'], [1, 1, '1'], [2, 3, '2–3'], [4, 7, '4–7'], [8, Infinity, '8+']];
const RAMP = { blue: ['#eef2f6', '#cfe6fd', '#8cc6fb', '#3d9ff5', '#0062ad'], teal: ['#eef2f6', '#c5ece7', '#7fd0c6', '#2aa89a', '#0a6e66'] };
function anHeat(el, a, idx, ramp, unit) {
  const days = a.series.map(s => s.day), H = {};
  (a.hourly || []).forEach(r => { H[r[0] + '|' + r[1]] = r; });
  const n = days.length, L = 40, T = 6, B = 26, R = 24, avail = Math.max(320, el.clientWidth || 800), cs = Math.max(7, Math.floor((avail - L - R) / n)), ch = 12, W = L + n * cs + R, Ht = T + 24 * ch + B;
  const band = v => BANDS.findIndex(([lo, hi]) => v >= lo && v <= hi);
  let g = '';
  [0, 6, 12, 18].forEach(hh => g += `<text x="${L - 6}" y="${T + hh * ch + ch * .85}" text-anchor="end">${String(hh).padStart(2, '0')}:00</text>`);
  const every = Math.ceil(n / (n > 45 ? 10 : 8));
  days.forEach((d, i) => {
    for (let hh = 0; hh < 24; hh++) {
      const r = H[d + '|' + hh], v = r ? r[idx] : 0;
      g += `<rect class="c" data-d="${d}" data-h="${hh}" x="${L + i * cs}" y="${T + hh * ch}" width="${cs}" height="${ch}" fill="${RAMP[ramp][band(v)]}"/>`;
    }
    if (i % every === (n - 1) % every) g += `<text x="${L + i * cs + cs / 2}" y="${T + 24 * ch + 16}" text-anchor="middle">${dshort(d)}</text>`;
  });
  el.innerHTML = `<div class="an-heat"><svg width="${W}" height="${Ht}" viewBox="0 0 ${W} ${Ht}" role="img" aria-label="${unit} by hour and day">${g}</svg></div>` +
    `<div class="an-key">${BANDS.map(([, , l], k) => `<span><i style="background:${RAMP[ramp][k]}"></i>${l}</span>`).join('')}<span style="margin-left:auto">${unit} per hour · Nigeria time</span></div>`;
  const box = el.closest('.an-box');
  let tip = box.querySelector('.an-tipbox'); if (!tip) { tip = document.createElement('div'); tip.className = 'an-tipbox'; tip.hidden = true; box.appendChild(tip); }
  el.querySelectorAll('rect.c').forEach(c => {
    c.onmouseenter = () => { const d = c.dataset.d, hh = +c.dataset.h, r = H[d + '|' + hh] || [d, hh, 0, 0, 0], rc = c.getBoundingClientRect(), b = box.getBoundingClientRect();
      tip.innerHTML = `<b>${new Date(d + 'T12:00:00').toLocaleDateString('en-GB', { weekday: 'short', day: 'numeric', month: 'short' })}, ${String(hh).padStart(2, '0')}:00–${String((hh + 1) % 24).padStart(2, '0')}:00</b>` +
        `<span>Visitors<em>${fmt(r[3])}</em></span><span>Visits<em>${fmt(r[2])}</em></span><span>TA runs<em>${fmt(r[4])}</em></span>`;
      tip.style.left = (rc.left + rc.width / 2 - b.left) + 'px'; tip.style.top = (rc.top - b.top) + 'px'; tip.hidden = false; };
    c.onmouseleave = () => { tip.hidden = true; };
  });
}
// ---------- Analytics tab ----------
let AN_DAYS = 30;
const DLNAME = { zip: 'Download all (zip)', gpkg: 'Map file (QGIS)', xlsx: 'Summary (Excel)', gridded_ta: 'gridded_ta (SOP)', voronoi_ta: 'voronoi_ta (SOP)',
  'csv:buildings': 'Buildings CSV', 'csv:grid_cells': 'Grid cells CSV', 'csv:settlement_areas': 'Voronoi CSV', 'csv:possible_missing': 'Possible missing CSV' };
const dshort = s => { const d = new Date(s + 'T12:00:00'); return d.toLocaleDateString('en-GB', { day: 'numeric', month: 'short' }); };
function anBars(el, series, key, color, rows) {
  const W = 900, H = 190, L = 34, B = 22, T = 8, n = series.length, max = Math.max(1, ...series.map(s => s[key]));
  const step = max <= 4 ? 1 : Math.ceil(max / 4 / (10 ** Math.floor(Math.log10(max / 4)))) * 10 ** Math.floor(Math.log10(max / 4));
  const top = Math.ceil(max / step) * step, y = v => T + (H - T - B) * (1 - v / top), cw = (W - L) / n, bw = Math.max(2, Math.min(28, cw - 3));
  let g = '';
  for (let v = 0; v <= top; v += step) g += `<line class="${v ? 'gl' : 'base'}" x1="${L}" x2="${W}" y1="${y(v)}" y2="${y(v)}"/><text x="${L - 6}" y="${y(v) + 4}" text-anchor="end">${fmt(v)}</text>`;
  const every = Math.ceil(n / 8);
  series.forEach((s, i) => {
    const x = L + i * cw + (cw - bw) / 2, v = s[key], yy = y(v), base = y(0), r = Math.min(4, (base - yy) / 1, bw / 2);
    const bar = v ? `<path class="bar" fill="${color}" d="M${x},${base}V${yy + r}Q${x},${yy} ${x + r},${yy}H${x + bw - r}Q${x + bw},${yy} ${x + bw},${yy + r}V${base}Z"/>` : '';
    g += `<rect class="hit" data-i="${i}" x="${L + i * cw}" y="${T}" width="${cw}" height="${H - T}"/>` + bar;
    if (i % every === (n - 1) % every) g += `<text x="${L + i * cw + cw / 2}" y="${H - 6}" text-anchor="middle">${dshort(s.day)}</text>`;
  });
  el.innerHTML = `<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" role="img" aria-label="${key} per day">${g}</svg>`;
  const box = el.closest('.an-box');
  let tip = box.querySelector('.an-tipbox'); if (!tip) { tip = document.createElement('div'); tip.className = 'an-tipbox'; tip.hidden = true; box.appendChild(tip); }
  el.querySelectorAll('.hit').forEach(h => {
    h.onmouseenter = () => { const s = series[+h.dataset.i], r = h.getBoundingClientRect(), b = box.getBoundingClientRect();
      tip.innerHTML = `<b>${new Date(s.day + 'T12:00:00').toLocaleDateString('en-GB', { weekday: 'short', day: 'numeric', month: 'short' })}</b>` +
        rows.map(([k, l]) => `<span>${l}<em>${fmt(s[k])}</em></span>`).join('');
      tip.style.left = (r.left + r.width / 2 - b.left) + 'px'; tip.style.top = (el.offsetTop + 8) + 'px'; tip.hidden = false;
      const bar = h.nextElementSibling; if (bar && bar.classList.contains('bar')) bar.classList.add('hov'); };
    h.onmouseleave = () => { tip.hidden = true; el.querySelectorAll('.bar.hov').forEach(b => b.classList.remove('hov')); };
  });
}
function anList(el, obj, color, names) {
  const e = Object.entries(obj || {}).filter(([, v]) => v > 0).sort((a, b) => b[1] - a[1]);
  if (!e.length) { el.innerHTML = '<div class="an-empty">Nothing yet in this period.</div>'; return; }
  const max = e[0][1];
  el.innerHTML = e.map(([k, v]) => `<div class="an-row" style="--c:${color}"><span class="k" title="${esc((names && names[k]) || k)}">${esc((names && names[k]) || k)}</span>` +
    `<span class="tr"><b style="width:${(100 * v / max).toFixed(1)}%"></b></span><span class="v">${fmt(v)}</span></div>`).join('');
}
async function loadAnalytics() {
  let a;
  try { a = await api(`api/analytics?days=${AN_DAYS}`); } catch (e) { $('an-tiles').innerHTML = `<div class="an-empty">Could not load analytics: ${esc(e.message)}</div>`; return; }
  const tile = (c, n, l, s) => `<div class="an-tile" style="--c:${c}"><i></i><div class="n">${fmt(n)}</div><div class="l">${l}</div><div class="s">${s}</div></div>`;
  const sop = (a.downloads.by_kind.gridded_ta || 0) + (a.downloads.by_kind.voronoi_ta || 0);
  $('an-tiles').innerHTML = tile('#0090fc', a.today.visitors, 'Visitors today', `${fmt(a.today.views)} visit${a.today.views === 1 ? '' : 's'}`) +
    tile('#0090fc', a.week.visitors, 'Visitors, 7 days', `${fmt(a.week.views)} visit${a.week.views === 1 ? '' : 's'}`) +
    tile('#0062ad', a.period.visitors, `Visitors, ${a.days} days`, `${fmt(a.period.views)} visit${a.period.views === 1 ? '' : 's'}`) +
    tile('#12a59a', a.runs.period, `TA runs, ${a.days} days`, `${fmt(a.runs.all)} all time${a.runs.failed ? ` · ${fmt(a.runs.failed)} failed` : ''}`) +
    tile('#8b5cf6', a.runs.cells, 'Grid cells made', `in ${a.days} days`) +
    tile('#f08c00', a.downloads.period, 'Downloads', `${fmt(sop)} GTS SOP files`);
  $('an-vsub').textContent = 'Each box is one hour; darker means more visits. Hover a box for details.';
  anHeat($('an-c1'), a, 2, 'blue', 'Visits');
  anHeat($('an-c2'), a, 4, 'teal', 'TA runs');
  anList($('an-states'), a.states, '#12a59a');
  anList($('an-lgas'), a.lgas, '#12a59a');
  anList($('an-dev'), a.devices, '#0090fc');
  anList($('an-dl'), a.downloads.by_kind, '#f08c00', DLNAME);
  $('an-recent').innerHTML = a.recent.length ? `<table class="an-tbl"><tr><th>When</th><th>State</th><th>LGAs</th><th class="r">Grid cells</th><th class="r">Minutes</th></tr>` +
    a.recent.map(r => `<tr><td>${esc(r.when)}</td><td>${esc(r.state || '')}</td><td>${esc(r.lgas.join(', '))}</td><td class="r">${r.cells != null ? fmt(r.cells) : ''}</td><td class="r">${r.minutes ?? ''}</td></tr>`).join('') + '</table>'
    : '<div class="an-empty">No TA runs yet.</div>';
  $('an-note').innerHTML = `Counting since ${new Date(a.since + 'T12:00:00').toLocaleDateString('en-GB', { day: 'numeric', month: 'short', year: 'numeric' })} · updated ${esc(a.updated)} (${esc(a.tz)}) · ${fmt(a.guide)} Guide opens in ${a.days} days · automated traffic (bots, monitors) is not counted.`;
}
$('an-days').querySelectorAll('button').forEach(b => b.onclick = () => {
  AN_DAYS = +b.dataset.d; $('an-days').querySelectorAll('button').forEach(x => x.classList.toggle('on', x === b)); loadAnalytics(); });

