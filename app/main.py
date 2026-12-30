"""TA Generator web service: pick a state and its LGAs, get a gridded TA made from the eHA MLoS checkout.

Runs generate_ta.py for each job (one at a time), streams its progress, serves the map and downloads.
Results are deleted after RETAIN_HOURS.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
import zipfile

import geopandas as gpd
import pandas as pd
import shapely
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.environ.get('TA_DATA', '/data')
JOBS = os.path.join(DATA, 'jobs')
WARDS = os.environ.get('TA_WARDS', os.path.join(DATA, 'eha_wards.gpkg'))              # default: eHA admin boundaries
CACHE = os.path.join(DATA, 'building_cache')
ACCESS_CODE = os.environ.get('TA_ACCESS_CODE', '')
MAX_LGAS = int(os.environ.get('TA_MAX_LGAS', '8'))
RETAIN_HOURS = float(os.environ.get('TA_RETAIN_HOURS', '2'))
MAX_WAITING = int(os.environ.get('TA_MAX_WAITING', '8'))          # runs allowed to wait in line
CELLS = (50, 100, 100)                                             # Built-up, Small Settlement, Hamlet: fixed by the GTS SOP
os.makedirs(JOBS, exist_ok=True); os.makedirs(CACHE, exist_ok=True)
sys.path.insert(0, HERE)
import generate_ta as gt  # noqa: E402

app = FastAPI(title='TA Generator', docs_url=None, redoc_url=None)
from fastapi.middleware.gzip import GZipMiddleware  # noqa: E402
app.add_middleware(GZipMiddleware, minimum_size=2000)
RUN_LOCK = threading.Semaphore(1)

# Progress steps: (key, label, log line that marks it done)
STEPS = [
    ('read', 'Read the checkout', 'Settlements used:'),
    ('areas', 'Draw the settlement areas', 'Settlement areas:'),
    ('bldg', 'Get the latest buildings', 'Buildings in the LGAs:'),
    ('types', 'Get the settlement extents', 'Types:'),
    ('grid', 'Make the grid cells', 'Grid cells:'),
    ('checks', 'Check the result', 'Built-up areas:'),
    ('write', 'Save the files', 'Done in'),
]


def jdir(jid):
    if not re.fullmatch(r'[0-9a-f]{32}', jid or ''):
        raise HTTPException(404, 'Not found')
    d = os.path.join(JOBS, jid)
    if not os.path.isdir(d):
        raise HTTPException(404, 'This job has expired or does not exist. Please make it again.')
    return d


def jread(d, name, default=None):
    p = os.path.join(d, name)
    return json.load(open(p)) if os.path.exists(p) else default


def jwrite(d, name, obj):
    tmp = os.path.join(d, name + '.tmp')
    json.dump(obj, open(tmp, 'w')); os.replace(tmp, os.path.join(d, name))


@app.middleware('http')
async def access(request: Request, call_next):
    if ACCESS_CODE and request.url.path.startswith('/api/') and request.url.path not in ('/api/config', '/api/hit'):
        if request.headers.get('x-access-code', '') != ACCESS_CODE:
            return JSONResponse({'detail': 'Access code needed'}, status_code=401)
    resp = await call_next(request)
    path = request.url.path
    if path in ('/', '/index.html'):                 # browsers always check for a new version of the page after a deploy
        resp.headers['Cache-Control'] = 'no-cache'
    if resp.status_code == 200 and request.method in ('GET', 'POST'):      # usage analytics (anonymous)
        if request.method == 'GET' and path in ('/', '/index.html'):
            threading.Thread(target=analytics.record, args=(request, 'view'), daemon=True).start()
        elif request.method == 'GET' and (m := re.match(r'^/api/jobs/[^/]+/(file|csv)/([^/]+)$', path)):
            name = m.group(2)
            kind = ('csv:' + name) if m.group(1) == 'csv' else next(
                (k for k in ('gridded_ta', 'voronoi_ta', '.zip', '.gpkg', '.xlsx') if k in name), 'file').strip('.')
            threading.Thread(target=analytics.record, args=(request, 'download', kind), daemon=True).start()
    return resp


import analytics  # noqa: E402


@app.post('/api/hit')
async def hit(request: Request):
    """Tab opens from the page (Guide, Analytics)."""
    try:
        k = (await request.json()).get('kind')
    except Exception:
        k = None
    if k in ('guide', 'analytics'):
        threading.Thread(target=analytics.record, args=(request, k), daemon=True).start()
    return {'ok': True}


@app.get('/api/analytics')
def analytics_api(days: int = 30):
    return analytics.stats(max(7, min(days, 365)))


_REL = {'v': None, 't': 0}


def overture_release():
    if time.time() - _REL['t'] > 3600:          # look up at most once an hour
        _REL['t'] = time.time()
        try:
            _REL['v'] = gt.latest_overture_release(required=False) or _REL['v']
        except Exception:
            pass
    return _REL['v']


import checkouts
import tadb
BOUNDARIES = os.environ.get('TA_BOUNDARIES_LABEL', 'eHA admin boundaries (4 Dec 2026)')


def db_wards():
    """Ward boundaries from PostGIS (spatial.grid3_ward_v4_0) when the database link is on, else the file."""
    if tadb.enabled():
        try:
            return tadb.export_wards(os.path.join(DATA, 'wards_from_db.gpkg')) or WARDS
        except Exception as e:
            print('database wards unavailable, using file:', e, flush=True)
    return WARDS


@app.get('/api/config')
def config():
    states, _ = checkouts.load()
    return {'access_code': bool(ACCESS_CODE), 'max_lgas': MAX_LGAS, 'retain_hours': RETAIN_HOURS,
            'overture_release': overture_release(), 'states': states, 'boundaries': BOUNDARIES}


@app.get('/api/points')
def points():
    """Every settlement position in the checkouts, for the dots on the map (no names)."""
    return Response(checkouts.load()[1], media_type='application/octet-stream', headers={'Cache-Control': 'no-cache'})


@app.get('/api/jobs/{jid}/buildings')
def job_buildings(jid: str):
    """The Overture buildings used for this run (from the cache), as a flat [x, y, x, y, ...] list."""
    d = jdir(jid)
    out = os.path.join(d, 'out', 'buildings.json')
    if not os.path.exists(out):
        st = jread(d, 'status.json', {})
        if st.get('status') != 'done':
            raise HTTPException(404, 'No result yet')
        gpkg = os.path.join(d, 'out', st['files']['gpkg'])
        x0, y0, x1, y1 = gpd.read_file(gpkg, layer='settlement_areas').to_crs(4326).total_bounds
        rel = str(st.get('stats', {}).get('Building data', '')).split(' ')[0]
        df = cached_buildings(st, x0, y0, x1, y1)
        mask = lga_mask(gpkg)
        if mask is not None:                       # only the buildings inside the chosen LGAs
            df = df[shapely.contains_xy(mask, df.x.values, df.y.values)]
        flat = df[['x', 'y']].round(5).to_numpy().ravel().tolist()
        with open(out, 'w') as fh:
            json.dump({'release': rel, 'n': len(df), 'xy': flat}, fh, separators=(',', ':'))
    return FileResponse(out, media_type='application/json')


CSV_KINDS = {'buildings', 'grid_cells', 'settlement_areas', 'possible_missing'}


def cached_buildings(st, x0, y0, x1, y1):
    if str(st.get('stats', {}).get('Building source', '')).startswith('Google'):     # the run used Google Open Buildings
        class _A: buildings_cache = CACHE
        df, note = gt.read_google(_A, (x0, y0, x1, y1))
        if df is None:
            raise HTTPException(404, note)
        return df[df.area_m2 >= 10] if 'area_m2' in df.columns else df
    rel = str(st.get('stats', {}).get('Building data', '')).split(' ')[0]
    hits = []
    for f in os.listdir(CACHE):
        m = CACHE_RE.match(f)
        if m:
            b = tuple(map(float, m.groups()[1:]))
            if b[0] <= x0 and b[1] <= y0 and b[2] >= x1 and b[3] >= y1:
                hits.append((m.group(1) == rel, -(b[2] - b[0]) * (b[3] - b[1]), f))
    if not hits:
        raise HTTPException(404, 'Building data for this area is no longer cached')
    p = os.path.join(CACHE, max(hits)[2])
    df = pd.read_parquet(p, filters=[('x', '>=', x0), ('x', '<=', x1), ('y', '>=', y0), ('y', '<=', y1)])
    df = df[[c for c in ('x', 'y', 'area_m2', 'source') if c in df.columns]]
    return df[df.area_m2 >= 10] if 'area_m2' in df.columns else df


@app.get('/api/jobs/{jid}/csv/{kind}')
def job_csv(jid: str, kind: str):
    """CSV behind each result card (no geometry; lon/lat of the centre instead)."""
    d = jdir(jid)
    if kind not in CSV_KINDS:
        raise HTTPException(404, 'Unknown table')
    st = jread(d, 'status.json', {})
    if st.get('status') != 'done':
        raise HTTPException(404, 'No result yet')
    base = os.path.splitext(st['files']['gpkg'])[0]
    out = os.path.join(d, 'out', f'{base}_{kind}.csv')
    if not os.path.exists(out):
        gpkg = os.path.join(d, 'out', st['files']['gpkg'])

        def centre(g):
            c = g.to_crs(g.estimate_utm_crs()).centroid.to_crs(4326) if g.crs and g.crs.is_geographic else g.centroid.to_crs(4326)
            g = g.copy(); g['lon'] = c.x.round(6); g['lat'] = c.y.round(6)
            return g

        if kind == 'buildings':
            areas = gpd.read_file(gpkg, layer='settlement_areas')
            cells = gpd.read_file(gpkg, layer='grid_cells')[['grid_id', 'geometry']]
            a4 = areas.to_crs(4326)
            df = cached_buildings(st, *a4.total_bounds)
            b = gpd.GeoDataFrame(df, geometry=gpd.points_from_xy(df.x, df.y), crs=4326).to_crs(areas.crs)
            b = gpd.sjoin(b, areas[['settlement_id', 'settlement_name', 'ward', 'lga', 'geometry']], predicate='within').drop(columns='index_right')
            b = b[~b.index.duplicated()]
            b = gpd.sjoin(b, cells.to_crs(areas.crs), predicate='within', how='left').drop(columns='index_right')
            b = b[~b.index.duplicated()]
            b = b.rename(columns={'x': 'lon', 'y': 'lat'})
            b['area_m2'] = b.area_m2.round(1)
            t = b.drop(columns='geometry')
            t.insert(0, 'building_no', range(1, len(t) + 1))
        elif kind == 'grid_cells':
            g = centre(gpd.read_file(gpkg, layer='grid_cells'))
            t = g.drop(columns='geometry')
            front = [c for c in ('grid_id', 'square_id', 'settlement_id', 'settlement_name', 'ward', 'lga', 'stype', 'cell_m', 'buildings', 'lon', 'lat') if c in t.columns]
            t = t[front + [c for c in t.columns if c not in front]]
        elif kind == 'settlement_areas':
            t = gpd.read_file(gpkg, layer='settlement_areas').drop(columns='geometry')
        else:
            if 'possible_missing_settlements' in gpd.list_layers(gpkg).name.values:
                g = gpd.read_file(gpkg, layer='possible_missing_settlements').to_crs(4326)
                g['lon'] = g.geometry.x.round(6); g['lat'] = g.geometry.y.round(6)
                t = g.drop(columns='geometry')
            else:                                    # none found: the layer is not written, so give the headings only
                t = pd.DataFrame(columns=['buildings', 'dist_to_settlement_m', 'ward', 'lga', 'lon', 'lat'])
        t.to_csv(out, index=False, encoding='utf-8-sig')
    return FileResponse(out, media_type='text/csv', filename=os.path.basename(out))


# ------------------------------------------------------------------ run
class RunReq(BaseModel):
    state: str                       # state code, e.g. AD
    lgas: list[str]


START_LOCK = threading.Lock()
ACTIVE = set()                       # jobs running or waiting


@app.post('/api/run')
def run(req: RunReq):
    """Make a TA from the state's current checkout."""
    s = checkouts.get(req.state)
    if not s:
        raise HTTPException(400, 'There is no checkout for this state.')
    names = {l['name'] for l in s['lgas']}
    lgas = [l for l in dict.fromkeys(req.lgas) if l in names]
    if not lgas:
        raise HTTPException(400, 'Choose at least one LGA.')
    if len(lgas) > MAX_LGAS:
        raise HTTPException(400, f'Choose up to {MAX_LGAS} LGAs per run.')
    jid = uuid.uuid4().hex
    with START_LOCK:
        if len(ACTIVE) > MAX_WAITING:
            raise HTTPException(429, 'Many Target Areas are waiting to be made. Please try again in a few minutes.')
        ACTIVE.add(jid)
    try:
        d = os.path.join(JOBS, jid); os.makedirs(d)
        up = {'state': s['state'], 'code': s['code'], 'settlements': s['settlements'], 'filename': s['file'], 'date': s['date'],
              'source': 'checkout', 'path': os.path.join(checkouts.DIR, s['file'])}
        jwrite(d, 'upload.json', up)
        now = time.time()
        jwrite(d, 'status.json', {'status': 'queued', 'created': now, 'lgas': lgas, 'queued_at': now})
        start_prefetch(s['state'])
        threading.Thread(target=worker, args=(jid, d, up, lgas), daemon=True).start()
    except Exception:
        ACTIVE.discard(jid)
        raise
    return {'job': jid}


def _run_event(kind, up, lgas, st):
    s = st.get('stats') or {}
    analytics.record(None, kind, {'state': up.get('state'), 'lgas': lgas,
                                  'cells': s.get('Distinct squares') or s.get('Grid cells (per settlement)'),
                                  'minutes': round(((st.get('ended') or time.time()) - (st.get('started') or time.time())) / 60, 1)})


def safe(s):
    return re.sub(r'[^A-Za-z0-9]+', '_', s).strip('_') or 'TA'


def worker(jid, d, up, lgas):
    try:
        make(jid, d, up, lgas)
    finally:
        ACTIVE.discard(jid)


def make(jid, d, up, lgas):
    ev = PREFETCH.get(up.get('state'))
    if ev and not ev.is_set():                       # the state's buildings are still downloading: wait, don't download twice
        st = jread(d, 'status.json'); st.update(waiting_buildings=True); jwrite(d, 'status.json', st)
        ev.wait(timeout=3600)
    with RUN_LOCK:
        st = jread(d, 'status.json'); st.pop('waiting_buildings', None)
        st.update(status='running', started=time.time()); jwrite(d, 'status.json', st)
        name = safe((up.get('state') or 'TA') + '_' + '_'.join(lgas)) [:80] + '_TA'
        os.makedirs(os.path.join(d, 'out'), exist_ok=True)
        gpkg = os.path.join(d, 'out', name + '.gpkg')
        cmd = [sys.executable, '-u', os.path.join(HERE, 'generate_ta.py'),
               '--settlements', up['path'], '--lgas', *lgas,
               '--buildings-cache', CACHE, '--out', gpkg,
               '--builtup-cell', str(CELLS[0]), '--small-cell', str(CELLS[1]), '--hamlet-cell', str(CELLS[2]),
               '--wards', db_wards(), '--missing', 'include', '--building-source', 'overture']
        log = open(os.path.join(d, 'log.txt'), 'w', encoding='utf-8')
        try:
            p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding='utf-8',
                                 env={**os.environ, 'PYTHONIOENCODING': 'utf-8'})
            for line in p.stdout:
                log.write(line); log.flush()
            p.wait()
            log.close()
            if p.returncode != 0:
                text = open(os.path.join(d, 'log.txt'), encoding='utf-8').read()
                err = [l for l in text.splitlines() if l.startswith('ERROR')] or text.strip().splitlines()[-1:]
                st.update(status='failed', error=(err[-1] if err else 'Failed').replace('ERROR: ', ''), ended=time.time())
                jwrite(d, 'status.json', st); _run_event('failed', up, lgas, st); return
            build_map(d, gpkg)
            z = os.path.join(d, 'out', name + '.zip')
            with zipfile.ZipFile(z, 'w', zipfile.ZIP_DEFLATED) as zf:
                for f in os.listdir(os.path.join(d, 'out')):
                    if f.endswith(('.gpkg', '.xlsx', '_ta.sqlite')):
                        zf.write(os.path.join(d, 'out', f), f)
            files = {'gpkg': name + '.gpkg', 'xlsx': name + '_summary.xlsx', 'zip': name + '.zip'}
            for k in ('gridded_ta', 'voronoi_ta'):                 # SOP deliverables (Gridded TA SOP, section 9)
                if os.path.exists(os.path.join(d, 'out', f'{name}_{k}.sqlite')):
                    files[k] = f'{name}_{k}.sqlite'
            st.update(status='done', ended=time.time(),
                      stats=json.load(open(os.path.splitext(gpkg)[0] + '_stats.json')),
                      files=files,
                      boundaries=BOUNDARIES)
            jwrite(d, 'status.json', st)
            _run_event('done', up, lgas, st)
            if tadb.enabled():                       # keep a copy of the result in omar_data (schema ta)
                try:
                    st['db_run'] = tadb.save_run({
                        'state': up.get('state'), 'lgas': lgas, 'mlos_source': up['source'],
                        'mlos_file': up.get('filename'),
                        'boundaries': st['boundaries'],
                        'building_release': str((st['stats'] or {}).get('Building data') or overture_release()),
                        'cells': CELLS, 'stats': st['stats']}, gpkg)
                except Exception as e:
                    st['db_error'] = f'Not saved to the database: {e}'
                    print('save_run failed:', e, flush=True)
                jwrite(d, 'status.json', st)
        except Exception as e:
            st.update(status='failed', error=str(e), ended=time.time()); jwrite(d, 'status.json', st)


def lga_mask(gpkg):
    """Outline of the chosen LGAs (EPSG:4326), or None for older runs."""
    try:
        return shapely.make_valid(gpd.read_file(gpkg, layer='lga_boundary').to_crs(4326).union_all())
    except Exception:
        return None


def build_map(d, gpkg):
    """Compact GeoJSON for the web map (coordinates rounded to ~0.1 m), clipped to the chosen LGAs."""
    out = {}
    mask = lga_mask(gpkg)
    P = ['set_population', 'set_target']
    for layer, cols in [('settlement_areas', ['settlement_name', 'ward', 'lga', 'stype', 'buildings', 'grid_cells'] + P),
                        ('grid_cells', ['cell_m', 'buildings', 'settlement_name', 'ward', 'lga', 'stype'] + P),
                        ('settlement_points', ['settlement_name', 'ward', 'lga', 'stype', 'buildings'] + P),
                        ('possible_missing_settlements', ['buildings', 'dist_to_settlement_m', 'ward', 'lga']),
                        ('settlement_extents', ['type', 'lga'])]:
        try:
            g = gpd.read_file(gpkg, layer=layer)
        except Exception:
            continue
        g = g[[c for c in cols if c in g.columns] + ['geometry']].to_crs(4326)
        if mask is not None and len(g):
            if g.geom_type.isin(['Point', 'MultiPoint']).all():
                g = g[g.within(mask)]
            else:
                g = gpd.clip(g, mask)
                g = g[g.geom_type.isin(['Polygon', 'MultiPolygon']) & ~g.is_empty]
        g['geometry'] = shapely.set_precision(g.geometry.values, 1e-6)
        out[layer] = json.loads(g.to_json(drop_id=True))
    with open(os.path.join(d, 'out', 'map.json'), 'w') as f:
        json.dump(out, f, separators=(',', ':'))


@app.get('/api/jobs/{jid}')
def status(jid: str):
    d = jdir(jid)
    st = jread(d, 'status.json', {})
    up = jread(d, 'upload.json', {})
    logp = os.path.join(d, 'log.txt')
    lines = open(logp, encoding='utf-8').read().splitlines() if os.path.exists(logp) else []
    steps, started = [], st.get('status') in ('running', 'done', 'failed')
    for i, (key, label, marker) in enumerate(STEPS):
        hit = next((l for l in lines if marker in l), None)
        steps.append({'key': key, 'label': label, 'done': hit is not None,
                      'detail': hit.split('] ', 1)[-1].replace(marker, '').strip(' :') if hit else ''})
    if started and st.get('status') == 'running':
        nxt = next((s for s in steps if not s['done']), None)
        if nxt:
            nxt['active'] = True
            if nxt['key'] == 'bldg':
                msg = next((l.split('] ', 1)[-1] for l in reversed(lines) if 'Overture' in l or 'Downloading' in l), '')
                nxt['detail'] = msg[:140]
    if st.get('status') == 'queued':
        st['waiting'] = True
    return {'status': st.get('status'), 'error': st.get('error'), 'steps': steps, 'stats': st.get('stats'),
            'files': st.get('files'), 'lgas': st.get('lgas'), 'boundaries': st.get('boundaries'), 'upload': {k: v for k, v in up.items() if k != 'path'},
            'waiting_buildings': bool(st.get('waiting_buildings')),
            'elapsed': round(time.time() - st['started']) if st.get('started') and st.get('status') == 'running' else None}


@app.get('/api/jobs/{jid}/map')
def jmap(jid: str):
    p = os.path.join(jdir(jid), 'out', 'map.json')
    if not os.path.exists(p):
        raise HTTPException(404, 'Not ready')
    return FileResponse(p, media_type='application/json')


@app.get('/api/jobs/{jid}/file/{name}')
def jfile(jid: str, name: str):
    d = jdir(jid)
    files = (jread(d, 'status.json', {}).get('files') or {}).values()
    if name not in files:
        raise HTTPException(404, 'Not found')
    return FileResponse(os.path.join(d, 'out', name), filename=name)


# ------------------------------------------------------------------ housekeeping
def cleaner():
    while True:
        cut = time.time() - RETAIN_HOURS * 3600
        for j in os.listdir(JOBS):
            p = os.path.join(JOBS, j)
            try:
                st = jread(p, 'status.json', {}) or {}
                last = max(os.path.getmtime(p), st.get('created', 0), st.get('ended', 0))
                if last < cut and st.get('status') not in ('running', 'queued'):
                    shutil.rmtree(p, ignore_errors=True)
            except OSError:
                pass
        time.sleep(300)


threading.Thread(target=cleaner, daemon=True).start()
threading.Thread(target=checkouts.load, daemon=True).start()        # ready before the first visitor


# ------------------------------------------------------------------ scheduled building-data updates
# Overture releases monthly (mid-month). A once-a-day look costs one small web request; the download itself
# happens only when a new monthly release appears, so building data is refreshed once a month.
UPDATE_HOURS = float(os.environ.get('TA_UPDATE_HOURS', '24'))
CACHE_RE = re.compile(r'overture_buildings_(.+?)_(-?[\d.]+)_(-?[\d.]+)_(-?[\d.]+)_(-?[\d.]+)\.parquet$')


def refresh_buildings():
    """When Overture publishes a new release, re-download every cached area with it and drop old copies."""
    latest = gt.latest_overture_release(required=False)
    if not latest:
        return 'offline'
    files = [(m.group(1), tuple(map(float, m.groups()[1:])), f)
             for f in os.listdir(CACHE) if (m := CACHE_RE.match(f))]
    for bbox in sorted({b for r, b, f in files if r != latest} - {b for r, b, f in files if r == latest}):
        path = os.path.join(CACHE, f'overture_buildings_{latest}_{bbox[0]:.3f}_{bbox[1]:.3f}_{bbox[2]:.3f}_{bbox[3]:.3f}.parquet')
        with RUN_LOCK:                                  # never at the same time as a user's run
            try:
                gt.download_overture(bbox, latest, path)
            except BaseException as e:                  # download_overture may sys.exit
                print('refresh failed', bbox, e, flush=True)
                continue
    now = [(m.group(1), tuple(map(float, m.groups()[1:]))) for x in os.listdir(CACHE) if (m := CACHE_RE.match(x))]
    with RUN_LOCK:                                      # old releases now covered by the latest one
        for r, b, f in files:
            if r != latest and any(r2 == latest and b2[0] <= b[0] and b2[1] <= b[1] and b2[2] >= b[2] and b2[3] >= b[3]
                                   for r2, b2 in now):
                try:
                    os.remove(os.path.join(CACHE, f))
                except OSError:
                    pass
    _REL.update(v=latest, t=time.time())
    return latest


# ------------------------------------------------------------------ whole-state building download when a run starts
PREFETCH = {}                       # state -> threading.Event (set when its download has finished)
PREFETCH_LOCK = threading.Lock()    # one state download at a time


def state_bbox(state):
    import math
    S = gpd.read_file(os.path.join(HERE, 'static', 'admin', 'states.json')).set_crs(4326, allow_override=True)
    g = S[S.state.str.lower() == str(state).lower()]
    if g.empty:
        return None
    x0, y0, x1, y1 = g.total_bounds
    return (math.floor((x0 - 0.01) * 1000) / 1000, math.floor((y0 - 0.01) * 1000) / 1000,
            math.ceil((x1 + 0.01) * 1000) / 1000, math.ceil((y1 + 0.01) * 1000) / 1000)


def cache_covers(bbox, release, tol=0.0):
    """A cached file of this release covers bbox (allowing tol degrees short on each side)."""
    for f in os.listdir(CACHE):
        m = CACHE_RE.match(f)
        if m and m.group(1) == release:
            b = tuple(map(float, m.groups()[1:]))
            if b[0] <= bbox[0] + tol and b[1] <= bbox[1] + tol and b[2] >= bbox[2] - tol and b[3] >= bbox[3] - tol:
                return True
    return False


def start_prefetch(state):
    ev = PREFETCH.get(state)
    if ev and not ev.is_set():
        return 'downloading'
    rel = overture_release()
    bbox = state_bbox(state)
    if not rel or not bbox or cache_covers(bbox, rel, tol=0.05):
        return 'ready'
    ev = PREFETCH[state] = threading.Event()

    def run():
        try:
            with PREFETCH_LOCK:
                if not cache_covers(bbox, rel, tol=0.05):
                    path = os.path.join(CACHE, f'overture_buildings_{rel}_{bbox[0]:.3f}_{bbox[1]:.3f}_{bbox[2]:.3f}_{bbox[3]:.3f}.parquet')
                    print(f'prefetch {state} {rel}', flush=True)
                    gt.download_overture(bbox, rel, path)
        except BaseException as e:                        # download_overture may sys.exit
            print('prefetch failed', state, e, flush=True)
        finally:
            ev.set()
    threading.Thread(target=run, daemon=True).start()
    return 'downloading'


@app.get('/api/buildings/{state}')
def buildings_status(state: str):
    ev = PREFETCH.get(state)
    return {'state': state, 'status': 'downloading' if ev and not ev.is_set() else 'ready'}


def updater():
    time.sleep(120)
    while True:
        try:
            print('building data check:', refresh_buildings(), flush=True)
        except Exception as e:
            print('building data check failed:', e, flush=True)
        time.sleep(UPDATE_HOURS * 3600)


threading.Thread(target=updater, daemon=True).start()
app.mount('/', StaticFiles(directory=os.path.join(HERE, 'static'), html=True), name='static')
