r"""Generate a gridded Target Area (TA) for GTS coverage tracking, for any state and LGA(s).

Method:
  1. Settlement areas: each settlement point gets the land closest to it (Voronoi),
     cut at its LGA boundary.
  2. Settlement type: taken from the settlement list if it has one; otherwise from the
     number of buildings within 500 m (<60 Hamlet, 60-909 Small Settlement Area,
     >=910 Built-up Area).
  3. Grid cells: a square cell wherever there is at least 1 building, 50 m in Built-up
     Areas and 100 m everywhere else (GTS SOP), cut at the settlement area. A settlement
     left with no cell (no buildings in its area) gets one 100 m "Fallback" cell centred
     on its point (GTS SOP), so every settlement has at least one cell.
  4. Checks: built-up areas (buildings < 50 m apart) more than 2 km from their
     settlement point with 10+ buildings are flagged as possible missing settlements.
  5. Optional: compare an existing TA (e.g. the national one) to the same buildings and
     report buildings with no cell, by ward and settlement (the "TA gap").

Usage:
  python generate_ta.py --settlements <MLoS checkout .sqlite, or any settlement list>
                        --wards <ward boundaries> [--lgas <LGA> ...] --out <output.gpkg>

  --settlements  an MLoS checkout is read directly (current settlements; Abandoned left out);
                 the state is taken from it. CSV/Excel/GPKG lists also work.
  --wards        any ward polygon file with LGA and ward names, e.g. the national GRID3
                 operational wards GPKG (covers every state)
  Buildings      every run checks Overture Maps for its latest release and downloads it
                 if the copy in building_cache\ is older (or use --buildings <own file>).
  Add  --existing-ta <TA file> --existing-grid-layer <layer> [--existing-area-layer <layer>]
       to also measure the gap in an existing TA (e.g. national's).

Outputs: <out>.gpkg (layers settlement_points, settlement_areas, grid_cells,
builtup_areas, possible_missing_settlements, and existing_ta_gap_buildings when
comparing) and <out>_summary.xlsx (Summary, By ward, By settlement, Issues, and gap
sheets when comparing).
"""
import argparse
import json
import os
import sys
import time

import numpy as np
import pandas as pd
import geopandas as gpd
import shapely
from shapely.geometry import MultiPoint, box

if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8')

BUILTUP, SMALL, HAMLET = 'Built-up Area', 'Small Settlement Area', 'Hamlet'


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def norm(s):
    return s.astype(str).str.strip().str.casefold().str.replace(r'[\s\-_\']+', ' ', regex=True)


def pick(cols, wanted, candidates, label, required=True):
    """Return the column to use: the one passed, or the first candidate found."""
    if wanted:
        if wanted not in cols:
            sys.exit(f"ERROR: column '{wanted}' (for {label}) not found. Columns: {list(cols)}")
        return wanted
    low = {str(c).lower(): c for c in cols}
    for c in candidates:
        if c in low:
            return low[c]
    if required:
        sys.exit(f"ERROR: no {label} column found; pass --{label}-col. Columns: {list(cols)}")
    return None


def classify(t):
    """Map a settlement type label to Built-up / Small Settlement / Hamlet, or None."""
    if t is None or (isinstance(t, float) and np.isnan(t)):
        return None
    s = str(t).strip().lower()
    if 'built' in s or 'urban' in s:
        return BUILTUP
    if 'small' in s:
        return SMALL
    if 'hamlet' in s:
        return HAMLET
    return None


# ---------------------------------------------------------------- inputs
MLOS_VIEW = 'master_list_settlement_update_view'   # current settlements in an MLoS checkout


def read_table(path, layer):
    ext = os.path.splitext(path)[1].lower()
    if ext in ('.csv', '.txt'):
        return pd.read_csv(path)
    if ext in ('.xlsx', '.xls'):
        return pd.read_excel(path, sheet_name=layer or 0)
    if layer is None and ext in ('.sqlite', '.db', '.gpkg'):
        import pyogrio
        names = [n for n, _ in pyogrio.list_layers(path)]
        if MLOS_VIEW in names:
            layer = MLOS_VIEW
            log(f'MLoS checkout: reading {MLOS_VIEW} (current version of each settlement)')
    df = gpd.read_file(path, layer=layer)
    if 'trunk_rev_end' in df.columns:      # versioned MLoS table: keep current rows only
        df = df[df.trunk_rev_end.isna()]
    return df


def read_settlements(a, issues):
    df = read_table(a.settlements, a.settlements_layer)
    cols = df.columns
    c_id = pick(cols, a.id_col, ['eha_guid', 'globalid', 'g', 'settlement_id', 'id', 'mlos_id'], 'id', False)
    c_name = pick(cols, a.name_col, ['settlement_name', 'settlement', 'name', 'n'], 'name')
    c_ward = pick(cols, a.ward_col, ['ward_name', 'ward', 'w'], 'ward')
    c_lga = pick(cols, a.lga_col, ['lga_name', 'lga', 'l'], 'lga')
    c_type = pick(cols, a.type_col, ['settlement_type', 'type_final', 'stype', 'type'], 'type', False)
    c_lon = pick(cols, a.lon_col, ['longitude', 'lon', 'long', 'x'], 'lon', False)
    c_lat = pick(cols, a.lat_col, ['latitude', 'lat', 'y'], 'lat', False)
    has_geom = isinstance(df, gpd.GeoDataFrame) and df.geometry.notna().any()
    if not has_geom and not (c_lon and c_lat):
        sys.exit('ERROR: settlements need a geometry or longitude/latitude columns (--lon-col/--lat-col).')
    out = pd.DataFrame({
        'settlement_id': df[c_id].astype(str) if c_id else [f'S{i + 1:05d}' for i in range(len(df))],
        'settlement_name': df[c_name].astype(str).str.strip(),
        'ward': df[c_ward].astype(str).str.strip(),
        'lga': df[c_lga].astype(str).str.strip(),
        'type_given': df[c_type] if c_type else None,
    })
    if not c_id:
        log('No settlement id column: ids S00001... were made up. Pass --id-col to keep your own ids.')
    if has_geom:
        g = df.to_crs(4326).geometry if df.crs else df.geometry
        out['lon'], out['lat'] = g.x.values, g.y.values
    else:
        out['lon'] = pd.to_numeric(df[c_lon], errors='coerce').values
        out['lat'] = pd.to_numeric(df[c_lat], errors='coerce').values
    # carried through for the SOP output files (gridded_ta / voronoi_ta)
    c_st = pick(cols, None, ['state_name', 'state', 'statename'], 'state', False)
    out['state_name'] = df[c_st].astype(str).str.strip().values if c_st else ''
    c_tg = pick(cols, None, ['set_target', 'target'], 'target', False)
    out['set_target'] = pd.to_numeric(df[c_tg], errors='coerce').values if c_tg else np.nan
    c_pp = pick(cols, None, ['set_population', 'population', 'settlement_population'], 'population', False)
    out['set_population'] = pd.to_numeric(df[c_pp], errors='coerce').values if c_pp else np.nan
    c_hab = pick(cols, None, ['habitational_status'], 'habitation', False)
    if c_hab and not a.keep_abandoned:
        ab = df[c_hab].astype(str).str.strip().str.lower().isin(['abandoned', 'uninhabited']).values
        for _, r in out[ab].iterrows():
            issues.append((r.settlement_id, r.settlement_name, r.ward, r.lga, 'Abandoned in MLoS: left out'))
        out, df = out[~ab], df[~ab]
    c_state = pick(cols, None, ['state_name', 'state', 'statename'], 'state', False)
    if c_state and not a.state:
        states = df[c_state].dropna().astype(str).str.strip().value_counts()
        if len(states):
            a.state = states.index[0]
            a.state_auto = True      # soft: ignored if the boundary file has no matching state
            log(f'State from the settlement list: {a.state}')
    bad = out.lon.isna() | out.lat.isna() | (out.lon == 0) | (out.lat == 0)
    for _, r in out[bad].iterrows():
        issues.append((r.settlement_id, r.settlement_name, r.ward, r.lga, 'No coordinates: left out'))
    out = out[~bad]
    dup_id = out.settlement_id.duplicated(keep='first')
    for _, r in out[dup_id].iterrows():
        issues.append((r.settlement_id, r.settlement_name, r.ward, r.lga, 'Duplicate id: later copy left out'))
    out = out[~dup_id]
    log(f'Settlements read: {len(df):,} ({c_name}, {c_ward}, {c_lga}; id={c_id}, type={c_type})')
    return gpd.GeoDataFrame(out, geometry=gpd.points_from_xy(out.lon, out.lat), crs=4326)


def read_boundaries(a):
    W = gpd.read_file(a.wards)
    if W.crs is None:
        W = W.set_crs(4326)
    W = W[W.geometry.notna() & ~W.geometry.is_empty]
    c_lga = pick(W.columns, a.wards_lga_col, ['lga', 'lga_name', 'lganame', 'adm2_en', 'adm2_name', 'lga_nm'], 'wards-lga')
    c_ward = pick(W.columns, a.wards_ward_col, ['ward', 'ward_name', 'wardname', 'adm3_en', 'adm3_name', 'ward_nm'], 'wards-ward', False)
    if not c_ward:
        log('Boundaries have no ward column: LGAs are used as the "ward" in the summary.')
        W['_ward'] = W[c_lga]; c_ward = '_ward'
    c_state = pick(W.columns, None, ['state', 'statename', 'state_name', 'adm1_en', 'adm1_name'], 'state', False)
    if a.state:
        soft = getattr(a, 'state_auto', False)
        if not c_state:
            if not soft:
                sys.exit('ERROR: --state given but the boundary file has no state column.')
        else:
            Ws = W[norm(W[c_state]) == norm(pd.Series([a.state]))[0]]
            if not Ws.empty:
                W = Ws
            elif not soft:
                sys.exit(f"ERROR: no wards for state '{a.state}'.")
            else:
                log(f"State '{a.state}' not found in the boundary file: using all of its boundaries.")
    W = W.rename(columns={c_lga: 'b_lga', c_ward: 'b_ward'})[['b_lga', 'b_ward', 'geometry']]
    W['b_lga'] = W.b_lga.astype(str).str.strip(); W['b_ward'] = W.b_ward.astype(str).str.strip()
    W['geometry'] = shapely.make_valid(W.geometry.values)
    return W


def overture_buildings(a, bbox):
    """Always check Overture for its latest release; reuse a cached download only if it is
    from that release and covers the area, otherwise download the new release."""
    import re
    cache = a.buildings_cache
    os.makedirs(cache, exist_ok=True)
    pat = re.compile(r'overture_buildings_(.+?)_(-?[\d.]+)_(-?[\d.]+)_(-?[\d.]+)_(-?[\d.]+)\.parquet$')
    cached = []
    for f in os.listdir(cache):
        m = pat.match(f)
        if m:
            rel, x0, y0, x1, y1 = m.group(1), *map(float, m.groups()[1:])
            if x0 <= bbox[0] and y0 <= bbox[1] and x1 >= bbox[2] and y1 >= bbox[3]:
                cached.append((rel, os.path.join(cache, f)))
    cached.sort()
    if a.overture_release != 'latest':
        latest, info = a.overture_release, 'release chosen with --overture-release'
    else:
        latest = latest_overture_release(required=not cached)
        info = 'latest release'
        if latest is None:
            rel, path = cached[-1]
            log(f'WARNING: could not check for a newer Overture release (offline?). Using the copy from release {rel}.')
            return path, rel, f'{rel} (could not check for newer: offline)'
    hit = [p for r, p in cached if r == latest]
    if hit:
        log(f'Buildings: Overture {latest} ({info}), already downloaded: {hit[0]}')
        return hit[0], latest, f'{latest} ({info})'
    if cached:
        log(f'Newer Overture release found: {latest} (your copy is {cached[-1][0]}). Downloading the new one.')
    path = os.path.join(cache, f'overture_buildings_{latest}_{bbox[0]:.3f}_{bbox[1]:.3f}_{bbox[2]:.3f}_{bbox[3]:.3f}.parquet')
    download_overture(bbox, latest, path)
    return path, latest, f'{latest} ({info})'


def read_buildings(a, bbox):
    """Returns (buildings dataframe, text describing the building data release)."""
    xmin, ymin, xmax, ymax = bbox
    if not a.buildings:
        src, rel, release_note = overture_buildings(a, bbox)
    else:
        src = a.buildings
        release_note = f'Own file: {os.path.basename(src)}'
        latest = latest_overture_release(required=False) if a.check_newer else None
        if latest:
            log(f'NOTE: latest Overture buildings release is {latest}. You gave your own buildings file; '
                'leave out --buildings to use the latest release.')
            release_note += f' (latest Overture release available: {latest})'
    ext = os.path.splitext(src)[1].lower()
    df = None
    if ext == '.parquet':
        import pyarrow.parquet as pq
        names = set(pq.ParquetFile(src).schema_arrow.names)
        if {'x', 'y'} <= names:     # compact cache (may be a whole state): read only the LGAs' box
            df = pd.read_parquet(src, filters=[('x', '>=', xmin), ('x', '<=', xmax), ('y', '>=', ymin), ('y', '<=', ymax)])
    if df is None:
        g = gpd.read_parquet(src) if ext == '.parquet' else gpd.read_file(src, bbox=tuple(bbox))
        g = g.to_crs(4326) if g.crs else g.set_crs(4326)
        if g.geom_type.isin(['Polygon', 'MultiPolygon']).any():
            proj = g.to_crs(g.estimate_utm_crs())
            area = proj.area.values
            c = proj.centroid.to_crs(4326)
            df = pd.DataFrame({'x': c.x.values, 'y': c.y.values, 'area_m2': area})
        else:
            df = pd.DataFrame({'x': g.geometry.x.values, 'y': g.geometry.y.values})
    df = df[(df.x >= xmin) & (df.x <= xmax) & (df.y >= ymin) & (df.y <= ymax)]
    if 'area_m2' in df.columns and a.min_building_m2 > 0:
        df = df[df.area_m2 >= a.min_building_m2]
    return df, release_note


# Google Open Buildings v3 (points), fetched per S2 level-4 tile by gob_fetch.py into the building cache
GOB = 'Google Open Buildings v3'
GOB_TILES = {   # tile corners (lon, lat) from Google's tiles.geojson
    '103': [(0, 5.0598688), (5.0598688, 5.0402527), (5.0598688, 10.5792073), (0, 10.6196553)],
    '105': [(5.0598688, 5.0402527), (10.6196553, 4.9736428), (10.6196553, 10.4417982), (5.0598688, 10.5792073)],
    '11d': [(0, 10.6196553), (5.0598688, 10.5792073), (5.0598688, 16.4739022), (0, 16.5348379)],
    '11b': [(5.0598688, 10.5792073), (10.6196553, 10.4417982), (10.6196553, 16.2667265), (5.0598688, 16.4739022)],
    '111': [(10.6196553, 10.4417982), (16.5348379, 10.1898926), (16.5348379, 15.8862624), (10.6196553, 16.2667265)],
    '10f': [(10.6196553, 4.9736428), (16.5348379, 4.8516476), (16.5348379, 10.1898926), (10.6196553, 10.4417982)],
}


def read_google(a, bbox):
    """(buildings, note) from the Google Open Buildings cache, or (None, reason) when the area is not fully cached."""
    from shapely.geometry import Polygon, box as sbox
    x0, y0, x1, y1 = bbox
    need = [t for t, c in GOB_TILES.items() if Polygon(c).intersects(sbox(x0, y0, x1, y1))]
    paths = [os.path.join(a.buildings_cache, f'google_open_buildings_v3_{t}.parquet') for t in need]
    missing = [t for t, p in zip(need, paths) if not os.path.exists(p)]
    if not need or missing:
        return None, f'{GOB} not downloaded yet for this area (tiles {", ".join(missing or ["none"])})'
    df = pd.concat([pd.read_parquet(p, columns=['x', 'y', 'area_m2'],
                                    filters=[('x', '>=', x0), ('x', '<=', x1), ('y', '>=', y0), ('y', '<=', y1)]) for p in paths],
                   ignore_index=True).drop_duplicates(['x', 'y'])
    try:
        fetched = json.load(open(paths[0] + '.json')).get('fetched', '')
    except Exception:
        fetched = ''
    df['source'] = GOB
    return df, f'{GOB} (points{", downloaded " + fetched if fetched else ""})'


def compare_sources(srcs, W, ext, g8, a, U):
    """SOP steps 9-11 for each building source on the same Voronoi x extent grid (steps 2-8 do not use buildings)."""
    Wu = W.union_all(); shapely.prepare(Wu)
    covered = g8.settlement_id.nunique()
    rows = []
    for name, df in srcs.items():
        p = gpd.GeoDataFrame(geometry=gpd.points_from_xy(df.x, df.y), crs=4326).to_crs(U)
        p = p[shapely.contains_xy(Wu, p.geometry.x.values, p.geometry.y.values)].reset_index(drop=True)
        n = len(p)
        n_ext = gpd.sjoin(p, ext[['geometry']], predicate='within').index.nunique()
        sj = gpd.sjoin(p, g8[['geometry']], predicate='within')
        sj = sj[~sj.index.duplicated()]
        cnt = sj.groupby('index_right').size()
        keep = cnt[cnt >= a.min_cell_buildings]
        setl = g8.loc[keep.index].settlement_id.nunique()
        rows.append({'source': name, 'buildings': n,
                     'in_extents': int(n_ext), 'in_extents_pct': round(100 * n_ext / max(n, 1), 1),
                     'cells': int(len(keep)), 'in_cells': int(keep.sum()), 'in_cells_pct': round(100 * keep.sum() / max(n, 1), 1),
                     'settlements_with_cells': int(setl), 'settlements_with_cells_pct': round(100 * setl / max(covered, 1), 1)})
    return rows


def latest_overture_release(required=True):
    """Newest release folder on Overture's public S3 bucket (None if offline and not required)."""
    import re
    import urllib.request
    url = 'https://overturemaps-us-west-2.s3.amazonaws.com/?list-type=2&prefix=release/&delimiter=/'
    try:
        xml = urllib.request.urlopen(url, timeout=60).read().decode()
        rels = sorted(re.findall(r'<Prefix>release/([^<]+)/</Prefix>', xml))
        if rels:
            return rels[-1]
        err = 'no releases listed'
    except Exception as e:
        err = e
    if required:
        sys.exit(f'ERROR: could not look up the latest Overture release ({err}). '
                 'Pass --overture-release, see https://docs.overturemaps.org/release/latest/')
    return None


def download_overture(bbox, release, path):
    try:
        import duckdb
    except ImportError:
        sys.exit('ERROR: --overture needs duckdb (pip install duckdb).')
    xmin, ymin, xmax, ymax = bbox
    if release == 'latest':
        release = latest_overture_release()
    log(f'Downloading Overture buildings, release {release}, bbox {xmin:.3f},{ymin:.3f},{xmax:.3f},{ymax:.3f} '
        '(can take 5-20 min) ...')
    con = duckdb.connect()
    con.execute("INSTALL spatial; LOAD spatial; INSTALL httpfs; LOAD httpfs; SET s3_region='us-west-2'; "
                "SET enable_progress_bar=false;")
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    src = f"read_parquet('s3://overturemaps-us-west-2/release/{release}/theme=buildings/type=building/*', hive_partitioning=1)"
    where = f'bbox.xmin <= {xmax} AND bbox.xmax >= {xmin} AND bbox.ymin <= {ymax} AND bbox.ymax >= {ymin}'
    tmp = path + '.part'
    for geom, srccol in (('geometry', ', sources[1].dataset AS source'), ('ST_GeomFromWKB(geometry)', ', sources[1].dataset AS source'),
                         ('geometry', ''), ('ST_GeomFromWKB(geometry)', '')):
        sql = (f"COPY (SELECT ST_X(ST_Centroid({geom})) AS x, ST_Y(ST_Centroid({geom})) AS y, "
               f"ST_Area({geom}) * 12392142400.0 * COS(RADIANS((bbox.ymin + bbox.ymax) / 2)) AS area_m2{srccol} "
               f"FROM {src} WHERE {where}) TO '{tmp.replace(chr(92), '/')}' (FORMAT PARQUET)")
        try:
            con.execute(sql)
            break
        except Exception as e:            # older/newer geometry encodings
            err = e
    else:
        sys.exit(f'ERROR: Overture download failed ({err}). Check --overture-release at '
                 'https://docs.overturemaps.org/release/latest/ (old releases are removed).')
    os.replace(tmp, path)
    log(f'Saved {path}')


# ---------------------------------------------------------------- GRID3 settlement extents (SOP step 3)
EXTENTS_URL = ('https://services3.arcgis.com/BU6Aadhn6tbBEdyk/arcgis/rest/services/'
               'GRID3_NGA_settlement_extents_v4_1/FeatureServer/0/query')
EXTENTS_LABEL = 'GRID3 NGA - Settlement Extents v4.1 (Sep 2026)'


def read_extents(a, bbox):
    """GRID3 settlement extents (type = Built-up Area / Small Settlement Area / Hamlet) for a bbox, cached on disk."""
    import glob
    import re
    import urllib.parse
    import urllib.request
    cache = a.buildings_cache
    os.makedirs(cache, exist_ok=True)
    x0, y0, x1, y1 = bbox
    for f in glob.glob(os.path.join(cache, 'grid3_extents_v4_1s_*.gpkg')):
        m = re.search(r'_v4_1s_([-\d.]+)_([-\d.]+)_([-\d.]+)_([-\d.]+)\.gpkg$', f)
        if m:
            c = tuple(map(float, m.groups()))
            if c[0] <= x0 and c[1] <= y0 and c[2] >= x1 and c[3] >= y1:
                log(f'Settlement extents: {EXTENTS_LABEL} (cached)')
                return gpd.read_file(f, bbox=bbox)
    log(f'Downloading settlement extents: {EXTENTS_LABEL} ...')
    feats, off, page = [], 0, 2000
    while True:
        q = urllib.parse.urlencode({
            'where': '1=1', 'geometry': f'{x0},{y0},{x1},{y1}', 'geometryType': 'esriGeometryEnvelope', 'inSR': 4326,
            'spatialRel': 'esriSpatialRelIntersects', 'outFields': 'extent_type,mgrs_code', 'outSR': 4326, 'orderByFields': 'fid',
            'resultOffset': off, 'resultRecordCount': page, 'f': 'geojson'})
        for attempt in range(4):
            try:
                with urllib.request.urlopen(EXTENTS_URL + '?' + q, timeout=120) as r:
                    gj = json.load(r)
                break
            except Exception as e:
                if attempt == 3:
                    sys.exit(f'ERROR: could not download the GRID3 settlement extents ({e}).')
                time.sleep(5 * (attempt + 1))
        fs = gj.get('features', [])
        feats += fs
        if len(fs) < page:
            break
        off += page
    if not feats:
        sys.exit('ERROR: no GRID3 settlement extents in this area.')
    blocks = gpd.GeoDataFrame.from_features(feats, crs=4326).rename(columns={'extent_type': 'type'})
    blocks = blocks[blocks.geometry.notna() & ~blocks.geometry.is_empty]
    # v4.1 delivers street blocks; blocks sharing an mgrs_code form one settlement extent (one polygon per extent, as in the SOP)
    ext = blocks.dissolve(['mgrs_code', 'type'], as_index=False)[['mgrs_code', 'type', 'geometry']]
    ext['geometry'] = ext.geometry.make_valid()
    log(f'Settlement extents: {len(blocks):,} GRID3 blocks merged into {len(ext):,} settlement extents (by mgrs_code)')
    path = os.path.join(cache, f'grid3_extents_v4_1s_{x0:.3f}_{y0:.3f}_{x1:.3f}_{y1:.3f}.gpkg')
    ext.to_file(path + '.part.gpkg', driver='GPKG')
    os.replace(path + '.part.gpkg', path)
    return ext


def sop_grid(a, pts, pts_all, L, W, U, issues):
    """GTS Gridded TA SOP, steps 2-11 (Templates and SOPs/Gridded_TA_SOP_GTS_Dashboard.docx)."""
    import math
    stats = {}
    # Step 2: Voronoi of every settlement in the list; regions reaching the outer frame (unbounded) are dropped
    seeds = pts_all.drop_duplicates(subset=['lon', 'lat'])
    frame = MultiPoint(list(seeds.geometry)).envelope.buffer(50000)
    vg = gpd.GeoDataFrame(geometry=list(shapely.voronoi_polygons(MultiPoint(list(seeds.geometry)), extend_to=frame).geoms), crs=U)
    unbounded = vg.geometry.intersects(frame.exterior)
    stats['Voronoi edge regions dropped (SOP step 2)'] = int(unbounded.sum())
    vg = vg[~unbounded]
    vor = gpd.sjoin(vg, pts[['settlement_id', 'settlement_name', 'ward', 'lga', 'geometry']], predicate='contains') \
             .drop(columns='index_right').reset_index(drop=True)
    # Step 3: settlement extents
    vb = vor.to_crs(4326).total_bounds if len(vor) else L.to_crs(4326).total_bounds
    lb = L.to_crs(4326).total_bounds
    bbox = (math.floor(min(vb[0], lb[0]) * 1000) / 1000, math.floor(min(vb[1], lb[1]) * 1000) / 1000,
            math.ceil(max(vb[2], lb[2]) * 1000) / 1000, math.ceil(max(vb[3], lb[3]) * 1000) / 1000)
    ext = read_extents(a, bbox).to_crs(U)
    ext['type'] = ext['type'].fillna('').astype(str)
    ext = ext.reset_index(drop=True)
    ext['ext_id'] = ext.index
    # Step 4: clip the Voronoi to the extents (each piece takes the extent type)
    vp = gpd.overlay(vor, ext[['ext_id', 'type', 'geometry']], how='intersection', keep_geom_type=True)
    # Step 5: drop pieces that no longer hold a settlement point
    chk = gpd.sjoin(vp[['geometry']], pts_all[['geometry']], predicate='intersects')
    vp = vp.loc[vp.index.isin(chk.index.unique())].reset_index(drop=True)
    # one row per settlement for the Voronoi layer (type of its largest piece)
    vp['_a'] = vp.area
    vor = vp.sort_values('_a', ascending=False).dissolve('settlement_id', aggfunc='first').reset_index().drop(columns=['_a', 'ext_id'])
    vor = vor.rename(columns={'type': 'stype'})
    log(f'Settlement areas: {len(vor):,} Voronoi polygons clipped to settlement extents '
        f"({stats['Voronoi edge regions dropped (SOP step 2)']:,} unbounded edge regions dropped)")
    return vp, vor, ext, bbox, stats


def sop_cells(a, pts, vp, ext, ball, U, issues, stats):
    """SOP steps 6-11: fishnet per extent, x Voronoi, >= 300 m2, >= 2 buildings, fallback, ids."""
    size = lambda ty: a.builtup_cell if ty == BUILTUP else (a.small_cell if ty == SMALL else a.hamlet_cell)
    # Step 6: fishnet over each extent polygon that holds a settlement piece, clipped to the extent
    used = ext[ext.ext_id.isin(set(vp.ext_id))]
    parts = []
    for r in used.itertuples():
        s = size(r.type)
        x0, y0, x1, y1 = r.geometry.bounds
        X, Y = np.meshgrid(np.arange(x0, x1, s), np.arange(y0, y1, s))
        X, Y = X.ravel(), Y.ravel()
        shapely.prepare(r.geometry)
        g = shapely.intersection(shapely.box(X, Y, X + s, Y + s), r.geometry)
        k = ~shapely.is_empty(g)
        parts.append(pd.DataFrame({'ext_id': r.ext_id, 'cell_m': s, 'cx': X[k].round(2), 'cy': Y[k].round(2), 'geometry': g[k]}))
    fish = gpd.GeoDataFrame(pd.concat(parts, ignore_index=True), geometry='geometry', crs=U) if parts else \
        gpd.GeoDataFrame({'ext_id': [], 'cell_m': [], 'cx': [], 'cy': []}, geometry=[], crs=U)
    # Step 7: intersect the grid with the (clipped) Voronoi pieces
    grid = gpd.overlay(fish, vp[['ext_id', 'settlement_id', 'settlement_name', 'ward', 'lga', 'type', 'geometry']],
                       how='intersection', keep_geom_type=True)
    grid = grid[grid.ext_id_1 == grid.ext_id_2].drop(columns=['ext_id_2']).rename(columns={'ext_id_1': 'ext_id'}) \
        if 'ext_id_1' in grid.columns else grid
    n7 = len(grid)
    # Step 8: drop pieces under 300 m2
    grid = grid[grid.area >= a.min_cell_m2].copy()
    stats['Cells removed: under 300 m2 (SOP step 8)'] = n7 - len(grid)
    g8 = grid[['settlement_id', 'geometry']].copy()          # after step 8: the grid every building source is counted on
    # Step 9: count building centroids per cell; keep cells with 2+ buildings
    sj = gpd.sjoin(ball[['geometry']], grid[['geometry']], predicate='intersects')
    grid['buildings'] = grid.index.map(sj.groupby('index_right').size()).fillna(0).astype(int)
    n8 = len(grid)
    grid = grid[grid.buildings >= a.min_cell_buildings].copy()
    stats['Cells removed: fewer than 2 buildings (SOP step 9)'] = n8 - len(grid)
    grid['cell_source'] = 'Extent'
    grid = grid.rename(columns={'type': 'stype'})
    # Step 10: settlements with no Voronoi coverage get a 100 m cell centred on the point
    covered = set(vp.settlement_id)
    nob = pts[~pts.settlement_id.isin(covered)]
    if len(nob):
        fs, half = a.fallback_cell, a.fallback_cell / 2
        fx, fy = nob.geometry.x.values - half, nob.geometry.y.values - half
        fb = gpd.GeoDataFrame({'ext_id': -1, 'cell_m': fs, 'cx': fx.round(2), 'cy': fy.round(2),
                               'settlement_id': nob.settlement_id.values, 'settlement_name': nob.settlement_name.values,
                               'ward': nob.ward.values, 'lga': nob.lga.values, 'stype': 'Fallback', 'buildings': 0,
                               'cell_source': 'Fallback'}, geometry=shapely.box(fx, fy, fx + fs, fy + fs), crs=U)
        grid = pd.concat([grid, fb], ignore_index=True)
        for _, r in nob.iterrows():
            issues.append((r.settlement_id, r.settlement_name, r.ward, r.lga,
                           f'No Voronoi coverage (outside the settlement extents or on the edge): one {fs} m Fallback cell (SOP step 10)'))
    nocell = pts[pts.settlement_id.isin(covered) & ~pts.settlement_id.isin(grid.settlement_id)]
    for _, r in nocell.iterrows():
        issues.append((r.settlement_id, r.settlement_name, r.ward, r.lga, 'All its cells removed by SOP steps 8-9 (no cell)'))
    stats['Settlements with no cell after SOP steps 8-9'] = len(nocell)
    # Step 11: ids (settlement id + 5-digit number) and centroids
    grid = gpd.GeoDataFrame(grid, geometry='geometry', crs=U).sort_values(['settlement_id', 'cy', 'cx'], ascending=[True, False, True]) \
              .reset_index(drop=True)
    grid['grid_id'] = grid.settlement_id.astype(str) + '_' + (grid.groupby('settlement_id').cumcount() + 1).astype(str).str.zfill(5)
    grid['square_id'] = 'SQ' + (grid.groupby(['ext_id', 'cell_m', 'cx', 'cy'], sort=True).ngroup() + 1).astype(str).str.zfill(6)
    grid['cell_m'] = grid.cell_m.astype(int)
    return grid, nob, g8


# ---------------------------------------------------------------- build
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--settlements', required=True, help='Settlement points: CSV/XLSX with lon/lat, or GPKG/SHP/GeoJSON/SQLite')
    ap.add_argument('--settlements-layer', help='Layer/sheet in the settlements file')
    for c in ('id', 'name', 'ward', 'lga', 'type', 'lon', 'lat'):
        ap.add_argument(f'--{c}-col', help=f'Settlement {c} column (found automatically if left out)')
    ap.add_argument('--wards', required=True, help='Ward boundaries (e.g. GRID3 operational wards GPKG)')
    ap.add_argument('--wards-lga-col'); ap.add_argument('--wards-ward-col')
    ap.add_argument('--state', help='State name, to pick the right LGAs from a national wards file')
    ap.add_argument('--lgas', nargs='+', help='LGAs to build (default: every LGA in the settlement list)')
    src = ap.add_mutually_exclusive_group()
    src.add_argument('--buildings', help='Your own buildings file instead of Overture: parquet with x, y '
                     '(and area_m2), or any polygon/point file')
    src.add_argument('--overture', action='store_true',
                     help='Use Overture Maps buildings (this is the default; kept for older commands)')
    ap.add_argument('--overture-release', default='latest',
                    help='Overture release, e.g. 2026-12-16.0 (default: check for and use the latest one)')
    ap.add_argument('--buildings-cache', default=os.path.join(os.path.dirname(os.path.abspath(__file__)), 'building_cache'),
                    help='Folder for downloaded buildings (default: building_cache next to this script)')
    ap.add_argument('--no-check-newer', dest='check_newer', action='store_false',
                    help='With --buildings: skip the check for a newer Overture release')
    ap.add_argument('--keep-abandoned', action='store_true', help='Keep settlements marked Abandoned in the MLoS')
    ap.add_argument('--min-building-m2', type=float, default=10, help='Drop buildings smaller than this (default 10)')
    ap.add_argument('--builtup-cell', type=int, default=50, help='Cell size in Built-up Areas, m (default 50, GTS SOP)')
    ap.add_argument('--small-cell', type=int, default=100, help='Cell size in Small Settlement Areas, m (default 100)')
    ap.add_argument('--hamlet-cell', type=int, default=100, help='Cell size in Hamlets, m (default 100)')
    ap.add_argument('--keep-ids', help='Text file with one settlement id per line (e.g. eHA GUIDs of the settlements '
                                       'planned in the DIP): areas are still made from every settlement, but the TA '
                                       'output keeps only these settlements')
    ap.add_argument('--missing', choices=['include', 'exclude'], default='include',
                    help='Possible missing settlements: include their buildings in the TA (cells under the nearest '
                         'settlement, default) or exclude them (no cells; still listed for checking)')
    ap.add_argument('--fallback-cell', type=int, default=100,
                    help='Size of the Fallback cell put on a settlement left with no cell, m (default 100, GTS SOP)')
    ap.add_argument('--type-radius', type=float, default=500, help='Radius for the building-count type rule, m')
    ap.add_argument('--type-cuts', type=int, nargs=2, default=[60, 910], metavar=('SMALL_FROM', 'BUILTUP_FROM'))
    ap.add_argument('--builtup-gap', type=float, default=50, help='Buildings closer than this form one built-up area, m')
    ap.add_argument('--missing-km', type=float, default=2, help='Flag built-up areas farther than this from their settlement point')
    ap.add_argument('--missing-min-buildings', type=int, default=10)
    ap.add_argument('--existing-ta', help='Existing TA file to measure its gap (e.g. national TA GPKG)')
    ap.add_argument('--existing-grid-layer', help='Grid cell layer in --existing-ta')
    ap.add_argument('--existing-area-layer', help='Settlement area layer in --existing-ta (optional)')
    ap.add_argument('--method', choices=['sop', 'buildings'], default='sop',
                    help='sop (default): GTS Gridded TA SOP, 12 steps, with GRID3 settlement extents; '
                         'buildings: older building-led method')
    ap.add_argument('--building-source', choices=['google', 'overture'], default='overture',
                    help='SOP buildings: overture (Overture Maps; default) or google (Google Open Buildings v3, once downloaded with gob_fetch.py)')
    ap.add_argument('--min-cell-m2', type=float, default=300, help='SOP step 8: drop cell pieces under this area (default 300)')
    ap.add_argument('--min-cell-buildings', type=int, default=2, help='SOP step 9: keep cells with at least this many buildings (default 2)')
    ap.add_argument('--out', required=True, help='Output GeoPackage path')
    a = ap.parse_args()
    if not a.out.lower().endswith('.gpkg'):
        a.out += '.gpkg'
    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    t0 = time.time()
    issues = []
    size_of = {BUILTUP: a.builtup_cell, SMALL: a.small_cell, HAMLET: a.hamlet_cell}

    # --- settlements and boundaries
    pts = read_settlements(a, issues)
    W = read_boundaries(a)
    if a.lgas:
        keep = set(norm(pd.Series(a.lgas)))
        W = W[norm(W.b_lga).isin(keep)]
        missing = keep - set(norm(W.b_lga))
        if missing:
            sys.exit(f'ERROR: LGA(s) not in the wards file: {sorted(missing)}')
    else:
        W = W[norm(W.b_lga).isin(set(norm(pts.lga)))]
        if W.empty:
            sys.exit('ERROR: none of the settlement LGAs match the wards file; pass --lgas.')
    if a.method == 'sop':
        from pyproj import CRS
        U = CRS.from_epsg(32631)          # SOP: EPSG:32631 for all spatial operations
        a.min_building_m2 = 0             # SOP counts every building footprint
    else:
        U = W.estimate_utm_crs()
    W = W.to_crs(U)
    L = W.dissolve('b_lga').reset_index()[['b_lga', 'geometry']]
    L['key'] = norm(L.b_lga)
    log(f"LGAs: {', '.join(L.b_lga)} ({len(W)} wards), CRS {U.to_string()}")

    pts = pts.to_crs(U)
    pts_all = pts.copy()                 # SOP step 2 uses every settlement in the list
    pts['key'] = norm(pts.lga)
    spatial = gpd.sjoin(pts[['geometry']], L[['key', 'geometry']], predicate='within', how='left')
    spatial = spatial[~spatial.index.duplicated()]['key']
    named = pts.key.isin(set(L.key))
    if a.lgas:   # keep settlements listed in, or lying in, the chosen LGAs
        pts = pts[named | spatial.reindex(pts.index).notna()]
        named, spatial = named[pts.index], spatial.reindex(pts.index)
    for i in pts.index[~named]:
        r = pts.loc[i]
        if pd.notna(spatial.get(i)):
            issues.append((r.settlement_id, r.settlement_name, r.ward, r.lga,
                           f"LGA name not in boundaries: placed in {L.set_index('key').b_lga[spatial[i]]} by location"))
    pts.loc[~named, 'key'] = spatial[~named]
    drop = pts.key.isna()
    for _, r in pts[drop].iterrows():
        issues.append((r.settlement_id, r.settlement_name, r.ward, r.lga, 'Outside the chosen LGAs: left out'))
    pts = pts[~drop]
    outside = pts.index[named[pts.index] & (spatial.reindex(pts.index) != pts.key)]
    for i in outside:
        r = pts.loc[i]
        issues.append((r.settlement_id, r.settlement_name, r.ward, r.lga,
                       'Point lies outside its LGA boundary: area cut to the LGA'))
    dup = pts.duplicated(subset=['key', 'lon', 'lat'], keep='first')
    for _, r in pts[dup].iterrows():
        first = pts[(pts.key == r.key) & (pts.lon == r.lon) & (pts.lat == r.lat)].iloc[0]
        issues.append((r.settlement_id, r.settlement_name, r.ward, r.lga,
                       f'Same coordinates as {first.settlement_name} ({first.settlement_id}): left out'))
    pts = pts[~dup].copy()
    if pts.empty:
        sys.exit('ERROR: no settlements left in the chosen LGAs.')
    log(f'Settlements used: {len(pts):,}')

    sop_stats, ext_map, compare, building_source = {}, None, [], 'Overture Maps'
    if a.method == 'sop':
        vp, vor, ext, bbox, sop_stats = sop_grid(a, pts, pts_all, L, W, U, issues)
        ext_map = ext[ext.intersects(W.union_all())][['mgrs_code', 'type', 'geometry']]   # GRID3 extents in the chosen LGAs, for the map
        _j = gpd.sjoin(ext_map.assign(_c=ext_map.representative_point()).set_geometry('_c'), L[['b_lga', 'geometry']], predicate='within')
        ext_map['lga'] = _j.b_lga.groupby(level=0).first().reindex(ext_map.index)
        bdf_o, rel_o = read_buildings(a, bbox)
        bdf_g, rel_g = read_google(a, bbox) if a.building_source == 'google' else (None, 'not requested')
        srcs = {GOB: bdf_g, 'Overture Maps': bdf_o} if bdf_g is not None else {'Overture Maps': bdf_o}
        if a.building_source == 'google' and bdf_g is not None:
            bdf, building_release, building_source = bdf_g, rel_g, GOB
        else:
            if a.building_source == 'google':
                log(f'NOTE: {rel_g}; using Overture Maps buildings for this run.')
            bdf, building_release, building_source = bdf_o, rel_o, 'Overture Maps'
        log(f'Buildings: {building_source} (SOP step 9)' + (f'; compared with {", ".join(k for k in srcs if k != building_source)}' if len(srcs) > 1 else ''))
        ball = gpd.GeoDataFrame(bdf.reset_index(drop=True), geometry=gpd.points_from_xy(bdf.x, bdf.y), crs=4326).to_crs(U)
        b = gpd.sjoin(ball, W, predicate='within').drop(columns='index_right')
        b = b[~b.index.duplicated()]
        log(f'Buildings in the LGAs: {len(b):,}')
        if b.empty:
            sys.exit('ERROR: no buildings found in the chosen LGAs; check the buildings file covers the area.')
        tc = vor.stype.value_counts()
        log('Types: ' + ', '.join(f'{k} {v:,}' for k, v in tc.items()) + ' (from the GRID3 settlement extents)')
        grid, nob, g8 = sop_cells(a, pts, vp, ext, ball, U, issues, sop_stats)
        compare = compare_sources(srcs, W, ext, g8, a, U)
        for r in compare:
            log(f"Compare {r['source']}: {r['buildings']:,} buildings, {r['in_extents_pct']}% in extents, "
                f"{r['cells']:,} cells, {r['in_cells_pct']}% in a TA cell")
        st_ = vor.set_index('settlement_id').stype
        pts['stype'] = pts.settlement_id.map(st_).fillna('Fallback')
        pts['type_source'] = np.where(pts.settlement_id.isin(st_.index), 'GRID3 settlement extent', 'Fallback (SOP step 10)')
        pts['cell_m'] = pts.stype.map(size_of).fillna(a.fallback_cell).astype(int)
        vor = vor.merge(pts[['settlement_id', 'type_source', 'cell_m']], on='settlement_id', how='left')
        # buildings in a cell take that cell's settlement; the rest have no cell under the SOP rules
        inb = gpd.sjoin(b[['geometry']], grid[['settlement_id', 'geometry']], predicate='within')
        inb = inb[~inb.index.duplicated()]
        b['settlement_id'] = inb.settlement_id.reindex(b.index)
        left_out_sop = int(b.settlement_id.isna().sum())
        squares = grid.drop_duplicates(['ext_id', 'cell_m', 'cx', 'cy'])
        log(f'Grid cells: {len(grid):,} ({len(squares):,} distinct squares: '
            + ', '.join(f'{v:,} at {k} m' for k, v in squares.cell_m.value_counts().sort_index().items()) + ')')
    else:
        # --- settlement areas (Voronoi per LGA)
        vs = []
        for _, lg in L.iterrows():
            sp = pts[pts.key == lg.key]
            if sp.empty:
                continue
            if len(sp) == 1:
                vg = sp.drop(columns='geometry').assign(geometry=[lg.geometry])
                vs.append(gpd.GeoDataFrame(vg, crs=U))
                continue
            v = shapely.voronoi_polygons(MultiPoint(list(sp.geometry)), extend_to=lg.geometry.envelope.buffer(5000))
            vg = gpd.sjoin(gpd.GeoDataFrame(geometry=list(v.geoms), crs=U), sp, predicate='contains').drop(columns='index_right')
            vg['geometry'] = vg.geometry.intersection(lg.geometry)
            vs.append(vg)
        vor = gpd.GeoDataFrame(pd.concat(vs, ignore_index=True), crs=U)
        empty = vor.is_empty
        for _, r in vor[empty].iterrows():
            issues.append((r.settlement_id, r.settlement_name, r.ward, r.lga, 'No settlement area after cutting to the LGA: left out'))
        vor = vor[~empty]
        pts = pts[pts.settlement_id.isin(vor.settlement_id)]
        log(f'Settlement areas: {len(vor):,}')

        # --- buildings
        lb = L.to_crs(4326).total_bounds
        import math
        bbox = (math.floor((lb[0] - 0.01) * 1000) / 1000, math.floor((lb[1] - 0.01) * 1000) / 1000,
                math.ceil((lb[2] + 0.01) * 1000) / 1000, math.ceil((lb[3] + 0.01) * 1000) / 1000)
        bdf, building_release = read_buildings(a, bbox)
        b = gpd.GeoDataFrame(bdf.reset_index(drop=True), geometry=gpd.points_from_xy(bdf.x, bdf.y), crs=4326).to_crs(U)
        b = gpd.sjoin(b, W, predicate='within').drop(columns='index_right')
        b = b[~b.index.duplicated()]
        b = gpd.sjoin(b, vor[['settlement_id', 'geometry']], predicate='within').drop(columns='index_right')
        b = b[~b.index.duplicated()]
        log(f'Buildings in the LGAs: {len(b):,}')
        if b.empty:
            sys.exit('ERROR: no buildings found in the chosen LGAs; check the buildings file covers the area.')

        # --- settlement type
        tree = shapely.STRtree(b.geometry.values)
        near = tree.query(pts.geometry.values, predicate='dwithin', distance=a.type_radius)[0]
        pts['bldg_within_radius'] = np.bincount(near, minlength=len(pts))
        lo, hi = a.type_cuts
        rule = np.where(pts.bldg_within_radius >= hi, BUILTUP, np.where(pts.bldg_within_radius >= lo, SMALL, HAMLET))
        given = pts.type_given.map(classify) if 'type_given' in pts and pts.type_given.notna().any() else pd.Series(None, index=pts.index)
        pts['stype'] = given.where(given.notna(), rule)
        pts['type_source'] = np.where(given.notna(), 'Settlement list', f'Buildings within {a.type_radius:g} m')
        pts['cell_m'] = pts.stype.map(size_of).astype(int)
        vor = vor.merge(pts[['settlement_id', 'stype', 'type_source', 'cell_m']], on='settlement_id')
        log('Types: ' + ', '.join(f'{k} {v:,}' for k, v in pts.stype.value_counts().items())
            + f" ({(pts.type_source == 'Settlement list').sum():,} from the list)")

        # --- grid cells
        b = b.merge(pts[['settlement_id', 'cell_m']], on='settlement_id')
        s_ = b.cell_m.values
        b['cx'] = (np.floor(b.geometry.x.values / s_) * s_).astype(np.int64)
        b['cy'] = (np.floor(b.geometry.y.values / s_) * s_).astype(np.int64)
        gc = b.groupby(['settlement_id', 'cell_m', 'cx', 'cy']).size().reset_index(name='buildings')
        gc['cell_source'] = 'Buildings'
        vgeom = vor.set_index('settlement_id').geometry
        gc['geometry'] = shapely.intersection(shapely.box(gc.cx, gc.cy, gc.cx + gc.cell_m, gc.cy + gc.cell_m),
                                              vgeom.loc[gc.settlement_id].values)
        gc = gc[~shapely.is_empty(gc.geometry.values)]
        # GTS SOP fallback: a settlement left with no cell gets one fallback cell centred on its point (not cut)
        nob = pts[~pts.settlement_id.isin(gc.settlement_id)]
        if len(nob):
            fs, half = a.fallback_cell, a.fallback_cell / 2
            fx, fy = (nob.geometry.x.values - half).round(), (nob.geometry.y.values - half).round()
            sc = pd.DataFrame({'settlement_id': nob.settlement_id.values, 'cell_m': fs,
                               'cx': fx.astype(np.int64), 'cy': fy.astype(np.int64), 'buildings': 0,
                               'cell_source': 'Fallback', 'geometry': shapely.box(fx, fy, fx + fs, fy + fs)})
            gc = pd.concat([gc, sc], ignore_index=True)
            for _, r in nob.iterrows():
                issues.append((r.settlement_id, r.settlement_name, r.ward, r.lga,
                               f'No buildings in its area: one {a.fallback_cell} m Fallback cell put on the point'))
        gc = gc.sort_values(['settlement_id', 'cy', 'cx'], ascending=[True, False, True]).reset_index(drop=True)
        gc['grid_id'] = gc.settlement_id + '_' + (gc.groupby('settlement_id').cumcount() + 1).astype(str).str.zfill(4)
        # one id per whole square: a square cut by a settlement border keeps the same square_id in each piece
        gc['square_id'] = 'SQ' + (gc.groupby(['cell_m', 'cx', 'cy'], sort=True).ngroup() + 1).astype(str).str.zfill(6)
        grid = gpd.GeoDataFrame(gc, geometry='geometry', crs=U).merge(pts[['settlement_id', 'settlement_name', 'ward', 'lga', 'stype']], on='settlement_id')
        grid.loc[grid.cell_source == 'Fallback', 'stype'] = 'Fallback'
        squares = gc.drop_duplicates(['cell_m', 'cx', 'cy'])
        log(f'Grid cells: {len(grid):,} ({len(squares):,} distinct squares: '
            + ', '.join(f'{v:,} at {k} m' for k, v in squares.cell_m.value_counts().sort_index().items()) + ')')

    # --- built-up areas and possible missing settlements
    log('Built-up areas (slowest step) ...')
    merged = shapely.unary_union(shapely.buffer(b.geometry.values, a.builtup_gap / 2, quad_segs=4))
    bu = gpd.GeoDataFrame(geometry=[merged], crs=U).explode(index_parts=False).reset_index(drop=True)
    if a.method == 'sop':     # a check only: the nearest settlement point, whatever its Voronoi
        bc = gpd.sjoin(b[['geometry']], bu, predicate='within').groupby('index_right').size()
        bu['buildings'] = bu.index.map(bc).fillna(0).astype(int)
        bu = bu[bu.buildings > 0].copy()
        bu = gpd.sjoin_nearest(bu, pts[['settlement_id', 'settlement_name', 'ward', 'lga', 'geometry']], distance_col='dist_to_settlement_m') \
                .drop(columns='index_right')
        bu = bu[~bu.index.duplicated()]
        bu['dist_to_settlement_m'] = bu.dist_to_settlement_m.round()
    else:
        bu = gpd.overlay(bu, vor[['settlement_id', 'settlement_name', 'ward', 'lga', 'geometry']], how='intersection', keep_geom_type=True)
        bc = gpd.sjoin(b[['geometry']], bu, predicate='within').groupby('index_right').size()
        bu['buildings'] = bu.index.map(bc).fillna(0).astype(int)
        bu = bu[bu.buildings > 0].copy()
        seed = pts.set_index('settlement_id').geometry
        bu['dist_to_settlement_m'] = bu.geometry.distance(gpd.GeoSeries(seed.loc[bu.settlement_id].values, index=bu.index, crs=U)).round()
    flag = (bu.dist_to_settlement_m > a.missing_km * 1000) & (bu.buildings >= a.missing_min_buildings)
    bu['flag'] = np.where(flag, f'Possible missing settlement (>{a.missing_km:g} km from its settlement point)', '')
    miss = bu[flag].sort_values('buildings', ascending=False).copy()
    miss['geometry'] = miss.geometry.centroid
    miss.insert(0, 'check_id', [f'M{i + 1:04d}' for i in range(len(miss))])
    log(f'Built-up areas: {len(bu):,}; possible missing settlements: {len(miss):,} ({int(miss.buildings.sum()):,} buildings)')
    left_out, out_idx = 0, pd.Index([])
    if a.method != 'sop' and a.missing == 'exclude' and len(miss):
        # drop the buildings of flagged groups from the grid; a cell keeps only its other buildings (or goes)
        out_idx = gpd.sjoin(b[['geometry']], bu.loc[flag, ['geometry']], predicate='within').index.unique()
        left_out = len(out_idx)
        kc = b.drop(index=out_idx).groupby(['settlement_id', 'cell_m', 'cx', 'cy']).size().rename('kept_b')
        grid = grid.join(kc, on=['settlement_id', 'cell_m', 'cx', 'cy'])
        fb = grid.cell_source == 'Fallback'
        grid = grid[fb | grid.kept_b.notna()].copy()
        grid['buildings'] = np.where(grid.cell_source == 'Fallback', 0, grid.kept_b.fillna(0)).astype(int)
        grid = grid.drop(columns='kept_b')
        squares = grid.drop_duplicates(['cell_m', 'cx', 'cy'])
        log(f'Possible missing settlements left out of the TA: {left_out:,} buildings; '
            f'{len(grid):,} cells remain ({len(squares):,} distinct squares)')

    if a.method == 'sop':
        left_out = left_out_sop
    # --- keep only the listed settlements (e.g. planned in the DIP); areas were made from all settlements
    kept_note = 'all settlements'
    if a.keep_ids:
        keep = {l.strip() for l in open(a.keep_ids, encoding='utf-8-sig') if l.strip()}
        n_all = len(pts)
        pts = pts[pts.settlement_id.isin(keep)].copy()
        if pts.empty:
            sys.exit('ERROR: none of the settlements in --keep-ids are in the chosen LGAs.')
        vor = vor[vor.settlement_id.isin(keep)].copy()
        grid = grid[grid.settlement_id.isin(keep)].copy()
        bu = bu[bu.settlement_id.isin(keep)].copy(); miss = miss[miss.settlement_id.isin(keep)].copy()
        b = b[b.settlement_id.isin(keep)] if a.method != 'sop' else b[b.settlement_id.isin(keep) | b.settlement_id.isna()]
        left_out = int(b.settlement_id.isna().sum()) if a.method == 'sop' else int(b.index.isin(out_idx).sum())
        squares = grid.drop_duplicates(['cell_m', 'cx', 'cy'])
        nob = nob[nob.settlement_id.isin(keep)]
        kept_note = f'{len(pts):,} of {n_all:,} (list given)'
        log(f'Kept {len(pts):,} of {n_all:,} settlements from --keep-ids; {len(grid):,} cells, {len(b):,} buildings')

    # --- per settlement / ward tables
    vor = vor.merge(b.groupby('settlement_id').size().rename('buildings'), on='settlement_id', how='left') \
             .merge(grid.groupby('settlement_id').size().rename('grid_cells'), on='settlement_id', how='left')
    vor[['buildings', 'grid_cells']] = vor[['buildings', 'grid_cells']].fillna(0).astype(int)
    vor['area_km2'] = (vor.area / 1e6).round(3)
    pts = pts.merge(vor[['settlement_id', 'buildings', 'grid_cells']], on='settlement_id', how='left')
    by_ward = b.groupby(['b_lga', 'b_ward']).size().rename('buildings').to_frame() \
               .join(grid.assign(geometry=grid.representative_point()).pipe(
                   lambda g: gpd.sjoin(g[['geometry']], W, predicate='within')).groupby(['b_lga', 'b_ward']).size().rename('grid_cells')) \
               .join(pts.assign(geometry=pts.geometry).pipe(gpd.GeoDataFrame, crs=U).pipe(
                   lambda p: gpd.sjoin(p[['geometry']], W, predicate='within')).groupby(['b_lga', 'b_ward']).size().rename('settlements')) \
               .fillna(0).astype(int).reset_index().rename(columns={'b_lga': 'lga', 'b_ward': 'ward (boundary)'})

    # --- optional: gap in an existing TA
    gap_pts = gap_ward = gap_setl = None
    if a.existing_ta:
        if not a.existing_grid_layer:
            sys.exit('ERROR: --existing-ta needs --existing-grid-layer.')
        eg = gpd.read_file(a.existing_ta, layer=a.existing_grid_layer).to_crs(U)
        in_cell = gpd.sjoin(b[['geometry']], eg[['geometry']], predicate='intersects').index.unique()
        b['existing_ta'] = np.where(b.index.isin(in_cell), 'In a cell', 'No cell')
        if a.existing_area_layer:
            ea = gpd.read_file(a.existing_ta, layer=a.existing_area_layer).to_crs(U)
            in_area = gpd.sjoin(b[['geometry']], ea[['geometry']], predicate='within').index.unique()
            b.loc[(b.existing_ta == 'No cell') & b.index.isin(in_area), 'existing_ta'] = 'In a TA area, no cell'
            b.loc[(b.existing_ta == 'No cell') & ~b.index.isin(in_area), 'existing_ta'] = 'Outside every TA area'
        def tab(keys):
            t = b.groupby(keys + ['existing_ta']).size().unstack(fill_value=0)
            t.insert(0, 'buildings', t.sum(axis=1))
            nocell = t.buildings - t.get('In a cell', 0)
            t['no cell'] = nocell
            t['% no cell'] = (100 * nocell / t.buildings).round(1)
            return t.sort_values('% no cell', ascending=False).reset_index()
        gap_ward = tab(['b_lga', 'b_ward']).rename(columns={'b_lga': 'lga', 'b_ward': 'ward (boundary)'})
        gap_setl = tab(['settlement_id']).merge(pts[['settlement_id', 'settlement_name', 'ward', 'lga']], on='settlement_id')
        gap_pts = b[b.existing_ta != 'In a cell'][['existing_ta', 'b_lga', 'b_ward', 'settlement_id', 'geometry']]
        n_no = int((b.existing_ta != 'In a cell').sum())
        log(f'Existing TA: {n_no:,} of {len(b):,} buildings ({100 * n_no / len(b):.0f}%) have no cell')

    # --- write
    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    if os.path.exists(a.out):
        os.remove(a.out)
    popc = [c for c in ('set_population', 'set_target') if c in pts.columns]   # settlement population and target on every layer
    if popc:
        vor = vor.drop(columns=popc, errors='ignore').merge(pts[['settlement_id'] + popc], on='settlement_id', how='left')
        grid = grid.drop(columns=popc, errors='ignore').merge(pts[['settlement_id'] + popc], on='settlement_id', how='left')
    layers = [('settlement_points', pts.drop(columns=['key', 'type_given'], errors='ignore')),
              ('settlement_areas', vor.drop(columns=['key', 'type_given'], errors='ignore')),
              ('grid_cells', grid.drop(columns=['cx', 'cy'])),
              ('builtup_areas', bu),
              ('possible_missing_settlements', miss)]
    if ext_map is not None:
        layers.append(('settlement_extents', ext_map))
    layers.append(('lga_boundary', L.rename(columns={'b_lga': 'lga'})[['lga', 'geometry']]))   # the chosen LGAs (map clipping)
    if gap_pts is not None:
        layers.append(('existing_ta_gap_buildings', gap_pts.rename(columns={'b_lga': 'lga', 'b_ward': 'ward'})))
    for name, df in layers:
        if len(df):
            df.to_crs(4326).to_file(a.out, layer=name, driver='GPKG')

    # --- SOP deliverables (Gridded TA SOP, section 9): gridded_ta.sqlite + voronoi_ta.sqlite, EPSG:32631, SOP columns
    base = os.path.splitext(a.out)[0]
    info = pts[['settlement_id', 'state_name', 'lat', 'lon', 'set_target']].copy()
    info['state_name'] = info.state_name.replace({'': np.nan, 'nan': np.nan}).fillna(a.state or '')

    def sop(df, cols_extra):
        g = df.drop(columns=[c for c in info.columns if c != 'settlement_id' and c in df.columns]) \
              .merge(info, on='settlement_id', how='left')
        out = gpd.GeoDataFrame({
            **cols_extra(g),
            'state_name': g.state_name, 'lga_name': g.lga, 'ward_name': g.ward, 'settlement_name': g.settlement_name,
            'latitude': g.lat.round(6), 'longitude': g.lon.round(6), 'set_target': g.set_target.round().astype('Int64'),
            'type': g.stype}, geometry=g.geometry.values, crs=df.crs).to_crs(32631)
        return out

    sop_files = {}
    if len(grid):
        sg = sop(grid, lambda g: {'grid_id': g.grid_id})
        sg['building_count'] = grid.buildings.fillna(0).astype(int).values      # merge(how='left') keeps grid's row order
        sg['area'] = sg.area.round(1)
        c = sg.centroid
        sg['centroid_x'], sg['centroid_y'] = c.x.round(2), c.y.round(2)
        sop_files['gridded_ta'] = (sg[['grid_id', 'state_name', 'lga_name', 'ward_name', 'settlement_name', 'latitude', 'longitude',
                                      'set_target', 'type', 'building_count', 'area', 'centroid_x', 'centroid_y', 'geometry']])
    if len(vor):
        sop_files['voronoi_ta'] = sop(vor, lambda g: {})
    for lname, df in sop_files.items():
        p = f'{base}_{lname}.sqlite'
        if os.path.exists(p):
            os.remove(p)
        df.to_file(p, layer=lname, driver='SQLite')
    log(f'SOP files: {", ".join(f"{k}.sqlite ({len(v):,})" for k, v in sop_files.items())}')
    stats = {
        'LGAs': ', '.join(L.b_lga), 'Settlements used': len(pts), 'Settlements in the TA': kept_note, 'Settlement areas': len(vor),
        'Buildings': len(b), 'Buildings with a cell': len(b) - left_out, 'Grid cells (per settlement)': len(grid),
        'Distinct squares': len(squares),
        **{f'Squares at {k} m': int(v) for k, v in squares.cell_m.value_counts().sort_index().items()},
        'Fallback cells': len(nob),
        'Fallback share, %': round(100 * len(nob) / max(len(pts), 1), 1),
        **sop_stats,
        'Built-up areas': len(bu), 'Possible missing settlements': len(miss),
        'Buildings in possible missing settlements': int(miss.buildings.sum()),
        'Possible missing settlements in the TA': ('not changed by the check (GTS SOP)' if a.method == 'sop'
                                                   else 'left out' if a.missing == 'exclude' else 'included'),
        'Method': ('GTS Gridded TA SOP (12 steps)' if a.method == 'sop' else 'Building-led (older method)'),
        **({'Settlement extents': EXTENTS_LABEL, 'CRS': 'EPSG:32631'} if a.method == 'sop' else {}),
        'Building source': building_source,
        'Building data': building_release,
        'Buildings by source': ('; '.join(f'{k}: {v:,}' for k, v in b['source'].fillna('Unknown').value_counts().items())
                                if 'source' in b.columns else 'not recorded (older download)'),
        'Cell sizes (built-up / small / hamlet), m': f'{a.builtup_cell} / {a.small_cell} / {a.hamlet_cell}',
        'Issues logged': len(issues), 'Run time, min': round((time.time() - t0) / 60, 1),
    }
    if gap_pts is not None:
        stats['Existing TA: buildings with no cell'] = int((b.existing_ta != 'In a cell').sum())
        stats['Existing TA: % of buildings with no cell'] = round(100 * stats['Existing TA: buildings with no cell'] / len(b), 1)
    xlsx = os.path.splitext(a.out)[0] + '_summary.xlsx'
    setl = pts.drop(columns=['geometry', 'key', 'type_given'], errors='ignore')
    with pd.ExcelWriter(xlsx) as xw:
        pd.DataFrame(list(stats.items()), columns=['Item', 'Value']).to_excel(xw, sheet_name='Summary', index=False)
        by_ward.to_excel(xw, sheet_name='By ward', index=False)
        setl.to_excel(xw, sheet_name='By settlement', index=False)
        pd.DataFrame(issues, columns=['settlement_id', 'settlement_name', 'ward', 'lga', 'issue']).to_excel(xw, sheet_name='Issues', index=False)
        miss.drop(columns='geometry').assign(lon=miss.to_crs(4326).geometry.x.round(6), lat=miss.to_crs(4326).geometry.y.round(6)) \
            .to_excel(xw, sheet_name='Possible missing', index=False)
        if compare:
            pd.DataFrame(compare).rename(columns={'source': 'Building source', 'buildings': 'Buildings in LGAs', 'in_extents': 'In GRID3 extents',
                'in_extents_pct': 'In extents, %', 'cells': 'TA cells (2+ buildings)', 'in_cells': 'Buildings in TA cells',
                'in_cells_pct': 'In TA cells, %', 'settlements_with_cells': 'Settlements with cells',
                'settlements_with_cells_pct': 'Settlements with cells, %'}).to_excel(xw, sheet_name='Building sources', index=False)
        if gap_ward is not None:
            gap_ward.to_excel(xw, sheet_name='Existing TA gap by ward', index=False)
            gap_setl.to_excel(xw, sheet_name='Existing TA gap by settlement', index=False)
    json.dump({**stats, **({'compare': compare} if compare else {})}, open(os.path.splitext(a.out)[0] + '_stats.json', 'w'), indent=1)
    log(f'Done in {stats["Run time, min"]} min')
    print(f'\nGeoPackage: {os.path.abspath(a.out)}\nSummary:    {os.path.abspath(xlsx)}')
    for k, v in stats.items():
        print(f'  {k}: {v:,}' if isinstance(v, int) else f'  {k}: {v}')


if __name__ == '__main__':
    main()
