"""Optional link to the omar_data PostGIS database.

Turned on by TA_DB_DSN (e.g. "host=omar-postgis dbname=omar_data user=ta_app") and TA_DB_PASSWORD_FILE.
Without them the app works exactly as before (files only).

- boundaries: spatial.<TA_DB_WARDS_TABLE> (default eha_ward) is exported to a GeoPackage for the generator (re-exported when the
  table's manifest checksum changes), so PostGIS is the single source of the ward boundaries.
- MLoS: the current settlement list per state (core.settlement_version, is_current) can be used as input.
- results: each finished run is saved in schema ta (ta.run, ta.settlement_area, ta.grid_cell).
"""
import json
import os

DSN = os.environ.get('TA_DB_DSN', '')
PWFILE = os.environ.get('TA_DB_PASSWORD_FILE', '')
WARDS_TABLE = os.environ.get('TA_DB_WARDS_TABLE', 'eha_ward')     # table in schema spatial, same name in source_manifest


def enabled():
    return bool(DSN)


def connect():
    import psycopg
    dsn = DSN
    if PWFILE and os.path.exists(PWFILE):
        dsn += ' password=' + open(PWFILE).read().strip()
    return psycopg.connect(dsn, connect_timeout=10)


# ------------------------------------------------------------------ boundaries
def wards_manifest():
    with connect() as c:
        r = c.execute("select source_sha256, feature_count, imported_at from spatial.source_manifest "
                      "where layer_name = %s", (WARDS_TABLE,)).fetchone()
    return None if not r else {'sha': r[0].strip(), 'n': r[1], 'imported': r[2].isoformat()}


def export_wards(path):
    """spatial.grid3_ward_v4_0 -> GeoPackage at path (only if the manifest changed). Returns the path or None."""
    import geopandas as gpd
    import shapely
    m = wards_manifest()
    if not m:
        return None
    tag = path + '.manifest.json'
    if os.path.exists(path) and os.path.exists(tag) and json.load(open(tag)).get('sha') == m['sha']:
        return path
    with connect() as c:
        rows = c.execute(f"select state, statecode, lga, ward, st_asbinary(geom) from spatial.{WARDS_TABLE}").fetchall()
    g = gpd.GeoDataFrame({'state': [r[0] for r in rows], 'statecode': [r[1] for r in rows],
                          'lga': [r[2] for r in rows], 'ward': [r[3] for r in rows]},
                         geometry=shapely.from_wkb([bytes(r[4]) for r in rows]), crs=4326)
    tmp = path + '.part.gpkg'
    g.to_file(tmp, driver='GPKG')
    os.replace(tmp, path)
    json.dump(m, open(tag, 'w'))
    return path


# ------------------------------------------------------------------ MLoS from the database
def mlos_states():
    """States with a current MLoS in core: name, settlements, source file, loaded date."""
    q = """select s.state_name, count(*), max(f.original_file_name), max(f.received_at)::date
           from core.settlement_version v
           join core.ward w on w.ward_id = v.ward_id join core.lga l on l.lga_id = w.lga_id join core.state s on s.state_id = l.state_id
           left join registry.source_file f on f.source_file_id = v.source_file_id
           where v.is_current group by 1 order by 1"""
    with connect() as c:
        return [{'state': r[0], 'settlements': r[1], 'file': r[2], 'loaded': r[3].isoformat() if r[3] else None}
                for r in c.execute(q).fetchall()]


def export_mlos(state, path):
    """Current MLoS for one state -> CSV with the usual MLoS column names."""
    import csv
    q = """select st.eha_guid, v.settlement_name, v.alternate_name, w.ward_name, l.lga_name, s.state_name,
                  st_y(v.location), st_x(v.location), v.habitational_status, v.takeoff_point_code,
                  v.set_population, v.set_target
           from core.settlement_version v join core.settlement st on st.settlement_id = v.settlement_id
           join core.ward w on w.ward_id = v.ward_id join core.lga l on l.lga_id = w.lga_id join core.state s on s.state_id = l.state_id
           where v.is_current and s.state_name = %s"""
    with connect() as c:
        rows = c.execute(q, (state,)).fetchall()
    with open(path, 'w', newline='', encoding='utf-8') as f:
        w = csv.writer(f)
        w.writerow(['eha_guid', 'settlement_name', 'alternate_name', 'ward_name', 'lga_name', 'state_name',
                    'latitude', 'longitude', 'habitational_status', 'takeoff_point_code',
                    'set_population', 'set_target'])
        w.writerows(rows)
    return len(rows)


# ------------------------------------------------------------------ results
def save_run(meta, gpkg):
    """Write one finished run into ta.run / ta.settlement_area / ta.grid_cell. Returns the run id."""
    import geopandas as gpd
    import shapely
    areas = gpd.read_file(gpkg, layer='settlement_areas').to_crs(4326)
    cells = gpd.read_file(gpkg, layer='grid_cells').to_crs(4326)
    multi = lambda gs: [shapely.to_wkb(x if x.geom_type == 'MultiPolygon' else shapely.MultiPolygon([x]) if x.geom_type == 'Polygon'
                                       else shapely.MultiPolygon([p for p in getattr(x, 'geoms', []) if p.geom_type == 'Polygon']))
                        for x in shapely.make_valid(gs.values)]
    with connect() as c:
        with c.cursor() as cur:
            cur.execute("""insert into ta.run (state, lgas, mlos_source, mlos_file, boundaries, building_release,
                           builtup_cell_m, small_cell_m, hamlet_cell_m, stats)
                           values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) returning run_id""",
                        (meta['state'], meta['lgas'], meta['mlos_source'], meta['mlos_file'], meta['boundaries'],
                         meta['building_release'], meta['cells'][0], meta['cells'][1], meta['cells'][2], json.dumps(meta['stats'])))
            run_id = cur.fetchone()[0]
            with cur.copy("copy ta.settlement_area (run_id, settlement_id, settlement_name, ward, lga, stype, buildings, grid_cells, area_km2, geom) from stdin") as cp:
                for r, g in zip(areas.itertuples(), multi(areas.geometry)):
                    cp.write_row((run_id, str(r.settlement_id), r.settlement_name, r.ward, r.lga, r.stype, int(r.buildings), int(r.grid_cells),
                                  float(r.area_km2), shapely.to_wkb(shapely.set_srid(shapely.from_wkb(g), 4326), include_srid=True, hex=True)))
            with cur.copy("copy ta.grid_cell (run_id, grid_id, square_id, settlement_id, settlement_name, ward, lga, stype, cell_m, buildings, geom) from stdin") as cp:
                for r, g in zip(cells.itertuples(), multi(cells.geometry)):
                    cp.write_row((run_id, r.grid_id, getattr(r, 'square_id', None), str(r.settlement_id), r.settlement_name, r.ward, r.lga,
                                  r.stype, int(r.cell_m), int(r.buildings),
                                  shapely.to_wkb(shapely.set_srid(shapely.from_wkb(g), 4326), include_srid=True, hex=True)))
        c.commit()
    return str(run_id)
