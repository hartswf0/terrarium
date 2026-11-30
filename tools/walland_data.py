#!/usr/bin/env python3
"""Collect buildings, roads and named places for the Walland survey extent
and write them as one compact file, data/walland-world.json.

Source order: Overture Maps (OpenStreetMap + Microsoft + other footprints,
merged and de-duplicated), then OpenStreetMap via Overpass in small tiles
if Overture is unavailable. Runs on GitHub Actions; the page reads the
file from its own site, so nothing has to be fetched in the visitor's browser.
"""
import json, os, subprocess, sys, time, urllib.parse, urllib.request, datetime

S, W, N, E = 35.650, -83.920, 35.800, -83.700
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'data', 'walland-world.json')
TMP = os.environ.get('RUNNER_TEMP', '/tmp')


def r6(c):
    return [round(float(c[0]), 6), round(float(c[1]), 6)]


def inside(ring):
    return any(W <= p[0] <= E and S <= p[1] <= N for p in ring)


def as_dict(v):
    if isinstance(v, str):
        try:
            return json.loads(v)
        except Exception:
            return {}
    return v if isinstance(v, dict) else {}


def name_of(props):
    n = as_dict(props.get('names'))
    return n.get('primary') or props.get('name') or None


def num(v):
    try:
        f = float(v)
        return round(f, 1) if f == f and f > 0 else None
    except Exception:
        return None


def source_of(props):
    src = props.get('sources')
    if isinstance(src, str):
        try:
            src = json.loads(src)
        except Exception:
            src = None
    if isinstance(src, list) and src and isinstance(src[0], dict):
        return src[0].get('dataset') or 'unknown'
    return 'unknown'


def overture(kind):
    path = os.path.join(TMP, 'walland-%s.geojson' % kind)
    cmd = ['overturemaps', 'download', '--bbox=%s,%s,%s,%s' % (W, S, E, N), '-f', 'geojson', '--type=%s' % kind, '-o', path]
    print('+', ' '.join(cmd), flush=True)
    subprocess.run(cmd, check=True, timeout=1500)
    with open(path) as f:
        return json.load(f).get('features', [])


def outer_rings(geom):
    if not geom:
        return []
    t, c = geom.get('type'), geom.get('coordinates')
    if t == 'Polygon':
        return [c[0]] if c else []
    if t == 'MultiPolygon':
        return [p[0] for p in c if p]
    return []


def lines(geom):
    if not geom:
        return []
    t, c = geom.get('type'), geom.get('coordinates')
    if t == 'LineString':
        return [c]
    if t == 'MultiLineString':
        return list(c)
    return []


def from_overture():
    world = {'buildings': [], 'roads': [], 'places': [], 'by_source': {}}
    for f in overture('building'):
        p = f.get('properties') or {}
        for ring in outer_rings(f.get('geometry')):
            if len(ring) < 4 or not inside(ring):
                continue
            src = source_of(p)
            world['by_source'][src] = world['by_source'].get(src, 0) + 1
            b = {'p': [r6(c) for c in ring]}
            for key, val in (('h', num(p.get('height'))), ('f', num(p.get('num_floors'))), ('c', p.get('class') or p.get('subtype')),
                             ('n', name_of(p)), ('rs', p.get('roof_shape')), ('rh', num(p.get('roof_height')))):
                if val:
                    b[key] = val
            world['buildings'].append(b)
    for f in overture('segment'):
        p = f.get('properties') or {}
        if (p.get('subtype') or 'road') != 'road':
            continue
        for line in lines(f.get('geometry')):
            if len(line) < 2 or not inside(line):
                continue
            r = {'p': [r6(c) for c in line], 'c': p.get('class') or 'unclassified'}
            n = name_of(p)
            if n:
                r['n'] = n
            world['roads'].append(r)
    try:
        for f in overture('place'):
            p, g = f.get('properties') or {}, f.get('geometry') or {}
            n = name_of(p)
            if not n or g.get('type') != 'Point':
                continue
            cat = as_dict(p.get('categories')).get('primary') or (p.get('basic_category') or '')
            world['places'].append({'n': n, 'p': r6(g['coordinates']), 'k': cat})
    except Exception as e:  # places are optional
        print('places skipped:', e, flush=True)
    world['source'] = 'Overture Maps (OpenStreetMap, Microsoft and other open building footprints, merged)'
    return world


def overpass(q):
    last = None
    for host in ('https://overpass-api.de/api/interpreter', 'https://overpass.private.coffee/api/interpreter', 'https://overpass.kumi.systems/api/interpreter'):
        for attempt in range(2):
            try:
                req = urllib.request.Request(host, data=urllib.parse.urlencode({'data': q}).encode(), headers={'User-Agent': 'walland-survey-data/1.0'})
                with urllib.request.urlopen(req, timeout=180) as r:
                    j = json.load(r)
                if j.get('remark') and not j.get('elements'):
                    raise RuntimeError(j['remark'])
                return j.get('elements', [])
            except Exception as e:
                last = e
                print('  overpass', host, 'failed:', e, flush=True)
                time.sleep(8)
    raise RuntimeError('overpass unavailable: %s' % last)


def from_osm():
    world = {'buildings': [], 'roads': [], 'places': [], 'by_source': {}}
    seen, T = set(), 4
    for i in range(T):
        for j in range(T):
            s, n = S + (N - S) * i / T, S + (N - S) * (i + 1) / T
            w, e = W + (E - W) * j / T, W + (E - W) * (j + 1) / T
            q = '[out:json][timeout:120][bbox:%f,%f,%f,%f];(way[building];way[highway];node[amenity][name];node[historic][name];);out tags geom qt;' % (s, w, n, e)
            for el in overpass(q):
                key = (el.get('type'), el.get('id'))
                if key in seen:
                    continue
                seen.add(key)
                tg = el.get('tags') or {}
                if el.get('type') == 'node':
                    if tg.get('name'):
                        world['places'].append({'n': tg['name'], 'p': r6([el['lon'], el['lat']]), 'k': tg.get('amenity') or tg.get('historic') or ''})
                    continue
                pts = [r6([g['lon'], g['lat']]) for g in el.get('geometry') or [] if g]
                if len(pts) < 2:
                    continue
                if tg.get('building') and len(pts) >= 4:
                    b = {'p': pts}
                    lv = num(tg.get('building:levels'))
                    for key2, val in (('h', num(str(tg.get('height', '')).replace('m', '').strip())), ('f', lv), ('c', tg['building'] if tg['building'] != 'yes' else None),
                                      ('n', tg.get('name')), ('rs', tg.get('roof:shape'))):
                        if val:
                            b[key2] = val
                    world['buildings'].append(b)
                elif tg.get('highway'):
                    r = {'p': pts, 'c': tg['highway']}
                    if tg.get('ref') or tg.get('name'):
                        r['n'] = tg.get('ref') or tg.get('name')
                    world['roads'].append(r)
            time.sleep(2)
    world['by_source']['OpenStreetMap'] = len(world['buildings'])
    world['source'] = 'OpenStreetMap via Overpass'
    return world


def main():
    world, errors = None, []
    for label, fn in (('overture', from_overture), ('osm', from_osm)):
        try:
            cand = fn()
            print(label, 'buildings', len(cand['buildings']), 'roads', len(cand['roads']), 'places', len(cand['places']), flush=True)
            if cand['buildings'] and cand['roads']:
                world = cand
                break
            errors.append('%s returned no buildings or no roads' % label)
        except Exception as e:
            errors.append('%s: %s' % (label, e))
            print(label, 'failed:', e, flush=True)
    if not world:
        print('NO DATA COLLECTED', errors)
        sys.exit(1)
    world['bbox'] = [S, W, N, E]
    world['fetched'] = datetime.datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%SZ')
    world['notes'] = errors
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, 'w') as f:
        json.dump(world, f, separators=(',', ':'))
    print('wrote', OUT, os.path.getsize(OUT), 'bytes', world['by_source'])


if __name__ == '__main__':
    main()
