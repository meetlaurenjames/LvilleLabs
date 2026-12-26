#!/usr/bin/env python3
"""StormZone live data: builds stormzone/data/recent.json, the PRELIMINARY reports that are newer than the
storm history built into the app. Runs daily from .github/workflows/stormzone-live.yml (or by hand). Output: stormzone/data/manifest.json +
stormzone/data/recent/m-YYYY-MM.json (tornado, hail, wind, earthquake rows) and trop-YYYY.json (hurricane tracks).

Sources (all public, free, no key):
  - National Weather Service Local Storm Reports (tornado, hail, damaging wind from spc_since; floods from
    flood_since), the preliminary reports behind NOAA SPC's daily storm reports, via the Iowa Environmental Mesonet archive.
  - NOAA National Hurricane Center best-track files (ATCF b-decks) for nhc_years: positions every 6 hours,
    wind speed and 34/50/64-kt wind radii.
  - US Geological Survey earthquakes, magnitude 3.0+, US region, from usgs_since on.
Settings: stormzone/data/config.json. Cache: stormzone/data/cache/ (one file per source and month, so each run
downloads only the last few days again). Standard library only.

Safety: new files replace the old ones only when every check passes (see check()). On any failure the script
exits with an error, nothing is written, the app keeps using the previous file, and GitHub emails the repo owner.
"""
import csv, datetime as dt, gzip, hashlib, io, json, os, re, sys, time, urllib.request

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..')
DATA = os.path.join(ROOT, 'data'); CACHE = os.path.join(DATA, 'cache')
E50, E1850 = dt.date(1950, 1, 1), dt.date(1850, 1, 1)
UA = {'User-Agent': 'StormZone data updater (Lville Labs; info@lvillelabs.com)'}
BOX = dict(minlatitude=17, maxlatitude=72, minlongitude=-180, maxlongitude=-64)


def get(url, tries=3):
    for k in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=60) as r:
                b = r.read()
                return gzip.decompress(b) if url.endswith('.gz') else b
        except urllib.error.HTTPError as e:
            if e.code == 404: return None
            if k == tries - 1: raise
        except Exception:
            if k == tries - 1: raise
        time.sleep(3 * (k + 1))


def load(name, default):
    p = os.path.join(CACHE, name)
    return json.load(open(p)) if os.path.exists(p) else default


def save(name, obj):
    os.makedirs(CACHE, exist_ok=True)
    json.dump(obj, open(os.path.join(CACHE, name), 'w'), separators=(',', ':'))


def num(s):
    try: return float(s)
    except (TypeError, ValueError): return None


# ---------- NWS Local Storm Reports (via the Iowa Environmental Mesonet archive) ----------
# The same preliminary reports that feed NOAA SPC's daily storm reports, one request per month. Tornado, hail,
# thunderstorm wind and flood reports. Months older than 45 days are cached and not downloaded again.
LSR = 'https://mesonet.agron.iastate.edu/cgi-bin/request/gis/lsr.py?sts={a}T00:00Z&ets={b}T00:00Z&fmt=csv'


def lsr_month(first, nxt):
    raw = get(LSR.format(a=first.isoformat(), b=nxt.isoformat()))
    if raw is None: raise ValueError(f'LSR {first:%Y-%m}: not found')
    rows = list(csv.reader(io.StringIO(raw.decode('utf-8', 'replace'))))
    head = [h.strip().lower() for h in rows[0]] if rows else []
    need = ('valid', 'lat', 'lon', 'mag', 'typetext')
    if not all(k in head for k in need): raise ValueError(f'LSR {first:%Y-%m}: unexpected columns {head[:12]}')
    ix = {k: head.index(k) for k in need}
    out = {'tor': [], 'hail': [], 'wind': [], 'flood': []}
    for r in rows[1:]:
        if len(r) < len(head): continue
        t = r[ix['typetext']].strip().upper(); la, lo = num(r[ix['lat']]), num(r[ix['lon']]); mag = num(r[ix['mag']])
        if la is None or lo is None or not (15 < la < 72 and -180 < lo < -60): continue
        dg = re.sub(r'\D', '', r[ix['valid']])[:8]
        if len(dg) != 8: continue
        dn = (dt.date(int(dg[:4]), int(dg[4:6]), int(dg[6:8])) - E50).days
        row = [round(la * 1e4), round(lo * 1e4), dn]
        if t == 'TORNADO': out['tor'].append(row + [-1])                       # rating comes later from NWS surveys
        elif t == 'HAIL': out['hail'].append(row + [round((mag or 0) * 100)])   # inches -> hundredths
        elif t in ('TSTM WND GST', 'TSTM WND DMG'): out['wind'].append(row + [round((mag or 0) / 1.15078) if t == 'TSTM WND GST' else 0])
        elif t == 'FLASH FLOOD': out['flood'].append(row + [1])
        elif t == 'FLOOD': out['flood'].append(row + [2])
    return out


def lsr(since, flood_since, today):
    out = {'tor': [], 'hail': [], 'wind': [], 'flood': []}; last = None
    m = dt.date(since.year, since.month, 1)
    while m <= today:
        nxt = dt.date(m.year + (m.month == 12), m.month % 12 + 1, 1)
        name = f'lsr-{m:%Y-%m}.json'; c = load(name, None)
        if c is None or (today - nxt).days < 45:
            c = lsr_month(m, min(nxt, today + dt.timedelta(days=1))); save(name, c); time.sleep(1)
        for k in out:
            lo = (flood_since if k == 'flood' else since)
            out[k] += [r for r in c[k] if (E50 + dt.timedelta(days=r[2])) >= lo]
        if any(c.values()): last = min(today, nxt - dt.timedelta(days=1))
        m = nxt
    return out, (last.isoformat() if last else None)


# ---------- NHC best tracks ----------
def nhc(years):
    storms, fixes = {}, []
    listing = (get('https://ftp.nhc.noaa.gov/atcf/btk/') or b'').decode('latin-1')
    for y in years:
        names = sorted(set(re.findall(rf'b(?:al|ep|cp)\d\d{y}\.dat', listing)))
        urls = [f'https://ftp.nhc.noaa.gov/atcf/btk/{n}' for n in names]
        if not urls:                                                     # season archived: try the archive folder
            arch = (get(f'https://ftp.nhc.noaa.gov/atcf/archive/{y}/') or b'').decode('latin-1')
            urls = [f'https://ftp.nhc.noaa.gov/atcf/archive/{y}/{n}' for n in sorted(set(re.findall(rf'b(?:al|ep|cp)\d\d{y}\.dat\.gz', arch)))]
        for u in urls:
            raw = get(u)
            if not raw: continue
            sid = re.search(r'b(al|ep|cp)(\d\d)(\d{4})', u); sid = (sid.group(1).upper() + sid.group(2) + sid.group(3))
            if int(sid[2:4]) >= 80: continue                             # 80-99 are invests and tests, not storms
            byt = {}
            name = 'Unnamed'
            for line in raw.decode('latin-1').splitlines():
                f = [x.strip() for x in line.split(',')]
                if len(f) < 17: continue
                t, lat, lon, vmax, rad = f[2], f[6], f[7], num(f[8]), f[11]
                if len(f) > 27 and f[27] and f[27] != 'INVEST': name = f[27].title()   # depressions carry a number name until named
                if not (lat and lon and t[8:10] in ('00', '06', '12', '18')): continue
                la = int(lat[:-1]) / 10 * (1 if lat[-1] == 'N' else -1); lo = int(lon[:-1]) / 10 * (-1 if lon[-1] == 'W' else 1)
                rec = byt.setdefault(t, {'lat': la, 'lon': lo, 'kt': int(vmax or 0), 'r': {34: [0] * 4, 50: [0] * 4, 64: [0] * 4}})
                if rad in ('34', '50', '64') and f[12] == 'NEQ':
                    rec['r'][int(rad)] = [max(0, int(num(x) or 0)) for x in f[13:17]]
            if not byt: continue
            peak = max(v['kt'] for v in byt.values())
            storms[sid] = [name, peak]
            for t in sorted(byt):
                v = byt[t]; day = (dt.date(int(t[:4]), int(t[4:6]), int(t[6:8])) - E1850).days
                fixes.append([sid, round(v['lat'] * 1e4), round(v['lon'] * 1e4), day, v['kt']] + v['r'][34] + v['r'][50] + v['r'][64])
            time.sleep(0.3)
    return storms, fixes


# ---------- USGS earthquakes ----------
def usgs(since, today):
    out = []; y = since.year
    while y <= today.year:
        a = max(since, dt.date(y, 1, 1)); b = min(today + dt.timedelta(days=1), dt.date(y + 1, 1, 1))
        if a < b:
            q = '&'.join(f'{k}={v}' for k, v in BOX.items())
            raw = get(f'https://earthquake.usgs.gov/fdsnws/event/1/query?format=csv&starttime={a}&endtime={b}&minmagnitude=3&eventtype=earthquake&orderby=time-asc&{q}')
            for r in csv.DictReader(io.StringIO((raw or b'').decode('utf-8'))):
                if not r.get('mag'): continue
                d = dt.date.fromisoformat(r['time'][:10])
                out.append([round(float(r['latitude']) * 1e4), round(float(r['longitude']) * 1e4), (d - E50).days, round(float(r['mag']) * 10)])
        y += 1
    return out


def check(rec, prev):
    """Refuse a file that looks broken or that lost much of what the previous one had."""
    n = {k: len(rec[k]) for k in ('tor', 'hail', 'wind', 'flood', 'eq')}; n['trop'] = len(rec['trop']['fixes'])
    if sum(n.values()) == 0: raise SystemExit('CHECK FAILED: no reports at all')
    if prev:
        for k, v in n.items():
            old = prev.get('counts', {}).get(k, 0)
            if old >= 100 and v < old * 0.8: raise SystemExit(f'CHECK FAILED: {k} dropped from {old} to {v}')
    for k in ('tor', 'hail', 'wind', 'flood', 'eq'):
        for r in rec[k][:5000]:
            if not (len(r) == 4 and -1800000 <= r[1] <= -600000 and 150000 <= r[0] <= 720000): raise SystemExit(f'CHECK FAILED: bad row in {k}: {r}')
    return n


def main():
    cfg = json.load(open(os.path.join(DATA, 'config.json')))
    today = dt.datetime.now(dt.timezone.utc).date()
    years = sorted(set(cfg['nhc_years'] + [today.year]))
    spc_rows, spc_last = lsr(dt.date.fromisoformat(cfg['spc_since']), dt.date.fromisoformat(cfg['flood_since']), today)
    storms, fixes = nhc(years)
    eq = usgs(dt.date.fromisoformat(cfg['usgs_since']), today)
    rec = {'tor': spc_rows['tor'], 'hail': spc_rows['hail'], 'wind': spc_rows['wind'], 'flood': spc_rows['flood'], 'eq': eq, 'trop': {'storms': storms, 'fixes': fixes}}
    out = os.path.join(DATA, 'recent'); man_path = os.path.join(DATA, 'manifest.json')
    prev = json.load(open(man_path)) if os.path.exists(man_path) else None
    counts = check(rec, prev)
    # One file per month for point reports (only the newest months change), one per year for tropical tracks.
    files = {}
    by = {}
    for k in ('tor', 'hail', 'wind', 'flood', 'eq'):
        for r in rec[k]:
            ym = (E50 + dt.timedelta(days=r[2])).strftime('%Y-%m')
            by.setdefault(ym, {'tor': [], 'hail': [], 'wind': [], 'flood': [], 'eq': []})[k].append(r)
    for ym, m in by.items(): files[f'm-{ym}.json'] = {'format': 'stormzone-recent-month-1', 'month': ym, **m}
    for y in years:
        ids = {sid for sid in storms if sid.endswith(str(y))}
        files[f'trop-{y}.json'] = {'format': 'stormzone-recent-trop-1', 'year': y, 'storms': {k: storms[k] for k in ids},
                                   'fixes': [f for f in fixes if f[0] in ids]}
    os.makedirs(out, exist_ok=True); listing = {}
    for name, obj in sorted(files.items()):
        b = json.dumps(obj, separators=(',', ':')).encode()
        p = os.path.join(out, name)
        if not (os.path.exists(p) and open(p, 'rb').read() == b):
            open(p + '.tmp', 'wb').write(b); os.replace(p + '.tmp', p)
        listing[name] = {'sha256': hashlib.sha256(b).hexdigest(), 'bytes': len(b)}
    man = {'format': 'stormzone-manifest-1', 'generated': dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%MZ'),
           'note': 'PRELIMINARY reports newer than the app\'s built-in records. Not quality-controlled; NOAA replaces them with official data months later.',
           'base': 'https://lvillelabs.com/stormzone/data/recent/', 'since': {'spc': cfg['spc_since'], 'flood': cfg['flood_since'], 'usgs': cfg['usgs_since'], 'nhc_years': years},
           'through': {'spc': spc_last, 'usgs': today.isoformat(), 'nhc': today.isoformat()}, 'counts': counts, 'files': listing}
    open(man_path + '.tmp', 'w').write(json.dumps(man, indent=1)); os.replace(man_path + '.tmp', man_path)
    print(json.dumps({k: man[k] for k in ('generated', 'through', 'counts')}), len(listing), 'files')


if __name__ == '__main__':
    main()
