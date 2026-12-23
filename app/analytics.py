"""Privacy-friendly usage analytics for the TA Generator.

No IP addresses or user agents are stored. A visitor is counted with an anonymous code:
sha256(monthly random salt + IP + browser), cut to 16 characters. The salt changes every month,
so codes cannot be followed across months. Data lives in <TA_DATA>/analytics.sqlite.
"""
import datetime as dt
import hashlib
import json
import os
import re
import secrets
import sqlite3
import threading
import time

DB = os.path.join(os.environ.get('TA_DATA', '/data'), 'analytics.sqlite')
WAT = dt.timezone(dt.timedelta(hours=1))           # Nigeria time
BOTS = re.compile(r'bot|crawl|spider|slurp|monitor|uptime|curl|wget|python|httpx|go-http|headless|preview|fetch', re.I)
KINDS = {'view', 'guide', 'analytics', 'upload', 'dbmlos', 'run', 'done', 'failed', 'download'}
_lock = threading.Lock()


def _con():
    c = sqlite3.connect(DB, timeout=10)
    c.execute('create table if not exists hits (ts real, day text, kind text, visitor text, device text, country text, detail text)')
    c.execute('create index if not exists hits_day on hits(day, kind)')
    c.execute('create table if not exists salts (month text primary key, salt text)')
    return c


def _now():
    return dt.datetime.now(WAT)


def _salt(c, month):
    r = c.execute('select salt from salts where month = ?', (month,)).fetchone()
    if r:
        return r[0]
    s = secrets.token_hex(16)
    c.execute('insert or ignore into salts values (?, ?)', (month, s))
    c.execute('delete from salts where month < ?', ((_now() - dt.timedelta(days=62)).strftime('%Y-%m'),))   # old salts gone for good
    return c.execute('select salt from salts where month = ?', (month,)).fetchone()[0]


def _device(ua):
    if re.search(r'ipad|tablet', ua, re.I):
        return 'Tablet'
    if re.search(r'mobi|android|iphone', ua, re.I):
        return 'Phone'
    return 'Computer'


def record(request, kind, detail=''):
    """Count one event; never raises."""
    if kind not in KINDS:
        return
    try:
        ua = request.headers.get('user-agent', '') if request is not None else ''
        if request is not None and (not ua or BOTS.search(ua)):
            return
        now = _now()
        with _lock:
            c = _con()
            with c:
                vis = dev = cty = None
                if request is not None:
                    ip = (request.headers.get('cf-connecting-ip') or request.headers.get('x-forwarded-for', '').split(',')[0].strip()
                          or (request.client.host if request.client else ''))
                    vis = hashlib.sha256((_salt(c, now.strftime('%Y-%m')) + ip + ua).encode()).hexdigest()[:16]
                    dev = _device(ua)
                    cty = (request.headers.get('cf-ipcountry') or '').upper()[:2] or None
                c.execute('insert into hits values (?,?,?,?,?,?,?)',
                          (time.time(), now.strftime('%Y-%m-%d'), kind, vis, dev, cty,
                           detail if isinstance(detail, str) else json.dumps(detail)))
            c.close()
    except Exception as e:                      # analytics must never break the app
        print('analytics:', e, flush=True)


def stats(days=30):
    c = _con()
    today = _now().date()
    d0 = (today - dt.timedelta(days=days - 1)).isoformat()
    d7 = (today - dt.timedelta(days=6)).isoformat()
    td = today.isoformat()
    q = lambda s, *a: c.execute(s, a).fetchall()
    one = lambda s, *a: (c.execute(s, a).fetchone() or [0])[0] or 0

    def tot(since):
        return {'views': one("select count(*) from hits where kind='view' and day >= ?", since),
                'visitors': one("select count(distinct visitor) from hits where kind='view' and day >= ?", since)}
    daily = {r[0]: {'views': r[1], 'visitors': r[2]} for r in
             q("select day, count(*), count(distinct visitor) from hits where kind='view' and day >= ? group by day", d0)}
    runs = dict(q("select day, count(*) from hits where kind='done' and day >= ? group by day", d0))
    dls = dict(q("select day, count(*) from hits where kind='download' and day >= ? group by day", d0))
    series = []
    for i in range(days):
        day = (today - dt.timedelta(days=days - 1 - i)).isoformat()
        v = daily.get(day, {})
        series.append({'day': day, 'views': v.get('views', 0), 'visitors': v.get('visitors', 0),
                       'runs': runs.get(day, 0), 'downloads': dls.get(day, 0)})
    done = [json.loads(r[1] or '{}') | {'ts': r[0]} for r in
            q("select ts, detail from hits where kind='done' order by ts desc limit 500")]
    st_cnt, lga_cnt = {}, {}
    for r in done:
        if r['ts'] >= time.time() - days * 86400:
            s = r.get('state') or 'Unknown'
            st_cnt[s] = st_cnt.get(s, 0) + 1
            for l in r.get('lgas', []):
                k = f'{l} ({s})'
                lga_cnt[k] = lga_cnt.get(k, 0) + 1
    dl_kind = dict(q("select detail, count(*) from hits where kind='download' and day >= ? group by detail", d0))
    first = one('select min(day) from hits')
    out = {
        'tz': 'WAT (UTC+1)', 'days': days, 'since': first or td, 'updated': _now().strftime('%d %b %Y, %H:%M'),
        'today': tot(td), 'week': tot(d7), 'period': tot(d0),
        'all': {'views': one("select count(*) from hits where kind='view'")},
        'runs': {'period': one("select count(*) from hits where kind='done' and day >= ?", d0),
                 'all': one("select count(*) from hits where kind='done'"),
                 'failed': one("select count(*) from hits where kind='failed' and day >= ?", d0),
                 'cells': sum(int(r.get('cells') or 0) for r in done if r['ts'] >= time.time() - days * 86400)},
        'uploads': one("select count(*) from hits where kind in ('upload','dbmlos') and day >= ?", d0),
        'guide': one("select count(*) from hits where kind='guide' and day >= ?", d0),
        'downloads': {'period': sum(dl_kind.values()), 'by_kind': dl_kind},
        'devices': dict(q("select device, count(distinct visitor) from hits where kind='view' and day >= ? group by device", d0)),
        'countries': dict(q("select coalesce(country,'--'), count(distinct visitor) from hits where kind='view' and day >= ? "
                            "group by 1 order by 2 desc limit 8", d0)),
        'states': dict(sorted(st_cnt.items(), key=lambda x: -x[1])),
        'lgas': dict(sorted(lga_cnt.items(), key=lambda x: -x[1])[:10]),
        'recent': [{'when': dt.datetime.fromtimestamp(r['ts'], WAT).strftime('%d %b, %H:%M'), 'state': r.get('state'),
                    'lgas': r.get('lgas', []), 'cells': r.get('cells'), 'minutes': r.get('minutes')} for r in done[:8]],
        'series': series,
        # per day and hour (Nigeria time): [day, hour, visits, visitors, runs]
        'hourly': [list(r) for r in q("select day, cast(strftime('%H', ts, 'unixepoch', '+1 hours') as integer), "
                                    "sum(kind = 'view'), count(distinct case when kind = 'view' then visitor end), sum(kind = 'done') "
                                    "from hits where day >= ? and kind in ('view', 'done') group by 1, 2", d0)],
    }
    c.close()
    return out
