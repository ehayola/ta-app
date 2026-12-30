"""The eHA MLoS checkouts: the only settlement source, the same files Boundary Manager uses.

Put the files in TA_CHECKOUTS (default <data>/checkouts), named like ad_mlos_checkout_30122026.sqlite.
For each state the newest date in the name is used, so a new checkout only has to be copied in. Files are only read.
"""
import datetime as dt
import os
import re
import sqlite3
import threading
from array import array

DIR = os.environ.get('TA_CHECKOUTS', os.path.join(os.environ.get('TA_DATA', '/data'), 'checkouts'))
STATES = {'AD': 'Adamawa', 'BA': 'Bauchi', 'BO': 'Borno', 'GO': 'Gombe', 'JI': 'Jigawa', 'KD': 'Kaduna', 'KN': 'Kano',
          'KT': 'Katsina', 'KE': 'Kebbi', 'KW': 'Kwara', 'NA': 'Nasarawa', 'NI': 'Niger', 'SO': 'Sokoto', 'YO': 'Yobe', 'ZA': 'Zamfara'}
VIEW = 'master_list_settlement_update_view'          # the current version of each settlement
NAME = re.compile(r'^([a-z]{2})_mlos_checkout_(\d{2})(\d{2})(\d{4})\.sqlite$', re.I)
_lock, _cache = threading.Lock(), {'key': None, 'states': [], 'points': b''}


def newest():
    """code -> (date, file name), the newest checkout of each state."""
    out = {}
    for f in (os.listdir(DIR) if os.path.isdir(DIR) else []):
        m = NAME.match(f)
        if not m or m[1].upper() not in STATES:
            continue
        try:
            d = dt.date(int(m[4]), int(m[3]), int(m[2]))
        except ValueError:
            continue
        c = m[1].upper()
        if c not in out or d > out[c][0]:
            out[c] = (d, f)
    return out


def _read(path):
    c = sqlite3.connect(f'file:{path}?mode=ro&immutable=1', uri=True)
    try:
        return c.execute(f'select lga_name, longitude, latitude from {VIEW}').fetchall()
    finally:
        c.close()


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def load():
    """(states, points). points is little-endian float32 lon, lat for every settlement with a position, state after state."""
    files = newest()
    key = tuple(sorted((c, f, os.path.getmtime(os.path.join(DIR, f)), os.path.getsize(os.path.join(DIR, f))) for c, (_, f) in files.items()))
    with _lock:
        if key != _cache['key']:
            states, pts = [], array('f')
            for code in sorted(files, key=STATES.get):
                d, f = files[code]
                try:
                    rows = _read(os.path.join(DIR, f))
                except sqlite3.Error as e:            # one bad file must not hide the other states
                    print('checkout not readable:', f, e, flush=True)
                    continue
                start, lgas = len(pts) // 2, {}
                for lga, x, y in rows:
                    n = str(lga or '').strip()
                    if n and n.lower() != 'nan':
                        lgas[n] = lgas.get(n, 0) + 1
                    x, y = _num(x), _num(y)
                    if 2 < x < 15 and 4 < y < 14.5:   # inside Nigeria
                        pts.extend((x, y))
                states.append({'code': code, 'state': STATES[code], 'file': f, 'date': d.isoformat(), 'settlements': len(rows),
                               'lgas': [{'name': k, 'n': v} for k, v in sorted(lgas.items())], 'points': [start, len(pts) // 2 - start]})
            _cache.update(key=key, states=states, points=pts.tobytes())
        return _cache['states'], _cache['points']


def get(code):
    return next((s for s in load()[0] if s['code'] == str(code).upper()), None)
