'use strict';
const $ = id => document.getElementById(id);
const fmt = n => Number(n || 0).toLocaleString('en-GB');
const esc = s => String(s ?? '').replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
const norm = s => String(s || '').toLowerCase().replace(/[^a-z]/g, '');
const day = d => { const [y, m, n] = String(d).slice(0, 10).split('-'); return `${+n} ${['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'][m - 1]} ${y}`; };
const and = a => a.length < 2 ? a.join('') : a.slice(0, -1).join(', ') + ' and ' + a[a.length - 1];
const icon = p => `<svg class="i" viewBox="0 0 24 24" aria-hidden="true"><path d="${p}"/></svg>`;
const TICK = icon('M5 12l5 5L19 7'), DOWN = icon('M12 4v12M7 11l5 5 5-5M4 20h16');
let CFG = { states: [] }, CODE = '', XY = null, VIEW = null, POLL = null;
const PICK = {};                                   // state code -> chosen LGAs
const hdr = () => CFG.access_code ? { 'x-access-code': CODE } : {};
async function api(url, opt = {}) {
  opt.headers = { ...opt.headers, ...hdr() };
  const r = await fetch(url, opt), j = await r.json().catch(() => ({}));
  if (!r.ok) { const e = Error(typeof j.detail === 'string' ? j.detail : 'Error ' + r.status); e.status = r.status; throw e; }
  return j;
}

/* ---------- map ---------- */
const map = L.map('map', { preferCanvas: true, zoomControl: false, zoomSnap: .25, attributionControl: true }).setView([10.4, 8.6], 6);
map.attributionControl.setPrefix(false);
const pane = (n, z, off) => { const p = map.createPane(n); p.style.zIndex = z; if (off) p.style.pointerEvents = 'none'; return p; };
pane('land', 250); pane('dots', 300, 1); pane('line', 450, 1); pane('names', 460, 1);
const landR = L.svg({ pane: 'land' }), lineR = L.svg({ pane: 'line' });
const esri = (n, z) => `https://server.arcgisonline.com/ArcGIS/rest/services/${n}/MapServer/tile/{z}/{y}/{x}`;
const BASE = { plain: null, sat: L.tileLayer(esri('World_Imagery'), { maxZoom: 20, maxNativeZoom: 18, attribution: 'Imagery © Esri' }),
  osm: L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', { maxZoom: 20, maxNativeZoom: 19, attribution: '© OpenStreetMap' }) };
let base = 'plain', GEO = {}, land = null, line = null, names = null, dots = null, FIT = null, R = {}, OP = 1;
const [zin, zout] = $('zoom').children; zin.onclick = () => map.zoomIn(1); zout.onclick = () => map.zoomOut(1);
const get = (k, u) => GEO[k] ||= fetch(u).then(r => { if (!r.ok) throw Error('Could not load the map.'); return r.json(); }).catch(e => { delete GEO[k]; throw e; });
const drop = l => { if (l) map.removeLayer(l); return null; };
const fit = (b, now) => { FIT = b; map.fitBounds(b, { padding: [28, 28], animate: !now }); };

const Dots = L.GridLayer.extend({
  createTile(c) {
    const t = document.createElement('canvas'), s = this.getTileSize(), k = window.devicePixelRatio || 1; t.width = s.x * k; t.height = s.y * k;
    const x = t.getContext('2d'); x.scale(k, k); x.fillStyle = this.options.color;
    const z = c.z, w = 256 * 2 ** z, r = z < 7 ? .85 : z < 8 ? .95 : z < 10 ? 1.5 : 2.4, ox = c.x * s.x, oy = c.y * s.y, P = this.options.xy;
    for (let i = this.options.from; i < this.options.to; i += 2) {
      const px = P[i] * w - ox; if (px < -3 || px > s.x + 3) continue;
      const py = P[i + 1] * w - oy; if (py < -3 || py > s.y + 3) continue;
      if (r < 1) x.fillRect(px - r, py - r, 2 * r, 2 * r); else { x.beginPath(); x.arc(px, py, r, 0, 6.2832); x.fill(); }
    }
    return t;
  }
});
async function loadDots() {                        // lon, lat -> 0..1 on the web map, once
  return XY ||= fetch('api/points', { headers: hdr() }).then(r => { if (!r.ok) throw Error(); return r.arrayBuffer(); }).then(b => {
    const f = new Float32Array(b), o = new Float32Array(f.length);
    for (let i = 0; i < f.length; i += 2) { o[i] = f[i] / 360 + .5; const s = Math.sin(f[i + 1] * Math.PI / 180); o[i + 1] = .5 - Math.log((1 + s) / (1 - s)) / (4 * Math.PI); }
    return o;
  }).catch(() => { XY = null; return null; });
}
async function showDots(s, color, tag) {
  const xy = await loadDots(); if (!xy || tag !== VIEW) return;
  const a = s ? 2 * s.points[0] : 0, b = s ? a + 2 * s.points[1] : xy.length;
  dots = drop(dots); dots = new Dots({ pane: 'dots', xy, from: a, to: b, color, maxZoom: 20, updateWhenZooming: false }).addTo(map);
}
function mid(g) {                                  // middle of the biggest piece
  let best = null, area = -1;
  for (const p of g.type === 'Polygon' ? [g.coordinates] : g.coordinates) {
    let a = 0, x = 0, y = 0; const r = p[0];
    for (let i = 0; i < r.length - 1; i++) { const f = r[i][0] * r[i + 1][1] - r[i + 1][0] * r[i][1]; a += f; x += (r[i][0] + r[i + 1][0]) * f; y += (r[i][1] + r[i + 1][1]) * f; }
    if (Math.abs(a) > area && a) { area = Math.abs(a); best = [y / (3 * a), x / (3 * a)]; }
  }
  return best;
}
function label(list) {                             // [{name, at, cls, first}]; a name that would sit on another moves up or down, or hides
  names = drop(names);
  names = L.layerGroup(list.filter(n => n.at).sort((a, b) => (b.first || 0) - (a.first || 0)).map(n => L.marker(n.at, { pane: 'names', interactive: false, keyboard: false, icon: L.divIcon({ className: '', iconSize: [0, 0], html: `<span class="nm ${n.cls || ''}">${esc(n.name)}</span>` }) }))).addTo(map);
  tidy();
}
function tidy() {
  if (!names) return; const seen = [];
  names.eachLayer(m => { const e = m.getElement() && m.getElement().firstChild; if (!e) return; e.style.visibility = ''; e.style.marginTop = '0'; const b = e.getBoundingClientRect();
    const dy = [0, 15, -15, 28, -28].find(d => !seen.some(o => b.left < o.right + 2 && b.right > o.left - 2 && b.top + d < o.bottom && b.bottom + d > o.top));
    if (dy === undefined) { e.style.visibility = 'hidden'; return; } e.style.marginTop = dy + 'px'; seen.push({ left: b.left, right: b.right, top: b.top + dy, bottom: b.bottom + dy }); });
}
map.on('zoomend', tidy);
const plainFill = o => base === 'plain' ? o : 0;
function key(items) { $('key').innerHTML = items.map(([c, t, q]) => `<span><i class="${q ? 'q' : ''}" style="background:${c}"></i>${t}</span>`).join(''); }
function setBase(b) {
  Object.values(BASE).forEach(l => l && map.removeLayer(l)); base = b; if (BASE[b]) BASE[b].addTo(map);
  document.querySelectorAll('#base [data-b]').forEach(x => x.classList.toggle('on', x.dataset.b === b)); restyle();
}
let restyle = () => {};
function clearMap() { land = drop(land); line = drop(line); names = drop(names); dots = drop(dots); Object.values(R).forEach(l => map.removeLayer(l)); R = {}; OP = 1; $('lay').hidden = true; $('blay').setAttribute('aria-expanded', 'false'); }

/* ---------- pages ---------- */
const crumbs = a => $('crumb').innerHTML = a.map(([t, h], i) => i === a.length - 1 ? `<b>${esc(t)}</b>` : `<a href="${h}">${esc(t)}</a>`).join('<i>›</i>');
const stateOf = c => CFG.states.find(s => s.code === c);
const codeBox = () => CFG.access_code ? `<input type="password" id="code" placeholder="Access code" autocomplete="off" value="${esc(CODE)}">` : '';
document.addEventListener('input', e => { if (e.target.id === 'code') { CODE = e.target.value; XY = null; } });

function layout(v) {
  const m = !['guide', 'analytics'].includes(v);
  $('app').hidden = !m; $('guide').hidden = v !== 'guide'; $('an').hidden = v !== 'analytics';
  document.querySelectorAll('#rail .n').forEach(a => a.classList.toggle('on', a.dataset.n === (m ? 'gen' : v)));
  $('left').hidden = v === 'result'; $('right').hidden = v !== 'result'; $('base').hidden = v !== 'result'; $('zoom').classList.toggle('tl0', v === 'result');
  if (m) map.invalidateSize({ animate: false });
}
async function route() {
  clearInterval(POLL); const h = location.hash.replace(/^#\/?/, ''), tag = VIEW = {};
  if (h === 'guide' || h === 'analytics') {
    layout(h); crumbs([[h === 'guide' ? 'Guide' : 'Analytics']]); $('use').textContent = 'eHA checkouts';
    fetch('api/hit', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ kind: h }) }).catch(() => {});
    if (h === 'analytics') loadAnalytics(); return;
  }
  clearMap(); if (base !== 'plain') setBase('plain');
  const run = h.match(/^run\/([0-9a-f]{32})$/), s = stateOf(h.toUpperCase());
  try { if (run) await Run(run[1], tag); else if (s) await State(s, tag); else await Home(tag); }
  catch (e) { if (tag === VIEW) { layout('home'); $('left').innerHTML = `<h1>This did not open</h1><p class="err">${esc(e.message)}</p><a class="btn main" href="#/">Choose a state</a>`; } }
}

async function Home(tag) {
  layout('home'); crumbs([]); $('use').textContent = 'eHA checkouts'; const S = CFG.states, max = Math.max(1, ...S.map(s => s.settlements)), dates = S.map(s => s.date).sort(), last = dates[dates.length - 1];
  if (!S.length) { $('left').innerHTML = '<h1>Make a Target Area</h1><p class="err">The checkouts could not be read. Please try again in a minute.</p>'; }
  else $('left').innerHTML = `<h1>Make a Target Area</h1><div class="lead"><b>${fmt(S.reduce((a, s) => a + s.settlements, 0))}</b><span>settlements in the<br>checkouts of ${S.length} states</span></div><p>Choose a state to start. No file is needed.</p>${codeBox()}
    <div class="st"><div class="h"><span>State</span><span>Settlements</span><span>Checkout</span></div>${S.map(s => `<a href="#/${s.code}" data-c="${s.code}"><span>${esc(s.state)}</span><u><s style="width:${100 * s.settlements / max}%"></s></u><b>${fmt(s.settlements)}</b><em class="${s.date < last ? 'old' : ''}">${day(s.date)}</em></a>`).join('')}</div>
    <div class="pin"><b>${S.length} MLoS checkout files, ${dates[0] === last ? day(last) : day(dates[0]) + ' to ' + day(last)}</b><span>The same files as Boundary Manager<br>Boundary of 4 December 2026</span></div>`;
  key([['#A5DDBE', 'Settlement']]);
  const g = await get('states', 'admin/states.json'); if (tag !== VIEW) return;
  const has = f => S.find(s => norm(s.state) === norm(f.properties.state)), row = c => $('left').querySelector(`[data-c="${c}"]`);
  const st = f => has(f) ? { color: '#4D6F92', weight: 1.2, fillColor: '#fff', fillOpacity: 1 } : { color: '#D5DDE6', weight: .8, fillColor: '#EDF1F6', fillOpacity: 1 };
  land = L.geoJSON(g, { renderer: landR, pane: 'land', style: st, onEachFeature: (f, l) => { const s = has(f); if (!s) return;
    l.on({ click: () => location.hash = '#/' + s.code, mouseover: () => { l.setStyle({ fillColor: '#E3F1FD' }); row(s.code)?.classList.add('hv'); }, mouseout: () => { l.setStyle({ fillColor: '#fff' }); row(s.code)?.classList.remove('hv'); } }); } }).addTo(map);
  const mine = g.features.filter(has); if (mine.length) fit(L.geoJSON(mine).getBounds(), true);
  label(mine.map(f => ({ name: f.properties.state, at: mid(f.geometry) }))); showDots(null, '#A5DDBE', tag);
}

async function State(s, tag) {
  layout('state'); crumbs([['States', '#/'], [s.state]]); $('use').textContent = `${s.state}, ${day(s.date)}`;
  const max = CFG.max_lgas, pick = PICK[s.code] ||= new Set();
  $('left').innerHTML = `<div><h1>${esc(s.state)}</h1><p class="sub">${fmt(s.settlements)} settlements, ${s.lgas.length} LGAs</p></div><input type="search" id="q" placeholder="Find an LGA" aria-label="Find an LGA">
    <div><div class="between"><p>Choose up to ${max} LGAs</p><button class="lnk" id="clr">Clear</button></div><div class="lg" id="lg"></div></div>
    <div class="pin">${codeBox()}<div class="between"><b id="cn"></b><span id="cs"></span></div><button class="btn main" id="go">Generate Target Area</button><div class="err" id="ge" role="alert"></div><span>Follows the GTS Gridded TA SOP, 12 steps.<br>Boundary of 4 December 2026.</span></div>`;
  $('lg').innerHTML = s.lgas.map(l => `<label data-l="${esc(l.name)}"><input type="checkbox" value="${esc(l.name)}">${esc(l.name)}<b>${fmt(l.n)}</b></label>`).join('');
  const rows = [...$('lg').children]; let feats = [];
  const onMap = f => s.lgas.find(l => norm(l.name) === norm(f.properties.lga));
  const chosen = f => { const l = onMap(f); return l && pick.has(l.name); };
  const paint = () => {
    rows.forEach(r => { const on = pick.has(r.dataset.l), i = r.querySelector('input'); i.checked = on; i.disabled = !on && pick.size >= max; r.classList.toggle('on', on); r.classList.toggle('no', i.disabled); });
    const n = pick.size; $('cn').textContent = n ? `${n} LGA${n > 1 ? 's' : ''} chosen` : 'No LGA chosen yet'; $('cs').textContent = n ? fmt(s.lgas.filter(l => pick.has(l.name)).reduce((a, l) => a + l.n, 0)) + ' settlements' : ''; $('go').disabled = !n;
    if (land) { land.setStyle(f => chosen(f) ? { fillColor: '#CFE6FA' } : { fillColor: '#fff' }); line.setStyle(f => chosen(f) ? { color: '#0072C9', weight: 2.4 } : { color: '#8AA3BC', weight: 1 }); line.eachLayer(l => chosen(l.feature) && l.bringToFront());
      label(feats.map(f => ({ name: f.properties.lga, at: mid(f.geometry), cls: chosen(f) ? 'me' : 'l', first: chosen(f) ? 1 : 0 }))); }
  };
  const flip = n => { if (pick.has(n)) pick.delete(n); else if (pick.size < max) pick.add(n); else { $('ge').textContent = `Up to ${max} LGAs at a time.`; return; } $('ge').textContent = ''; paint(); };
  $('lg').onchange = e => flip(e.target.value); $('clr').onclick = () => { pick.clear(); $('ge').textContent = ''; paint(); };
  $('q').oninput = () => { const q = $('q').value.trim().toLowerCase(); rows.forEach(r => r.hidden = !!q && !r.dataset.l.toLowerCase().includes(q)); };
  $('go').onclick = async () => { $('go').disabled = true; $('ge').textContent = '';
    try { const r = await api('api/run', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ state: s.code, lgas: [...pick] }) }); location.hash = '#/run/' + r.job; }
    catch (e) { $('ge').textContent = e.message; $('go').disabled = false; } };
  paint(); key([['#A5DDBE', 'Settlement'], ['#0072C9', 'Chosen']]);
  const [S, G] = await Promise.all([get('states', 'admin/states.json'), get('lgas', 'admin/lgas.json')]); if (tag !== VIEW) return;
  feats = G.features.filter(f => f.properties.statecode === s.code); const c = { type: 'FeatureCollection', features: feats };
  R.far = L.geoJSON(S, { renderer: landR, pane: 'land', interactive: false, style: { color: '#D5DDE6', weight: .8, fillColor: '#EDF1F6', fillOpacity: 1 } }).addTo(map);
  land = L.geoJSON(c, { renderer: landR, pane: 'land', style: { stroke: false, fillColor: '#fff', fillOpacity: 1 }, onEachFeature: (f, l) => { const n = onMap(f); if (n) l.on('click', () => flip(n.name)); } }).addTo(map);
  line = L.geoJSON(c, { renderer: lineR, pane: 'line', interactive: false, style: { fill: false } }).addTo(map);
  if (feats.length) fit(land.getBounds(), true); paint(); showDots(s, '#A5DDBE', tag);
}

/* the chosen LGAs on their own, for a run and its result */
async function area(code, lgas, tag) {
  const G = await get('lgas', 'admin/lgas.json'); if (tag !== VIEW) return false;
  const on = f => f.properties.statecode === code && lgas.some(l => norm(l) === norm(f.properties.lga)), mine = G.features.filter(on);
  land = L.geoJSON(G, { renderer: landR, pane: 'land', interactive: false }).addTo(map); line = L.geoJSON(mine, { renderer: lineR, pane: 'line', interactive: false, style: { color: '#0072C9', weight: 2.4, fill: false } }).addTo(map);
  restyle = () => land && land.setStyle(f => ({ color: '#C9D5E1', weight: .8, fillColor: on(f) ? '#fff' : '#EDF1F6', fillOpacity: plainFill(1) })); restyle();
  if (mine.length) fit(line.getBounds(), true); label(mine.map(f => ({ name: f.properties.lga, at: mid(f.geometry), cls: 'me', first: 1 }))); return true;
}
const NOTE = { read: 'Settlements in the chosen LGAs', areas: 'Voronoi polygons', bldg: 'Overture Maps', types: 'GRID3', grid: '50 m and 100 m', checks: 'Possible missing settlements', write: 'GTS SOP files, map and Excel' };
const num = (d, t) => { const m = String(d).match(/^[\d,]+/); return m ? `${m[0]} ${t}` : ''; };
const detail = x => !x.done ? '' : x.key === 'read' ? num(x.detail, 'settlements in the chosen LGAs') : x.key === 'areas' ? num(x.detail, 'Voronoi polygons') : x.key === 'bldg' ? num(x.detail, 'buildings') :
  x.key === 'grid' ? ((x.detail.match(/\(([\d,]+) distinct/) || [])[1] || (x.detail.match(/^[\d,]+/) || [''])[0]) + ' cells' : '';
const clock = s => s < 60 ? `${s} s` : `${Math.floor(s / 60)} min ${s % 60} s`;

async function Run(job, tag) {
  let s = await api('api/jobs/' + job); if (tag !== VIEW) return;
  const u = s.upload, back = '#/' + u.code; PICK[u.code] = new Set(s.lgas);
  crumbs([['States', '#/'], [u.state, back], [s.lgas.join(', ')]]); $('use').textContent = `${u.state}, ${day(u.date)}`;
  if (s.status === 'done') return Result(job, s, tag);
  layout('run'); $('left').innerHTML = `<div><h1 id="rt" style="font-size:25px">Making the Target Area</h1><p class="sub">${esc(and(s.lgas))}</p></div><div><div class="between"><b id="rn" style="font-weight:600"></b><span class="sub" id="rc"></span></div><div class="pb" style="margin-top:8px"><div id="rb" style="width:3%"></div></div></div><ol class="sp0" id="rs"></ol><div class="pin" id="rp" aria-live="polite"><span>Keep this page open. The cells show on the map when the last step finishes.</span></div>`;
  key([['#12805C', 'Settlement'], ['#0072C9', 'Chosen LGAs']]); await area(u.code, s.lgas, tag); if (tag !== VIEW) return;
  const cs = stateOf(u.code); if (cs) showDots(cs, '#12805C', tag);
  const draw = () => {
    const n = s.steps.filter(x => x.done).length, all = s.steps.length;
    $('rs').innerHTML = s.steps.map((x, i) => `<li class="${x.done ? 'done' : x.active ? 'active' : ''}"><i>${x.done ? TICK : i + 1}</i><span><b>${esc(x.label)}</b><small>${esc(detail(x) || NOTE[x.key] || '')}</small></span><em>${x.done ? 'Done' : x.active ? 'Working' : ''}</em></li>`).join('');
    $('rn').textContent = s.waiting_buildings ? `Getting the buildings for ${u.state}` : s.status === 'queued' ? 'Waiting for another run to finish' : n === all ? 'Preparing the map and files' : `Step ${n + 1} of ${all}`;
    $('rc').textContent = s.elapsed ? clock(s.elapsed) : ''; $('rb').style.width = Math.max(3, 100 * (n + (s.status === 'running' ? .4 : 0)) / all) + '%';
    if (s.status === 'failed') { clearInterval(POLL); $('rt').textContent = 'The Target Area was not made'; $('rn').textContent = 'Stopped'; $('rp').innerHTML = `<span class="err">${esc(s.error || 'The run failed.')}</span><a class="btn main" href="${back}">Try again</a>`; }
  };
  draw(); if (s.status === 'failed') return; let bad = 0;
  POLL = setInterval(async () => {
    try { const r = await api('api/jobs/' + job); if (tag !== VIEW) return; s = r; bad = 0; } catch (e) { if (tag === VIEW && (e.status === 404 || ++bad > 20)) { clearInterval(POLL); $('rp').innerHTML = `<span class="err">${esc(e.message)}</span><a class="btn main" href="${back}">Try again</a>`; } return; }
    if (s.status === 'done') { clearInterval(POLL); clearMap(); Result(job, s, tag).catch(e => { $('right').insertAdjacentHTML('afterbegin', `<p class="err">${esc(e.message)}</p>`); }); } else draw();
  }, 1500);
}

const CELL = p => p.stype === 'Fallback' ? ['#8B98A5', '#5A6B7E'] : p.cell_m <= 50 ? ['#0090FC', '#0072C9'] : ['#12A59A', '#0A6E66'];
async function Result(job, s, tag) {
  layout('result'); const t = s.stats, f = s.files, u = s.upload, b = `api/jobs/${job}/file/`, url = n => b + encodeURIComponent(n);
  const sq = Object.keys(t).filter(k => /^Squares at \d+ m$/.test(k)).map(k => `${fmt(t[k])} at ${k.match(/\d+/)[0]} m`).join(', '), rel = String(t['Building data'] || '').split(' (')[0];
  const file = (h, n, d, e, c = '') => `<a class="${c}" href="${h}" download>${DOWN}<span><b>${n}</b><small>${d}</small></span><em>${e}</em></a>`;
  const line2 = (k, v) => v === undefined || v === '' ? '' : `<div><span>${k}</span><b>${typeof v === 'number' ? fmt(v) : esc(v)}</b></div>`;
  $('right').innerHTML = `<div><h1 style="font-size:26px">Target Area ready</h1><p class="sub">${esc(and(s.lgas))}, ${esc(u.state)}</p></div>
    <div class="lead"><b>${fmt(t['Distinct squares'])}</b><span>TA grid cells<br>${sq}</span></div>
    <div class="tl"><div style="--c:#2F86CE"><b>${fmt(t['Settlement areas'])}</b><span>Voronoi polygons</span></div><div style="--c:#12A59A"><b>${fmt(t['Buildings with a cell'])}</b><span>buildings in a cell (${Math.round(100 * (t['Buildings with a cell'] || 0) / Math.max(1, t.Buildings || 1))}%)</span></div><div style="--c:#8B98A5"><b>${fmt(t['Fallback cells'])}</b><span>fallback cells</span></div><div style="--c:#E3A968" title="10 or more buildings over 2 km from any MLoS settlement: for the state team to check"><b>${fmt(t['Possible missing settlements'])}</b><span>possible missing</span></div></div>
    ${f.gridded_ta ? `<h2>GTS SOP files</h2><div class="dl">${file(url(f.gridded_ta), 'gridded_ta', 'The grid cells, for H2H teams and GTS', 'SQLite', 'sop')}${f.voronoi_ta ? file(url(f.voronoi_ta), 'voronoi_ta', 'One area per settlement, for checks', 'SQLite', 'sop') : ''}</div>` : ''}
    <h2>More files</h2><div class="dl">${file(url(f.gpkg), 'Map file', 'Every layer, opens in QGIS', 'GPKG')}${file(url(f.xlsx), 'Summary', 'Totals, issues and what each step removed', 'Excel')}
      <details><summary>${DOWN}<span><b>Spreadsheets</b><small>Cells, areas, buildings, possible missing</small></span><em>CSV</em></summary><div class="cs">${[['grid_cells', 'Grid cells'], ['settlement_areas', 'Settlement areas'], ['buildings', 'Buildings'], ['possible_missing', 'Possible missing']].map(([k, n]) => `<a href="api/jobs/${job}/csv/${k}" download>${n}</a>`).join('')}</div></details></div>
    <details class="ab"><summary>About this result</summary>${line2('Settlements used', t['Settlements used'])}${line2('Buildings in the LGAs', t.Buildings)}${line2('Building sources', t['Buildings by source'])}${line2('Cells removed: under 300 m²', t['Cells removed: under 300 m2 (SOP step 8)'])}${line2('Cells removed: under 2 buildings', t['Cells removed: fewer than 2 buildings (SOP step 9)'])}${line2('Settlement extents', t['Settlement extents'])}${line2('Boundaries', s.boundaries)}${line2('Issues listed in the summary', t['Issues logged'])}</details>
    <div class="pin"><span>Checkout of ${day(u.date)}. ${/^\d{4}-/.test(rel) ? `Buildings: Overture, ${day(rel)}.` : ''}<br>Files are kept for ${CFG.retain_hours} hours.</span><div class="two"><a class="btn" href="#/${u.code}">Other LGAs</a><a class="btn main" href="${url(f.zip)}" download>Download all (zip)</a></div></div>`;
  $('right').scrollTop = 0; key([['#7FC2F5', '50 m cell', 1], ['#88CFC9', '100 m cell', 1], ['#8B98A5', 'Fallback', 1], ['#E9E0CF', 'GRID3 extent', 1], ['#12805C', 'Settlement'], ['#DC3C3D', 'Possible missing']]);
  if (!await area(u.code, s.lgas, tag)) return;
  const m = await api(`api/jobs/${job}/map`); if (tag !== VIEW) return; label([]);
  const card = (h, sub, r) => `<div class="tt"><span class="h">${esc(h)}</span><span class="s">${esc(sub)}</span><table>${r.filter(x => x[1] !== undefined && x[1] !== null && x[1] !== '').map(([k, v]) => `<tr><td>${k}</td><td>${typeof v === 'number' ? fmt(Math.round(v)) : esc(v)}</td></tr>`).join('')}</table></div>`;
  const tip = fn => (ft, l) => l.bindTooltip(() => fn(ft.properties), { sticky: true, direction: 'top', opacity: 1, className: 'tip' }), where = p => [p.ward, p.lga].filter(Boolean).join(' · '), ppl = p => [['Population', p.set_population], ['Target population', p.set_target]];
  const dot = (r, c) => (ft, ll) => L.circleMarker(ll, { radius: r, color: '#fff', weight: 1.2, fillColor: c, fillOpacity: 1 });
  if (m.settlement_extents) R.ext = L.geoJSON(m.settlement_extents, { interactive: false, style: { stroke: false, fillColor: '#E9E0CF', fillOpacity: .65 } });
  if (m.settlement_areas) R.areas = L.geoJSON(m.settlement_areas, { style: { color: '#4D7EA8', weight: 1, fill: true, fillOpacity: 0 }, onEachFeature: tip(p => card(p.settlement_name, where(p), [['Type', p.stype], ...ppl(p), ['Buildings', p.buildings], ['Grid cells', p.grid_cells]])) });
  if (m.grid_cells) R.grid = L.geoJSON(m.grid_cells, { style: ft => { const c = CELL(ft.properties); return { color: c[1], weight: .5, fillColor: c[0], fillOpacity: .42 }; }, onEachFeature: tip(p => card(p.settlement_name || 'Grid cell', `${where(p)} · ${p.cell_m} m cell`, [['Type', p.stype], ['Buildings in this cell', p.buildings ?? 0], ['Settlement population', p.set_population], ['Settlement target', p.set_target]])) });
  if (m.settlement_points) R.pts = L.geoJSON(m.settlement_points, { pointToLayer: dot(4, '#12805C'), onEachFeature: tip(p => card(p.settlement_name, where(p), [['Type', p.stype], ...ppl(p), ['Buildings', p.buildings]])) });
  if (m.possible_missing_settlements) R.miss = L.geoJSON(m.possible_missing_settlements, { pointToLayer: dot(6, '#DC3C3D'), onEachFeature: tip(p => card('Possible missing settlement', [p.lga, 'please check'].filter(Boolean).join(' · '), [['Buildings', p.buildings ?? 0], ['Metres to the nearest settlement', p.dist_to_settlement_m]])) });
  ['ext', 'areas', 'grid', 'pts', 'miss'].forEach(k => R[k] && R[k].addTo(map));
  layersCard(job, u.code, tag);
}
function layersCard(job, code, tag) {
  const L0 = [['grid', 'TA grid cells', '#7FC2F5'], ['areas', 'Voronoi polygons', '#4D7EA8'], ['ext', 'GRID3 extents', '#E9E0CF'], ['pts', 'Settlements', '#12805C'], ['miss', 'Possible missing', '#DC3C3D'], ['line', 'LGA lines', '#0072C9'], ['wards', 'Ward lines', '#8AA3BC'], ['bldg', 'Buildings', '#F2A600']];
  const order = () => ['ext', 'areas', 'grid', 'pts', 'miss'].forEach(k => R[k] && map.hasLayer(R[k]) && R[k].bringToFront());
  $('lay').innerHTML = L0.map(([k, n, c]) => `<label><input type="checkbox" value="${k}" ${['wards', 'bldg'].includes(k) ? '' : 'checked'}>${n}<i style="background:${c}"></i></label>`).join('') + '<label class="sl">Strength of the TA layers<input type="range" min="10" max="100" value="100" id="op"></label><span class="err" id="le"></span>';
  $('lay').onchange = async e => {
    const k = e.target.value, on = e.target.checked; if (e.target.id === 'op') return; $('le').textContent = '';
    try {
      if (on && k === 'wards' && !R.wards) { const g = await get('w' + code, `admin/wards/${code}.json`); if (tag !== VIEW) return; R.wards = L.geoJSON(g, { renderer: lineR, pane: 'line', interactive: false, style: { color: '#8AA3BC', weight: 1, fill: false } }); }
      if (on && k === 'bldg' && !R.bldg) { const j = await api(`api/jobs/${job}/buildings`); if (tag !== VIEW) return; const o = new Float64Array(j.xy.length);
        for (let i = 0; i < o.length; i += 2) { o[i] = j.xy[i] / 360 + .5; const q = Math.sin(j.xy[i + 1] * Math.PI / 180); o[i + 1] = .5 - Math.log((1 + q) / (1 - q)) / (4 * Math.PI); }
        R.bldg = new Dots({ pane: 'dots', xy: o, from: 0, to: o.length, color: '#F2A600', maxZoom: 20, updateWhenZooming: false }); }
    } catch (x) { $('le').textContent = x.message; e.target.checked = false; return; }
    const l = k === 'line' ? line : R[k]; if (!l) return; if (e.target.checked) l.addTo(map); else map.removeLayer(l); if (k !== 'bldg') order();
  };
  $('op').oninput = e => { OP = e.target.value / 100; if (R.grid) R.grid.setStyle({ opacity: OP, fillOpacity: .42 * OP }); if (R.areas) R.areas.setStyle({ opacity: OP }); if (R.ext) R.ext.setStyle({ fillOpacity: .65 * OP }); };
}
document.querySelectorAll('#base [data-b]').forEach(b => b.onclick = () => setBase(b.dataset.b));
$('blay').onclick = () => { const h = $('lay').hidden = !$('lay').hidden; $('blay').setAttribute('aria-expanded', String(!h)); };
$('whole').onclick = () => FIT && fit(FIT);
document.addEventListener('click', async e => {     // with an access code, files are fetched with the code first
  const a = e.target.closest('a[download]'); if (!a || !CFG.access_code) return; e.preventDefault();
  const r = await fetch(a.href, { headers: hdr() }); if (!r.ok) return; const x = document.createElement('a'), o = URL.createObjectURL(await r.blob()); x.href = o; x.download = decodeURIComponent(a.href.split('/').pop()); x.click(); setTimeout(() => URL.revokeObjectURL(o), 5000);
});
let RZ; addEventListener('resize', () => { clearTimeout(RZ); RZ = setTimeout(() => { map.invalidateSize({ animate: false }); tidy(); }, 150); });
addEventListener('hashchange', route);
document.addEventListener('DOMContentLoaded', async () => {
  try { CFG = await api('api/config'); } catch (e) { /* the home page says so */ }
  const S = CFG.states; if (CFG.overture_release) $('g-rel').textContent = day(CFG.overture_release);
  if (S.length) $('g-files').textContent = 'In use now: ' + S.map(s => `${s.state} (${day(s.date)})`).join(', ') + '.';
  route();
});
