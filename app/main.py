"""TA Generator web service: upload an MLoS (export or checkout), pick LGAs, get a gridded TA.

Runs generate_ta.py for each job (one at a time), streams its progress, serves the map and downloads.
Uploads and results are deleted after RETAIN_HOURS.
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
from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.environ.get('TA_DATA', '/data')
JOBS = os.path.join(DATA, 'jobs')
WARDS = os.environ.get('TA_WARDS', os.path.join(DATA, 'eha_wards.gpkg'))              # default: eHA admin boundaries
WARDS_GRID3 = os.environ.get('TA_WARDS_GRID3', os.path.join(DATA, 'wards.gpkg'))       # GRID3 Operational Wards v4.0
GRID3_LABEL = 'GRID3 NGA – Operational Wards v4.0 (Oct 2026)'
CACHE = os.path.join(DATA, 'building_cache')
ACCESS_CODE = os.environ.get('TA_ACCESS_CODE', '')
MAX_MB = int(os.environ.get('TA_MAX_MB', '1024'))
MAX_LGAS = int(os.environ.get('TA_MAX_LGAS', '8'))
RETAIN_HOURS = float(os.environ.get('TA_RETAIN_HOURS', '2'))
OK_EXT = {'.sqlite', '.db', '.gpkg', '.csv', '.xlsx'}
os.makedirs(JOBS, exist_ok=True); os.makedirs(CACHE, exist_ok=True)
sys.path.insert(0, HERE)
import generate_ta as gt  # noqa: E402

app = FastAPI(title='TA Generator', docs_url=None, redoc_url=None)
from fastapi.middleware.gzip import GZipMiddleware  # noqa: E402
app.add_middleware(GZipMiddleware, minimum_size=2000)
RUN_LOCK = threading.Semaphore(1)

# Progress steps: (key, label, log line that marks it done)
STEPS = [
    ('read', 'Read MLoS', 'Settlements used:'),
    ('areas', 'Generating Voronoi polygons', 'Settlement areas:'),
    ('bldg', 'Latest building data', 'Buildings in the LGAs:'),
    ('types', 'Settlement extents (GRID3)', 'Types:'),
    ('grid', 'Generating grids (TA)', 'Grid cells:'),
    ('checks', 'Checks', 'Built-up areas:'),
    ('write', 'Outputs', 'Done in'),
]


def jdir(jid):
    if not re.fullmatch(r'[0-9a-f]{32}', jid or ''):
        raise HTTPException(404, 'Not found')
    d = os.path.join(JOBS, jid)
    if not os.path.isdir(d):
        raise HTTPException(404, 'This job has expired or does not exist. Please upload again.')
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
        elif request.method == 'POST' and re.match(r'^/api/upload/[^/]+/(settlements|mlos)/finish$', path):
            threading.Thread(target=analytics.record, args=(request, 'upload'), daemon=True).start()
        elif request.method == 'POST' and path == '/api/db/mlos':
            threading.Thread(target=analytics.record, args=(request, 'dbmlos'), daemon=True).start()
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


import tadb
BOUNDARIES = os.environ.get('TA_BOUNDARIES_LABEL', 'eHA admin boundaries (4 Dec 2026)')
BOUNDARIES_SOURCE = 'https://drive.google.com/drive/u/2/folders/1FHaphQfQDfzWGVfH0GoMCz5vdUu0KIR3'   # admin_boundary_04122026.sqlite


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
    db = []
    if tadb.enabled():
        try:
            db = tadb.mlos_states()
        except Exception as e:
            print('database MLoS list unavailable:', e, flush=True)
    return {'access_code': bool(ACCESS_CODE), 'max_mb': MAX_MB, 'max_lgas': MAX_LGAS, 'retain_hours': RETAIN_HOURS,
            'overture_release': overture_release(), 'db_mlos': db, 'db': tadb.enabled()}


class DbMlosReq(BaseModel):
    state: str


@app.post('/api/db/mlos')
def db_mlos(r: DbMlosReq):
    """Start a job from the current MLoS stored in omar_data (no upload)."""
    if not tadb.enabled():
        raise HTTPException(404, 'No database link.')
    known = {s['state']: s for s in tadb.mlos_states()}
    if r.state not in known:
        raise HTTPException(400, 'No MLoS in the database for this state.')
    jid = uuid.uuid4().hex; d = os.path.join(JOBS, jid); os.makedirs(d)
    path = os.path.join(d, 'input.csv')
    try:
        tadb.export_mlos(r.state, path)
        info = inspect_settlements(path)
    except Exception as e:
        shutil.rmtree(d, ignore_errors=True)
        raise HTTPException(400, f'Could not read the database MLoS: {e}')
    s = known[r.state]
    info.update(job=jid, filename=f"{s['file'] or 'MLoS'} (database, loaded {s['loaded']})", size_mb=0, source='database')
    if info.get('state'):
        info['buildings'] = start_prefetch(info['state'])
    jwrite(d, 'upload.json', dict(info, path=path))
    jwrite(d, 'status.json', {'status': 'uploaded', 'created': time.time()})
    return info


# ------------------------------------------------------------------ upload (chunked, optionally gzipped) + inspect
# The page gzips the file in the browser and sends it in pieces (< Cloudflare's 100 MB request limit).
KINDS = {'mlos': ('input', MLOS_EXT := {'.sqlite', '.db', '.gpkg', '.csv', '.xlsx', '.zip'}),
         'bounds': ('bounds', {'.gpkg', '.geojson', '.json', '.zip', '.shp', '.kml', '.sqlite'}),
         'dip': ('dip', {'.xlsx', '.csv', '.zip'})}


# ------------------------------------------------------------------ DIP (daily implementation plan)
def _k(s):
    return re.sub(r'[^a-z0-9]', '', str(s).lower())


def read_dip(path):
    """A DIP (standard or live) -> DataFrame with eha_guid, lga_name, ward_name, settlement_name, latitude,
    longitude, planned. Raises ValueError if it does not look like a DIP."""
    if path.lower().endswith('.csv'):
        d = pd.read_csv(path, dtype=str)
    else:
        x = pd.ExcelFile(path)
        sh = next((s for s in x.sheet_names if s.strip().lower() == 'dip'), None) or \
             next((s for s in x.sheet_names if 'dip' in s.lower()), None) or x.sheet_names[0]
        d = pd.read_excel(x, sh, dtype=str)
    cols = {_k(c): c for c in d.columns}
    def col(*names):
        return next((cols[_k(n)] for n in names if _k(n) in cols), None)
    c = dict(guid=col('eha_guid', 'guid', 'ehaguid'), lga=col('lga_name', 'lga names', 'lga'), ward=col('ward_name', 'ward'),
             sett=col('settlement_name', 'settlement name', 'settlement'), lat=col('latitude', 'lat'),
             lon=col('longitude', 'lon', 'long'), planned=next((v for k, v in cols.items() if k.startswith('planned')), None),
             team=col('team_code', 'team code'))
    if not (c['sett'] and c['lga'] and c['planned']):
        raise ValueError('not a DIP (needs settlement name, LGA and a planned column)')
    out = pd.DataFrame({'eha_guid': d[c['guid']] if c['guid'] else None,
                        'lga_name': d[c['lga']].astype(str).str.strip(),
                        'ward_name': d[c['ward']].astype(str).str.strip() if c['ward'] else '',
                        'settlement_name': d[c['sett']].astype(str).str.strip(),
                        'latitude': pd.to_numeric(d[c['lat']], errors='coerce') if c['lat'] else None,
                        'longitude': pd.to_numeric(d[c['lon']], errors='coerce') if c['lon'] else None,
                        'planned': d[c['planned']].astype(str).str.strip().str.capitalize() if c['planned'] else 'Yes'})
    out = out[out.settlement_name.notna() & (out.settlement_name.str.lower() != 'nan')]
    return out


def is_dip(path):
    if not path.lower().endswith(('.xlsx', '.csv')):
        return False
    try:
        read_dip(path)
        return True
    except Exception:
        return False


def dip_as_settlements(path, d):
    """DIP used on its own: its planned settlements (with coordinates) become the settlement list."""
    dp = read_dip(path)
    n = len(dp)
    pl = dp[dp.planned == 'Yes'] if (dp.planned == 'Yes').any() else dp
    pl = pl[pl.latitude.notna() & pl.longitude.notna() & (pl.latitude != 0) & (pl.longitude != 0)]
    if pl.empty:
        raise ValueError('the DIP has no planned settlements with coordinates')
    csv = os.path.join(d, 'dip_settlements.csv')
    pl.drop(columns='planned').to_csv(csv, index=False)
    return csv, {'source': 'dip', 'dip_rows': n, 'dip_planned': int(len(pl))}


def inspect_dip(d, path):
    """DIP used as a clip over the uploaded MLoS: match planned settlements to MLoS ids (eHA GUID, else names)."""
    up = jread(d, 'upload.json')
    if not up:
        raise ValueError('upload the MLoS first')
    dp = read_dip(path)
    m = gt.read_table(up['path'], None)
    cols = m.columns
    cid = gt.pick(cols, None, ['eha_guid', 'globalid', 'g', 'settlement_id', 'id', 'mlos_id'], 'id', False)
    if not cid:
        raise ValueError('the MLoS has no settlement id (eha_guid) to match the DIP to')
    cl = gt.pick(cols, None, ['lga_name', 'lga', 'l'], 'lga'); cw = gt.pick(cols, None, ['ward_name', 'ward', 'w'], 'ward')
    cn = gt.pick(cols, None, ['settlement_name', 'settlement', 'name', 'n'], 'name')
    ids = m[cid].astype(str)
    by_guid = {s.lower(): s for s in ids}
    key = m[cl].map(_k) + '|' + m[cw].map(_k) + '|' + m[cn].map(_k)
    by_name = key.to_frame('k').assign(i=ids.values).drop_duplicates('k', keep=False).set_index('k').i.to_dict()   # unique names only
    def match(r):
        g = str(r.eha_guid).strip().lower() if pd.notna(r.eha_guid) else ''
        if g in by_guid:
            return by_guid[g]
        return by_name.get(_k(r.lga_name) + '|' + _k(r.ward_name) + '|' + _k(r.settlement_name))
    dp['mlos_id'] = [match(r) for r in dp.itertuples()]
    planned = dp[dp.planned == 'Yes'] if (dp.planned == 'Yes').any() else dp
    found = planned[planned.mlos_id.notna()]
    open(os.path.join(d, 'dip_ids.txt'), 'w', encoding='utf-8').write('\n'.join(found.mlos_id.unique()))
    miss = planned[planned.mlos_id.isna()]
    lgas = found.lga_name.value_counts().to_dict()
    return {'dip_rows': int(len(dp)), 'planned': int(len(planned)), 'matched': int(found.mlos_id.nunique()),
            'not_found': int(len(miss)), 'not_found_names': [f'{r.settlement_name} ({r.ward_name}, {r.lga_name})' for r in miss.head(12).itertuples()],
            'lgas': lgas}


class StartReq(BaseModel):
    kind: str
    filename: str
    size: int
    gzip: bool = False
    job: str | None = None
    as_dip: bool = False             # the user chose DIP as the settlement input


@app.post('/api/upload/start')
def upload_start(r: StartReq):
    if r.kind not in KINDS:
        raise HTTPException(400, 'Unknown upload')
    ext = os.path.splitext(r.filename)[1].lower()
    if ext not in KINDS[r.kind][1]:
        raise HTTPException(400, {'mlos': 'Upload the MLoS or DIP (.csv, .xlsx), an MLoS checkout (.sqlite) or a .zip of one.',
                                  'dip': 'Upload the DIP as .xlsx or .csv.'}.get(r.kind, 'Upload boundaries as .gpkg, .geojson or a zipped shapefile (.zip).'))
    if r.size > MAX_MB * 1024 * 1024:
        raise HTTPException(413, f'File is over {MAX_MB} MB.')
    if r.kind == 'mlos':
        jid = uuid.uuid4().hex; d = os.path.join(JOBS, jid); os.makedirs(d)
        jwrite(d, 'status.json', {'status': 'uploading', 'created': time.time()})
    else:
        jid = r.job; d = jdir(jid)
    jwrite(d, f'{r.kind}_part.json', {'filename': r.filename, 'ext': ext, 'gzip': r.gzip, 'size': r.size, 'as_dip': r.as_dip})
    open(os.path.join(d, f'{r.kind}.part'), 'wb').close()
    return {'job': jid}


@app.put('/api/upload/{jid}/{kind}')
async def upload_chunk(jid: str, kind: str, request: Request, offset: int = 0):
    d = jdir(jid)
    if kind not in KINDS:
        raise HTTPException(400, 'Unknown upload')
    p = os.path.join(d, f'{kind}.part')
    if not os.path.exists(p):
        raise HTTPException(400, 'Upload not started')
    if os.path.getsize(p) != offset:
        raise HTTPException(409, f'Expected offset {os.path.getsize(p)}')
    body = await request.body()
    if os.path.getsize(p) + len(body) > MAX_MB * 1024 * 1024:
        raise HTTPException(413, f'File is over {MAX_MB} MB.')
    with open(p, 'ab') as f:
        f.write(body)
    return {'received': os.path.getsize(p)}


def unpack(d, kind):
    """part file -> final file (gunzip if needed, unzip a .zip to the file inside)."""
    import gzip
    meta = jread(d, f'{kind}_part.json')
    part = os.path.join(d, f'{kind}.part')
    base, ext = KINDS[kind][0], meta['ext']
    raw = os.path.join(d, base + '_raw' + ext)
    if meta['gzip']:
        with gzip.open(part, 'rb') as src, open(raw, 'wb') as dst:
            shutil.copyfileobj(src, dst, 1 << 20)
        os.remove(part)
    else:
        os.replace(part, raw)
    for f in os.listdir(d):                         # replace any earlier upload of this kind
        if f.startswith(base + '.') or (f.startswith(base + '_x')):
            p = os.path.join(d, f)
            shutil.rmtree(p, ignore_errors=True) if os.path.isdir(p) else os.remove(p)
    if ext != '.zip':
        final = os.path.join(d, base + ext); os.replace(raw, final); return final
    xdir = os.path.join(d, base + '_x'); os.makedirs(xdir, exist_ok=True)
    with zipfile.ZipFile(raw) as z:
        for m in z.infolist():
            name = os.path.normpath(m.filename)
            if m.is_dir() or name.startswith('..') or os.path.isabs(name):
                continue
            target = os.path.join(xdir, name)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with z.open(m) as s, open(target, 'wb') as t:
                shutil.copyfileobj(s, t, 1 << 20)
    os.remove(raw)
    want = ['.sqlite', '.db', '.gpkg', '.csv', '.xlsx'] if kind == 'mlos' else ['.gpkg', '.shp', '.geojson', '.json', '.kml']
    found = [os.path.join(r, f) for r, _, fs in os.walk(xdir) for f in fs if not f.startswith(('.', '__'))]
    for e in want:
        hit = [f for f in found if f.lower().endswith(e)]
        if hit:
            return max(hit, key=os.path.getsize)
    raise ValueError('the .zip has no ' + ('MLoS file' if kind == 'mlos' else 'boundary file') + ' inside')


@app.post('/api/upload/{jid}/{kind}/finish')
def upload_finish(jid: str, kind: str):
    d = jdir(jid)
    if kind not in KINDS:
        raise HTTPException(400, 'Unknown upload')
    meta = jread(d, f'{kind}_part.json')
    try:
        path = unpack(d, kind)
        extra = {}
        if kind == 'mlos' and meta.get('as_dip'):    # a DIP on its own: its planned settlements are the list
            path, extra = dip_as_settlements(path, d)
        info = inspect_settlements(path) if kind == 'mlos' else inspect_dip(d, path) if kind == 'dip' else inspect_bounds(d, path)
        info.update(extra)
    except Exception as e:
        if kind == 'mlos':
            shutil.rmtree(d, ignore_errors=True)
        raise HTTPException(400, f"Could not read this file{' as an MLoS or DIP' if kind == 'mlos' else ' as a DIP' if kind == 'dip' else ' as boundaries'}: {e}")
    info.update(job=jid, filename=meta['filename'], size_mb=round(meta['size'] / 1e6, 1))
    if kind == 'mlos' and info.get('state'):
        info['buildings'] = start_prefetch(info['state'])     # 'ready' or 'downloading'
    jwrite(d, f'{kind}.json', dict(info, path=path))
    if kind == 'mlos':
        jwrite(d, 'upload.json', dict(info, path=path))
        jwrite(d, 'status.json', {'status': 'uploaded', 'created': time.time()})
    return info


def mlos_points(d):
    up = jread(d, 'upload.json')
    df = gt.read_table(up['path'], None)
    cols = df.columns
    cx = gt.pick(cols, None, ['longitude', 'lon', 'long', 'x'], 'lon', False)
    cy = gt.pick(cols, None, ['latitude', 'lat', 'y'], 'lat', False)
    if cx and cy:
        x = pd.to_numeric(df[cx], errors='coerce'); y = pd.to_numeric(df[cy], errors='coerce')
    else:
        g = df.to_crs(4326).geometry if df.crs else df.geometry; x, y = g.x, g.y
    ok = x.notna() & y.notna() & (x != 0) & (y != 0)
    return gpd.GeoDataFrame(geometry=gpd.points_from_xy(x[ok], y[ok]), crs=4326)


def text_fields(g):
    return [c for c in g.columns if c != 'geometry' and
            (pd.api.types.is_string_dtype(g[c]) or pd.api.types.is_object_dtype(g[c]) or pd.api.types.is_integer_dtype(g[c]))]


def inspect_bounds(d, path, lga_field=None, ward_field=None):
    g = gpd.read_file(path)
    if g.crs is None:
        g = g.set_crs(4326)
    g = g[g.geometry.notna() & ~g.geometry.is_empty].to_crs(4326)
    if not g.geom_type.isin(['Polygon', 'MultiPolygon']).any():
        raise ValueError('it has no polygons')
    fields = text_fields(g)
    lf = lga_field or gt.pick(g.columns, None, ['lga', 'lga_name', 'lganame', 'adm2_en', 'adm2_name', 'lga_nm'], 'lga', False)
    wf = ward_field if ward_field is not None else gt.pick(g.columns, None, ['ward', 'ward_name', 'wardname', 'adm3_en', 'adm3_name', 'ward_nm'], 'ward', False)
    out = {'fields': fields, 'lga_field': lf, 'ward_field': wf or '', 'features': int(len(g)),
           'bbox': [float(v) for v in g.total_bounds]}
    keep = [c for c in (lf, wf) if c]
    m = g[keep + ['geometry']].copy()
    m['geometry'] = shapely.set_precision(shapely.simplify(m.geometry.values, 0.0002, preserve_topology=True), 1e-5)
    m.columns = [{lf: 'lga', wf: 'ward'}.get(c, c) for c in m.columns]
    with open(os.path.join(d, 'bounds_map.json'), 'w') as f:
        f.write(m.to_json(drop_id=True))
    if lf:
        pts = mlos_points(d)
        lg = g[[lf, 'geometry']].copy(); lg[lf] = lg[lf].astype(str).str.strip()
        j = gpd.sjoin(pts, lg, predicate='within', how='left')
        cnt = j[lf].value_counts()
        names = sorted(lg[lf].dropna().unique())
        out['lgas'] = [{'name': n, 'n': int(cnt.get(n, 0))} for n in names if n and n.lower() != 'nan']
        out['outside'] = int(j[lf].isna().sum())
    return out


@app.get('/api/jobs/{jid}/bounds')
def bounds_fields(jid: str, lga_field: str, ward_field: str = ''):
    d = jdir(jid)
    b = jread(d, 'bounds.json')
    if not b:
        raise HTTPException(404, 'No boundaries uploaded')
    info = inspect_bounds(d, b['path'], lga_field, ward_field)
    b.update(info); jwrite(d, 'bounds.json', b)
    return {k: v for k, v in b.items() if k != 'path'}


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
            g = gpd.read_file(gpkg, layer='possible_missing_settlements')
            g = g.to_crs(4326); g['lon'] = g.geometry.x.round(6); g['lat'] = g.geometry.y.round(6)
            t = g.drop(columns='geometry')
        t.to_csv(out, index=False, encoding='utf-8-sig')
    return FileResponse(out, media_type='text/csv', filename=os.path.basename(out))


@app.get('/api/jobs/{jid}/bounds/map')
def bounds_map(jid: str):
    p = os.path.join(jdir(jid), 'bounds_map.json')
    if not os.path.exists(p):
        raise HTTPException(404, 'No boundaries uploaded')
    return FileResponse(p, media_type='application/json')


@app.delete('/api/jobs/{jid}/dip')
def dip_remove(jid: str):
    d = jdir(jid)
    for f in os.listdir(d):
        if f.startswith('dip') and f != 'dip_settlements.csv':
            os.remove(os.path.join(d, f))
    return {'ok': True}


@app.delete('/api/jobs/{jid}/bounds')
def bounds_remove(jid: str):
    d = jdir(jid)
    for f in os.listdir(d):
        if f.startswith('bounds'):
            p = os.path.join(d, f); shutil.rmtree(p, ignore_errors=True) if os.path.isdir(p) else os.remove(p)
    return {'ok': True}


def inspect_settlements(path):
    df = gt.read_table(path, None)
    cols = df.columns
    lga = gt.pick(cols, None, ['lga_name', 'lga', 'l'], 'lga', False)
    if not lga:
        raise ValueError('no LGA column (lga_name)')
    has_xy = gt.pick(cols, None, ['longitude', 'lon', 'x'], 'lon', False) and gt.pick(cols, None, ['latitude', 'lat', 'y'], 'lat', False)
    if not has_xy and not (isinstance(df, gpd.GeoDataFrame) and df.geometry.notna().any()):
        raise ValueError('no coordinates (latitude / longitude)')
    if not gt.pick(cols, None, ['settlement_name', 'settlement', 'name'], 'name', False):
        raise ValueError('no settlement_name column')
    st = gt.pick(cols, None, ['state_name', 'state'], 'state', False)
    hab = gt.pick(cols, None, ['habitational_status'], 'hab', False)
    ab = int(df[hab].astype(str).str.lower().isin(['abandoned', 'uninhabited']).sum()) if hab else 0
    counts = df[lga].astype(str).str.strip().value_counts().sort_index()
    bbox = None
    try:
        if has_xy:
            x = pd.to_numeric(df[gt.pick(cols, None, ['longitude', 'lon', 'x'], 'lon', False)], errors='coerce')
            y = pd.to_numeric(df[gt.pick(cols, None, ['latitude', 'lat', 'y'], 'lat', False)], errors='coerce')
        else:
            g = df.to_crs(4326).geometry if df.crs else df.geometry
            x, y = g.x, g.y
        ok = x.between(2, 15) & y.between(4, 14.5)          # inside Nigeria: ignore bad points
        if ok.any():
            bbox = [float(x[ok].min()), float(y[ok].min()), float(x[ok].max()), float(y[ok].max())]
    except Exception:
        pass
    state = df[st].dropna().astype(str).str.strip().mode().iat[0] if st and df[st].notna().any() else None
    state_from = 'state_name column' if state else None
    if not state and bbox:                       # no state column: take the state most settlements fall in
        try:
            S = gpd.read_file(os.path.join(HERE, 'static', 'admin', 'states.json'))
            p = gpd.GeoDataFrame(geometry=gpd.points_from_xy(x[ok], y[ok]), crs=4326).sample(min(2000, int(ok.sum())), random_state=1)
            j = gpd.sjoin(p, S.set_crs(4326, allow_override=True), predicate='within')
            if len(j):
                state, state_from = j['state'].mode().iat[0], 'location of the settlements'
        except Exception:
            pass
    # the boundary file's spelling of the state (so wards and LGAs match)
    try:
        names = [s['state'] for s in json.load(open(os.path.join(HERE, 'static', 'admin', 'index.json')))]
        state = next((n for n in names if gt.norm(pd.Series([n]))[0] == gt.norm(pd.Series([state]))[0]), state) if state else None
    except Exception:
        pass
    return {
        'bbox': bbox, 'state_from': state_from,
        'state': state,
        'settlements': int(len(df)), 'abandoned': ab,
        'checkout': path.endswith(('.sqlite', '.db')),
        'lgas': [{'name': k, 'n': int(v)} for k, v in counts.items() if k and k.lower() != 'nan'],
    }


# ------------------------------------------------------------------ run
class RunReq(BaseModel):
    lgas: list[str]
    builtup_cell: int = 50            # GTS SOP
    small_cell: int = 100
    hamlet_cell: int = 100
    own_bounds: bool = False
    boundary: str = 'eha'            # 'eha' or 'grid3'
    use_dip: bool = False            # clip the TA to the settlements planned in the uploaded DIP
    missing: str = 'include'         # possible missing settlements: 'include' in the TA or 'exclude'
    building_source: str = 'overture'  # SOP step 9 buildings: 'google' (Google Open Buildings v3) or 'overture'


@app.post('/api/jobs/{jid}/run')
def run(jid: str, req: RunReq):
    d = jdir(jid)
    up = jread(d, 'upload.json')
    st = jread(d, 'status.json', {})
    if not up:
        raise HTTPException(400, 'Upload an MLoS first.')
    if st.get('status') in ('queued', 'running'):
        raise HTTPException(409, 'Already running.')
    src = up
    if req.own_bounds:
        src = jread(d, 'bounds.json')
        if not src or not src.get('lga_field'):
            raise HTTPException(400, 'Choose the LGA field of your boundaries.')
    names = {l['name'] for l in src['lgas']}
    lgas = [l for l in req.lgas if l in names]
    if not lgas:
        raise HTTPException(400, 'Choose at least one LGA.')
    if len(lgas) > MAX_LGAS:
        raise HTTPException(400, f'Choose up to {MAX_LGAS} LGAs per run.')
    for v in (req.builtup_cell, req.small_cell, req.hamlet_cell):
        if not 25 <= v <= 500:
            raise HTTPException(400, 'Cell sizes must be between 25 and 500 m.')
    out = os.path.join(d, 'out'); shutil.rmtree(out, ignore_errors=True); os.makedirs(out)
    jwrite(d, 'status.json', {'status': 'queued', 'created': st.get('created', time.time()), 'lgas': lgas,
                              'queued_at': time.time()})
    threading.Thread(target=worker, args=(jid, d, up, lgas, req), daemon=True).start()
    return {'ok': True}


def _run_event(kind, up, lgas, st):
    s = st.get('stats') or {}
    analytics.record(None, kind, {'state': up.get('state'), 'lgas': lgas,
                                  'cells': s.get('Distinct squares') or s.get('Grid cells (per settlement)'),
                                  'minutes': round(((st.get('ended') or time.time()) - (st.get('started') or time.time())) / 60, 1)})


def safe(s):
    return re.sub(r'[^A-Za-z0-9]+', '_', s).strip('_') or 'TA'


def worker(jid, d, up, lgas, req):
    ev = PREFETCH.get(up.get('state'))
    if ev and not ev.is_set():                       # the state's buildings are still downloading: wait, don't download twice
        st = jread(d, 'status.json'); st.update(waiting_buildings=True); jwrite(d, 'status.json', st)
        ev.wait(timeout=3600)
    with RUN_LOCK:
        st = jread(d, 'status.json'); st.pop('waiting_buildings', None)
        st.update(status='running', started=time.time()); jwrite(d, 'status.json', st)
        name = safe((up.get('state') or 'TA') + '_' + '_'.join(lgas)) [:80] + '_TA'
        gpkg = os.path.join(d, 'out', name + '.gpkg')
        cmd = [sys.executable, '-u', os.path.join(HERE, 'generate_ta.py'),
               '--settlements', up['path'], '--lgas', *lgas,
               '--buildings-cache', CACHE, '--out', gpkg,
               '--builtup-cell', str(req.builtup_cell), '--small-cell', str(req.small_cell), '--hamlet-cell', str(req.hamlet_cell)]
        if req.own_bounds:
            b = jread(d, 'bounds.json')
            cmd += ['--wards', b['path'], '--wards-lga-col', b['lga_field']]
            if b.get('ward_field'):
                cmd += ['--wards-ward-col', b['ward_field']]
        else:
            cmd += ['--wards', WARDS_GRID3 if req.boundary == 'grid3' else db_wards()]
        cmd += ['--missing', 'exclude' if req.missing == 'exclude' else 'include']
        cmd += ['--building-source', 'google' if req.building_source == 'google' else 'overture']
        if req.use_dip and os.path.exists(os.path.join(d, 'dip_ids.txt')):
            cmd += ['--keep-ids', os.path.join(d, 'dip_ids.txt')]
            if up.get('state'):
                cmd += ['--state', up['state']]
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
                      boundaries=('own: ' + jread(d, 'bounds_part.json', {}).get('filename', 'upload')) if req.own_bounds
                      else GRID3_LABEL if req.boundary == 'grid3' else BOUNDARIES)
            jwrite(d, 'status.json', st)
            _run_event('done', up, lgas, st)
            if tadb.enabled():                       # keep a copy of the result in omar_data (schema ta)
                try:
                    b = jread(d, 'bounds.json') if req.own_bounds else None
                    st['db_run'] = tadb.save_run({
                        'state': up.get('state'), 'lgas': lgas, 'mlos_source': up.get('source', 'upload'),
                        'mlos_file': up.get('filename'),
                        'boundaries': st['boundaries'],
                        'building_release': str((st['stats'] or {}).get('Building data') or overture_release()),
                        'cells': (req.builtup_cell, req.small_cell, req.hamlet_cell), 'stats': st['stats']}, gpkg)
                except Exception as e:
                    st['db_error'] = f'Not saved to the database: {e}'
                    print('save_run failed:', e, flush=True)
                jwrite(d, 'status.json', st)
        except Exception as e:
            st.update(status='failed', error=str(e), ended=time.time()); jwrite(d, 'status.json', st)
        # the MLoS stays until the job expires (RETAIN_HOURS) so more LGAs can be run from one upload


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
            'files': st.get('files'), 'lgas': st.get('lgas'), 'upload': {k: v for k, v in up.items() if k != 'path'},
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


# ------------------------------------------------------------------ whole-state building download on upload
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
