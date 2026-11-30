#!/usr/bin/env python3
"""Collect names and infrastructure for the Walland survey extent.

  names   USGS Geographic Names (GNIS) Domestic Names for Tennessee: summits, streams,
          valleys, gaps, ridges, populated places and the rest, inside the extent, plus
          populated places up to 45 km outside it so the page can point at them.
  infra   Overture Maps infrastructure: bridges, dams, towers, substations, power lines.
  water   Overture Maps named water lines (for creek and river names along their length).

Writes data/walland-names.json and a log. Each source is independent.
"""
import io, json, math, os, re, subprocess, sys, time, traceback, zipfile, datetime, csv

S, W, N, E = 35.650, -83.920, 35.800, -83.700
C_LAT, C_LON = 35.7281, -83.8133
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'data')
TMP = os.environ.get('RUNNER_TEMP', '/tmp')
LOG = []


def log(*a):
    s = ' '.join(str(x) for x in a)
    print(s, flush=True)
    LOG.append(s)


def km(lat, lon):
    return math.hypot((lon - C_LON) * 111.32 * math.cos(math.radians(C_LAT)), (lat - C_LAT) * 110.95)


def collect_gnis():
    import requests
    base = 'https://prd-tnm.s3.amazonaws.com/'
    keys = []
    for prefix in ('StagedProducts/GeographicNames/DomesticNames/', 'StagedProducts/GeographicNames/'):
        try:
            r = requests.get(base, params={'list-type': 2, 'prefix': prefix, 'max-keys': 1000}, timeout=60)
            r.raise_for_status()
            keys = [k for k in re.findall(r'<Key>([^<]+)</Key>', r.text) if re.search(r'_TN[_.]', k) and k.lower().endswith('.zip')]
            log('gnis: listing', prefix, 'TN files', keys[:6])
            if keys:
                break
        except Exception as e:
            log('gnis: listing failed', prefix, repr(e)[:120])
    keys.sort(key=lambda k: (0 if 'text' in k.lower() else 1, len(k)))
    if not keys:
        keys = ['StagedProducts/GeographicNames/DomesticNames/DomesticNames_TN_Text.zip']
    r = requests.get(base + keys[0], timeout=300)
    r.raise_for_status()
    z = zipfile.ZipFile(io.BytesIO(r.content))
    member = [m for m in z.namelist() if m.lower().endswith('.txt')][0]
    text = z.read(member).decode('utf-8-sig', 'replace')
    lines = text.splitlines()
    delim = '|' if lines[0].count('|') > 4 else '\t' if '\t' in lines[0] else ','
    head = [h.strip().lower() for h in lines[0].split(delim)]
    log('gnis: file', keys[0], member, len(lines), 'rows; columns', head[:20])

    def col(*subs):
        for i, h in enumerate(head):
            if all(s in h for s in subs):
                return i
        return None
    ci = {'name': col('feature', 'name'), 'cls': col('feature', 'class'), 'lat': col('prim', 'lat', 'dec'), 'lon': col('prim', 'long', 'dec'), 'county': col('county', 'name')}
    if None in (ci['name'], ci['cls'], ci['lat'], ci['lon']):
        raise RuntimeError('unexpected columns: %s' % head)
    inside, off = [], []
    for row in csv.reader(lines[1:], delimiter=delim, quoting=csv.QUOTE_NONE):
        try:
            lat, lon = float(row[ci['lat']]), float(row[ci['lon']])
        except Exception:
            continue
        if not lat or not lon:
            continue
        name, cls = row[ci['name']].strip(), row[ci['cls']].strip()
        if S <= lat <= N and W <= lon <= E:
            inside.append([name, cls, round(lat, 6), round(lon, 6)])
        elif cls in ('Populated Place', 'Summit', 'Civil') and km(lat, lon) <= 45:
            off.append([name, cls, round(lat, 6), round(lon, 6)])
    classes = {}
    for n in inside:
        classes[n[1]] = classes.get(n[1], 0) + 1
    log('gnis: inside', len(inside), classes)
    log('gnis: outside within 45 km', len(off))
    return inside, off


def overture(kind):
    path = os.path.join(TMP, 'walland-%s.geojson' % kind)
    cmd = ['overturemaps', 'download', '--bbox=%s,%s,%s,%s' % (W, S, E, N), '-f', 'geojson', '--type=%s' % kind, '-o', path]
    print('+', ' '.join(cmd), flush=True)
    subprocess.run(cmd, check=True, timeout=1500)
    with open(path) as f:
        return json.load(f).get('features', [])


def as_dict(v):
    if isinstance(v, str):
        try:
            return json.loads(v)
        except Exception:
            return {}
    return v if isinstance(v, dict) else {}


def r6(c):
    return [round(float(c[0]), 6), round(float(c[1]), 6)]


def centre(geom):
    t, c = geom.get('type'), geom.get('coordinates')
    if t == 'Point':
        return r6(c)
    pts = c if t == 'LineString' else c[0] if t == 'Polygon' else c[0][0] if t == 'MultiPolygon' else c[0] if t == 'MultiLineString' else None
    if not pts:
        return None
    return r6([sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts)])


KEEP = re.compile(r'bridge|dam|weir|tower|substation|plant|power_line|minor_line|water_tower|pipeline|aqueduct|viaduct|cutline|airport|runway|helipad|railway|station|pier|lock|mast|cell|generator|transformer|sewage|reservoir|tunnel|ford|picnic|camp|trail|viewpoint|lookout|quarry', re.I)


def collect_infra():
    pts, lines, kinds = [], [], {}
    for f in overture('infrastructure'):
        p, g = f.get('properties') or {}, f.get('geometry') or {}
        cls = p.get('class') or p.get('subtype') or ''
        name = as_dict(p.get('names')).get('primary')
        if not name and not KEEP.search(cls):
            continue
        if cls in ('power_pole', 'power_tower') and not name:
            continue
        kinds[cls] = kinds.get(cls, 0) + 1
        if g.get('type') == 'LineString' and cls in ('power_line', 'minor_line', 'pipeline', 'cutline'):
            lines.append({'c': cls, 'n': name, 'p': [r6(c) for c in g['coordinates']]})
        else:
            c = centre(g)
            if c and W <= c[0] <= E and S <= c[1] <= N:
                pts.append([name, cls, c[1], c[0]])
    log('infra: points', len(pts), 'lines', len(lines), dict(sorted(kinds.items(), key=lambda kv: -kv[1])[:25]))
    return pts, lines


def collect_water():
    seen = {}
    for f in overture('water'):
        p, g = f.get('properties') or {}, f.get('geometry') or {}
        name = as_dict(p.get('names')).get('primary')
        if not name or g.get('type') not in ('LineString', 'MultiLineString', 'Polygon', 'MultiPolygon'):
            continue
        c = centre(g)
        if not c or not (W <= c[0] <= E and S <= c[1] <= N):
            continue
        n = len(g['coordinates']) if g['type'] == 'LineString' else 1
        if name not in seen or n > seen[name][0]:
            seen[name] = (n, [name, p.get('class') or p.get('subtype') or 'water', c[1], c[0]])
    out = [v[1] for v in seen.values()]
    log('water: named', len(out))
    return out


def main():
    man = {'bbox': [S, W, N, E], 'names': [], 'off': [], 'infra': {'pts': [], 'lines': []}, 'water': []}
    path = os.path.join(ROOT, 'walland-names.json')
    if os.path.exists(path):
        try:
            man.update(json.load(open(path)))
        except Exception:
            pass
    for key, fn in (('gnis', collect_gnis), ('infra', collect_infra), ('water', collect_water)):
        t0 = time.time()
        try:
            res = fn()
            if key == 'gnis':
                man['names'], man['off'] = res
            elif key == 'infra':
                man['infra'] = {'pts': res[0], 'lines': res[1]}
            else:
                man['water'] = res
            log(key, 'done in %ds' % (time.time() - t0))
        except Exception as e:
            log(key, 'FAILED', repr(e)[:300]); log(traceback.format_exc()[-700:])
    man['collected'] = datetime.datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%SZ')
    man['sources'] = {'names': 'USGS Geographic Names Information System, Domestic Names', 'infra': 'Overture Maps infrastructure', 'water': 'Overture Maps water'}
    os.makedirs(ROOT, exist_ok=True)
    json.dump(man, open(path, 'w'), separators=(',', ':'))
    open(os.path.join(ROOT, 'walland-names.log'), 'w').write('\n'.join(LOG) + '\n')


if __name__ == '__main__':
    main()
