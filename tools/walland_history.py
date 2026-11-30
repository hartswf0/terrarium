#!/usr/bin/env python3
"""Collect dated layers for the Walland survey extent:

  topo     USGS Historical Topographic Map Collection sheets (public domain scans)
  aerial   NAIP aerial photography, earliest and latest year available
  cover    LCMAP annual land cover, selected years 1985-2021

Everything is resampled to the survey's lon/lat box and written under data/.
Each source is independent: one failing does not stop the others. A log is
always written so a failed run can be diagnosed from the repository.
"""
import base64, io, json, os, re, sys, time, traceback, datetime, tempfile
import numpy as np

S, W, N, E = 35.650, -83.920, 35.800, -83.700
WALLAND = (-83.8133, 35.7281)
IMG_W, IMG_H = 2048, 1714          # image layers
GRID_W, GRID_H = 792, 540          # land-cover grids (matches the page's ground grid)
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'data')
HIST = os.path.join(ROOT, 'hist')
LOG = []


def log(*a):
    s = ' '.join(str(x) for x in a)
    print(s, flush=True)
    LOG.append(s)


def save_jpeg(arr, name, q=78):
    from PIL import Image
    os.makedirs(HIST, exist_ok=True)
    path = os.path.join(HIST, name)
    Image.fromarray(arr[:, :, :3].astype(np.uint8)).save(path, 'JPEG', quality=q, optimize=True)
    log('  wrote', name, os.path.getsize(path), 'bytes')
    return 'data/hist/' + name


def warp_into(src, dst, clip=None, resampling=None):
    """Reproject an open rasterio dataset into dst (H,W,3 uint8), writing only where it has data."""
    import rasterio
    from rasterio.warp import reproject, Resampling
    from rasterio.transform import from_bounds
    h, w = dst.shape[:2]
    tr = from_bounds(W, S, E, N, w, h)
    bands = min(3, src.count)
    out = np.zeros((3, h, w), np.uint8)
    mask = np.zeros((h, w), np.uint8)
    cmap = None
    if src.count == 1:
        try:
            cmap = src.colormap(1)
        except Exception:
            cmap = None
    if cmap:
        idx = np.zeros((h, w), np.uint8)
        reproject(rasterio.band(src, 1), idx, dst_transform=tr, dst_crs='EPSG:4326', resampling=Resampling.nearest)
        lut = np.zeros((256, 3), np.uint8)
        for k, v in cmap.items():
            lut[k] = v[:3]
        out = np.moveaxis(lut[idx], 2, 0)
    else:
        for b in range(bands):
            reproject(rasterio.band(src, b + 1), out[b], dst_transform=tr, dst_crs='EPSG:4326', resampling=resampling or Resampling.bilinear)
        if bands == 1:
            out[1] = out[0]; out[2] = out[0]
    reproject(np.full((src.height, src.width), 255, np.uint8), mask, src_transform=src.transform, src_crs=src.crs,
              dst_transform=tr, dst_crs='EPSG:4326', resampling=Resampling.nearest)
    ok = mask > 0
    if clip:
        xs = W + (np.arange(w) + 0.5) * (E - W) / w
        ys = N - (np.arange(h) + 0.5) * (N - S) / h
        ok &= ((xs >= clip[0]) & (xs <= clip[2]))[None, :] & ((ys >= clip[1]) & (ys <= clip[3]))[:, None]
    for b in range(3):
        dst[:, :, b][ok] = out[b][ok]
    return int(ok.sum())


# ------------------------------------------------------------------ topo maps
def collect_topo():
    import requests, rasterio
    maps = []
    QUADS = {'Kinzel Springs': [-83.875, 35.625, -83.75, 35.75], 'Wildwood': [-83.875, 35.75, -83.75, 35.875], 'Blockhouse': [-84.0, 35.625, -83.875, 35.75],
             'Maryville': [-84.0, 35.75, -83.875, 35.875], 'Wear Cove': [-83.75, 35.625, -83.625, 35.75], 'Walden Creek': [-83.75, 35.75, -83.625, 35.875]}

    def add(href, box, has, title=''):
        m = re.search(r'_(\d{4})_(\d{4,7})_geo\.tif$', href, re.I)
        if not m:
            return
        name = re.sub(r'^.*/[A-Z]{2}_(.+?)_\d+_\d{4}_\d+_geo\.tif$', r'\1', href)
        maps.append({'year': int(m.group(1)), 'scale': int(m.group(2)), 'box': box, 'href': href, 'title': title, 'quad': name, 'has': has})

    try:                                                              # 1) the product API, which knows each sheet's extent
        url = 'https://tnmaccess.nationalmap.gov/api/v1/products'
        items, offset = [], 0
        while True:
            j = None
            for attempt in range(3):
                try:
                    r = requests.get(url, params={'datasets': 'Historical Topographic Maps', 'bbox': '%s,%s,%s,%s' % (W, S, E, N), 'prodFormats': 'GeoTIFF',
                                                  'max': 50, 'offset': offset, 'outputFormat': 'JSON'}, timeout=75)
                    r.raise_for_status(); j = r.json(); break
                except Exception as e:
                    log('topo: api attempt', attempt, repr(e)[:120]); time.sleep(6)
            if j is None:
                raise RuntimeError('product API did not answer')
            got = j.get('items', []); items += got; offset += len(got)
            if not got or offset >= int(j.get('total') or 0) or offset > 600:
                break
        for it in items:
            href = it.get('downloadURL') or ''
            if not href.lower().endswith('.tif'):
                u = it.get('urls') or {}
                href = u.get('GeoTIFF') or u.get('TIFF') or href
            bb = it.get('boundingBox') or {}
            try:
                box = [float(bb['minX']), float(bb['minY']), float(bb['maxX']), float(bb['maxY'])]
            except Exception:
                continue
            add(href, box, box[0] <= WALLAND[0] <= box[2] and box[1] <= WALLAND[1] <= box[3], it.get('title', ''))
        log('topo: api sheets', len(maps))
    except Exception as e:
        log('topo: api unavailable,', repr(e)[:160])
    if not maps:                                                      # 2) the public file store, listed by sheet name
        import urllib.parse
        base = 'https://prd-tnm.s3.amazonaws.com/'
        for name in list(QUADS) + ['Knoxville', 'Mount Guyot', 'Loudon']:
            try:
                r = requests.get(base, params={'list-type': 2, 'prefix': 'StagedProducts/Maps/HistoricalTopo/GeoTIFF/TN/TN_%s_' % name, 'max-keys': 500}, timeout=60)
                r.raise_for_status()
                keys = re.findall(r'<Key>([^<]+_geo\.tif)</Key>', r.text)
                log('topo: store', name, len(keys))
                for k in keys:
                    k = k.replace('&amp;', '&')
                    href = base + urllib.parse.quote(k)
                    sc = re.search(r'_(\d{4,7})_geo\.tif$', k)
                    small = sc and int(sc.group(1)) >= 48000
                    if name in QUADS and not small:
                        add(href.replace('%20', ' '), QUADS[name], name == 'Kinzel Springs')
                    elif small and name in ('Knoxville', 'Kinzel Springs', 'Maryville'):
                        add(href.replace('%20', ' '), None, True)
            except Exception as e:
                log('topo: store', name, 'failed', repr(e)[:120])
    log('topo: usable sheets', len(maps), sorted({(m['year'], m['scale']) for m in maps}))
    if not maps:
        return []
    picks = []
    small = sorted([m for m in maps if m['scale'] >= 48000 and m['has']], key=lambda m: (m['year'], m['scale']))
    if small:
        picks.append(('%d' % small[0]['year'], [small[0]]))
        later = [m for m in small if m['year'] >= small[0]['year'] + 25]
        if later:
            picks.append(('%d' % later[0]['year'], [later[0]]))
    big = [m for m in maps if m['scale'] < 48000]
    if big:
        years = sorted({m['year'] for m in big})
        for lo, hi, pick_latest in ((years[0], years[0] + 12, False), (years[-1] - 12, years[-1], True)):
            sel = {}
            for m in sorted(big, key=lambda m: m['year'], reverse=pick_latest):
                if lo <= m['year'] <= hi and m['quad'] not in sel:
                    sel[m['quad']] = m
            if sel:
                anchor = [m for m in sel.values() if m['has']] or list(sel.values())
                label = '%d' % anchor[0]['year']
                if not any(p[0] == label for p in picks):
                    picks.append((label, list(sel.values())[:6]))
            if years[-1] - years[0] <= 12:
                break
    layers = []
    for label, sheets in picks[:4]:
        try:
            dst = np.zeros((IMG_H, IMG_W, 3), np.uint8)
            used = []
            for m in sorted(sheets, key=lambda m: m['has']):          # the sheet holding Walland is laid last, on top
                with tempfile.NamedTemporaryFile(suffix='.tif', delete=False) as tf:
                    with requests.get(m['href'].replace(' ', '%20'), stream=True, timeout=600) as rr:
                        rr.raise_for_status()
                        for chunk in rr.iter_content(1 << 20):
                            tf.write(chunk)
                    path = tf.name
                with rasterio.open(path) as src:
                    n = warp_into(src, dst, clip=m['box'])
                os.unlink(path)
                log('  topo', label, m['quad'], m['year'], '1:%d' % m['scale'], 'pixels', n)
                if n:
                    used.append('%s %d, 1:%d' % (m['quad'], m['year'], m['scale']))
            cover = float((dst.sum(axis=2) > 0).mean())
            if cover < 0.08:
                log('  topo', label, 'covers too little, skipped', cover)
                continue
            f = save_jpeg(dst, 'topo-%s.jpg' % label)
            layers.append({'id': 'topo-' + label, 'kind': 'topo', 'year': int(label), 'label': label + ' MAP', 'file': f, 'cover': round(cover, 3),
                           'source': 'USGS Historical Topographic Map Collection', 'sheets': used})
        except Exception as e:
            log('  topo', label, 'FAILED', repr(e)); log(traceback.format_exc()[-600:])
    return layers


# ------------------------------------------------------------- planetary computer
def pc_catalog():
    import pystac_client, planetary_computer
    return pystac_client.Client.open('https://planetarycomputer.microsoft.com/api/stac/v1', modifier=planetary_computer.sign_inplace)


def collect_aerial():
    import rasterio
    cat = pc_catalog()
    items = list(cat.search(collections=['naip'], bbox=[W, S, E, N]).items())
    by = {}
    for it in items:
        by.setdefault(it.datetime.year, []).append(it)
    log('aerial: NAIP years', {y: len(v) for y, v in sorted(by.items())})
    if not by:
        return []
    years = sorted(by)
    want = [years[0], years[-1]] if len(years) > 1 else years
    mid = [y for y in years if years[0] + 5 <= y <= years[-1] - 5]
    if mid:
        want.insert(1, mid[len(mid) // 2])
    layers = []
    for y in want:
        try:
            dst = np.zeros((IMG_H, IMG_W, 3), np.uint8)
            for it in by[y]:
                with rasterio.Env(GDAL_DISABLE_READDIR_ON_OPEN='EMPTY_DIR', GDAL_HTTP_MAX_RETRY='3', GDAL_HTTP_RETRY_DELAY='2'):
                    with rasterio.open(it.assets['image'].href) as src:
                        ovr = src.overviews(1)
                        lvl = max([i for i, f in enumerate(ovr) if f <= 8] or [-1])
                    if lvl >= 0:
                        with rasterio.open(it.assets['image'].href, overview_level=lvl) as src:
                            warp_into(src, dst)
                    else:
                        with rasterio.open(it.assets['image'].href) as src:
                            warp_into(src, dst)
            cover = float((dst.sum(axis=2) > 0).mean())
            log('  aerial', y, 'tiles', len(by[y]), 'cover', round(cover, 3))
            if cover < 0.5:
                continue
            f = save_jpeg(dst, 'aerial-%d.jpg' % y, q=72)
            layers.append({'id': 'aerial-%d' % y, 'kind': 'aerial', 'year': y, 'label': '%d PHOTO' % y, 'file': f, 'cover': round(cover, 3),
                           'source': 'USDA NAIP aerial photography'})
        except Exception as e:
            log('  aerial', y, 'FAILED', repr(e)); log(traceback.format_exc()[-600:])
    return layers


def rle(arr):
    f = arr.ravel()
    ch = np.flatnonzero(np.diff(f)) + 1
    st = np.concatenate(([0], ch)); en = np.concatenate((ch, [f.size]))
    out = bytearray()
    for s, e in zip(st, en):
        v, L = int(f[s]), int(e - s)
        while L > 0:
            k = min(255, L); out += bytes((v, k)); L -= k
    return base64.b64encode(bytes(out)).decode()


def collect_cover():
    import rasterio
    from rasterio.warp import reproject, Resampling
    from rasterio.transform import from_bounds
    cat = pc_catalog()
    items = list(cat.search(collections=['usgs-lcmap-conus-v13'], bbox=[W, S, E, N]).items())
    by = {}
    for it in items:
        y = (it.datetime or datetime.datetime.fromisoformat(it.properties['start_datetime'].replace('Z', '+00:00'))).year
        by.setdefault(y, []).append(it)
    log('cover: LCMAP years', len(by), min(by) if by else None, max(by) if by else None)
    if not by:
        return None
    years = sorted(by)
    want = sorted({years[0], years[-1]} | {y for y in years if y % 6 == 3 or y in (1990, 2000, 2010)})
    tr = from_bounds(W, S, E, N, GRID_W, GRID_H)
    grids = {}
    for y in want:
        try:
            g = np.zeros((GRID_H, GRID_W), np.uint8)
            for it in by[y]:
                a = it.assets.get('lcpri')
                if a is None:
                    continue
                with rasterio.open(a.href) as src:
                    tmp = np.zeros_like(g)
                    reproject(rasterio.band(src, 1), tmp, dst_transform=tr, dst_crs='EPSG:4326', resampling=Resampling.nearest)
                    g[tmp > 0] = tmp[tmp > 0]
            if (g > 0).mean() > 0.9:
                grids[str(y)] = rle(g)
                log('  cover', y, 'classes', dict(zip(*[x.tolist() for x in np.unique(g, return_counts=True)])))
        except Exception as e:
            log('  cover', y, 'FAILED', repr(e))
    if len(grids) < 2:
        return None
    return {'w': GRID_W, 'h': GRID_H, 'years': sorted(int(y) for y in grids), 'grids': grids,
            'classes': {'1': 'developed', '2': 'cropland', '3': 'grass / shrub', '4': 'tree cover', '5': 'water', '6': 'wetland', '7': 'ice / snow', '8': 'barren'},
            'source': 'USGS LCMAP annual land cover, collection 1.3'}


def main():
    only = set(a for a in sys.argv[1:])
    man = {'bbox': [S, W, N, E], 'layers': [], 'cover': None}
    path = os.path.join(ROOT, 'walland-history.json')
    if os.path.exists(path):                                      # keep what an earlier run already collected
        try:
            old = json.load(open(path)); man['layers'] = old.get('layers', []); man['cover'] = old.get('cover')
        except Exception:
            pass
    for key, fn in (('topo', collect_topo), ('aerial', collect_aerial), ('cover', collect_cover)):
        if only and key not in only:
            continue
        t0 = time.time()
        try:
            res = fn()
            if key == 'cover':
                if res:
                    man['cover'] = res
            elif res:
                man['layers'] = [l for l in man['layers'] if l['kind'] != key] + res
            log(key, 'done in %ds' % (time.time() - t0), 'ok' if res else 'NOTHING')
        except Exception as e:
            log(key, 'FAILED', repr(e)); log(traceback.format_exc()[-900:])
    man['layers'].sort(key=lambda l: (l['year'], l['kind']))
    man['collected'] = datetime.datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%SZ')
    os.makedirs(ROOT, exist_ok=True)
    json.dump(man, open(path, 'w'), separators=(',', ':'))
    open(os.path.join(ROOT, 'walland-history.log'), 'w').write('\n'.join(LOG) + '\n')
    log('manifest layers', [l['id'] for l in man['layers']], 'cover years', (man['cover'] or {}).get('years'))


if __name__ == '__main__':
    main()
