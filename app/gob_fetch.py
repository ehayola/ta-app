"""Google Open Buildings v3 (points) for the GTS states -> one parquet per S2 tile in the building cache.

Streams Google's public csv.gz tiles (no full download kept on disk), keeps buildings inside the
chosen states, and writes columns x, y, area_m2, confidence. Run inside the omar-ta container:
    python gob_fetch.py [tile ...]
"""
import gzip
import json
import os
import sys
import time
import urllib.request

import geopandas as gpd
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import shapely

CACHE = os.environ.get('TA_CACHE', '/data/building_cache')
WARDS = os.environ.get('TA_WARDS', '/data/eha_wards.gpkg')
URL = 'https://storage.googleapis.com/open-buildings-data/v3/points_s2_level_4_gzip/{}_buildings.csv.gz'
GTS = ['Adamawa', 'Bauchi', 'Borno', 'Gombe', 'Jigawa', 'Kaduna', 'Kano', 'Katsina', 'Kebbi', 'Kwara', 'Lagos',
       'Nasarawa', 'Niger', 'Sokoto', 'Zamfara']
TILES = ['111', '10f', '11b', '105', '103', '11d']      # S2 level-4 tiles covering the 15 GTS states


def main(tiles):
    W = gpd.read_file(WARDS)
    st = W[W.state.str.lower().isin([s.lower() for s in GTS])].to_crs(4326)
    area = shapely.make_valid(st.union_all().buffer(0.01))
    shapely.prepare(area)
    x0, y0, x1, y1 = area.bounds
    os.makedirs(CACHE, exist_ok=True)
    for tile in tiles:
        out = os.path.join(CACHE, f'google_open_buildings_v3_{tile}.parquet')
        if os.path.exists(out):
            print(tile, 'already done', flush=True)
            continue
        t0, kept, seen = time.time(), 0, 0
        writer = None
        req = urllib.request.urlopen(URL.format(tile), timeout=120)
        with gzip.GzipFile(fileobj=req) as gz:
            for ch in pd.read_csv(gz, usecols=['latitude', 'longitude', 'area_in_meters', 'confidence'],
                                  dtype='float64', chunksize=1_000_000):
                seen += len(ch)
                ch = ch[(ch.longitude >= x0) & (ch.longitude <= x1) & (ch.latitude >= y0) & (ch.latitude <= y1)]
                if len(ch):
                    ch = ch[shapely.contains_xy(area, ch.longitude.values, ch.latitude.values)]
                if not len(ch):
                    continue
                df = pd.DataFrame({'x': ch.longitude.astype('float64').values, 'y': ch.latitude.astype('float64').values,
                                   'area_m2': ch.area_in_meters.astype('float32').values,
                                   'confidence': ch.confidence.astype('float32').values})
                tb = pa.Table.from_pandas(df, preserve_index=False)
                if writer is None:
                    writer = pq.ParquetWriter(out + '.part', tb.schema, compression='zstd')
                writer.write_table(tb)
                kept += len(df)
                print(f'{tile}: {seen:,} read, {kept:,} kept ({time.time() - t0:.0f}s)', flush=True)
        if writer is not None:
            writer.close()
            os.replace(out + '.part', out)
        with open(out + '.json', 'w') as f:
            json.dump({'tile': tile, 'read': seen, 'kept': kept, 'source': URL.format(tile),
                       'dataset': 'Google Open Buildings v3 (points)', 'fetched': time.strftime('%Y-%m-%d')}, f)
        print(f'{tile}: done, {kept:,} buildings kept of {seen:,} in {time.time() - t0:.0f}s', flush=True)


if __name__ == '__main__':
    main(sys.argv[1:] or TILES)
