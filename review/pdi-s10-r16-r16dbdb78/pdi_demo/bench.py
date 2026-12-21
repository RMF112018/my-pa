"""Paired route benchmark on identical frozen units (R14_OCR_UNITS.csv).
Reference policy (frozen): on vector-text units the PDF content stream (native route) is the source-side reference
for OCR routes ONLY; the native route is not scored against itself. Raster units have no reference: only
inter-route agreement is reported (diagnostic), and a blinded review kit is produced. No accuracy is certified.
  python -m pdi_demo.bench --db store.sqlite --units R14_OCR_UNITS.csv --ocr-dir DIR --out DIR"""
import argparse, csv, json, os, random, re, sqlite3, statistics
from collections import defaultdict
from . import common as C

ROUTES = ['ocrmac_300', 'rapidocr_300', 'tesseract_300', 'ocrmac_150', 'ocrmac_450', 'ocrmac_300_full']


def nrm(t):
    return re.sub(r'\s+', ' ', C.deconfuse(t)).strip().upper()


def lev(a, b):
    if a == b: return 0
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def words(con, sk, pi, route):
    """split segments into word boxes (proportional x split) so routes with different line grouping compare fairly"""
    out = []
    for s in con.execute('SELECT * FROM segment WHERE source_key=? AND page_index=? AND route=?', (sk, pi, route)):
        toks = s['text'].split()
        if not toks: continue
        L = sum(len(t) for t in toks) + len(toks) - 1; x = s['x0']; w = (s['x1'] - s['x0']) / max(1, L)
        for t in toks:
            out.append({'t': t, 'x0': x, 'x1': x + w * len(t), 'y0': s['y0'], 'y1': s['y1'], 'conf': s['conf']})
            x += w * (len(t) + 1)
    return out


def match(ref, hyp):
    """greedy spatial match: centre of hyp inside ref box expanded by 30% height; one-to-one"""
    used = set(); pairs = []
    grid = defaultdict(list)
    for i, h in enumerate(hyp): grid[(int((h['x0'] + h['x1']) / 80), int((h['y0'] + h['y1']) / 80))].append(i)
    for r in ref:
        cx, cy = (r['x0'] + r['x1']) / 2, (r['y0'] + r['y1']) / 2; pad = 0.3 * (r['y1'] - r['y0']) + 1
        best = None
        for gx in range(int(cx / 40) - 2, int(cx / 40) + 3):
            for gy in range(int(cy / 40) - 2, int(cy / 40) + 3):
                for i in grid.get((gx, gy), []):
                    if i in used: continue
                    h = hyp[i]; hx, hy = (h['x0'] + h['x1']) / 2, (h['y0'] + h['y1']) / 2
                    if r['x0'] - pad <= hx <= r['x1'] + pad and r['y0'] - pad <= hy <= r['y1'] + pad:
                        d = abs(hx - cx) + abs(hy - cy)
                        if best is None or d < best[0]: best = (d, i)
        if best: used.add(best[1]); pairs.append((r, hyp[best[1]]))
        else: pairs.append((r, None))
    return pairs, len(hyp) - len(used)


def main(argv=None):
    ap = argparse.ArgumentParser(); ap.add_argument('--db'); ap.add_argument('--units'); ap.add_argument('--ocr-dir'); ap.add_argument('--out')
    a = ap.parse_args(argv)
    con = sqlite3.connect(a.db); con.row_factory = sqlite3.Row
    units = [l.strip().split(',') for l in open(a.units) if l.startswith('U-')]
    os.makedirs(a.out, exist_ok=True)
    rows = []; field_rows = []; agree_rows = []
    cost = {}
    for r in csv.DictReader(open(os.path.join(a.ocr_dir, 'index.csv'))):
        js = json.load(open(os.path.join(a.ocr_dir, r['file'])))
        route = '%s_%s%s' % (js['engine'], js['dpi'], '_full' if js['tile_px'] > 20000 else '')
        cost[(r['unit'], route)] = (js['elapsed_s'], js['peak_rss_mb'], js['n_merged'], len(js['tile_errors']))
    for u in units:
        uid, sk, pi = u[0], u[1], int(u[2])
        nat = words(con, sk, pi, 'native')
        vector = len(nat) >= 300
        for rt in ROUTES:
            hyp = words(con, sk, pi, rt)
            if not hyp and (uid, rt) not in cost: continue
            el, rss, nm, terr = cost.get((uid, rt), (None, None, None, None))
            if vector:
                pairs, extra = match(nat, hyp)
                n = len(pairs); found = [p for p in pairs if p[1]]
                raw_ok = sum(1 for r_, h in found if r_['t'] == h['t'])
                nrm_ok = sum(1 for r_, h in found if nrm(r_['t']) == nrm(h['t']))
                ce = sum(lev(nrm(r_['t']), nrm(h['t']) if h else '') for r_, h in pairs); cn = sum(len(nrm(r_['t'])) for r_, h in pairs)
                rows.append({'unit': uid, 'source_key': sk, 'page': pi + 1, 'reference': 'native content stream', 'route': rt, 'ref_words': n, 'detected': len(found),
                             'exact_raw': raw_ok, 'exact_norm': nrm_ok, 'recall_norm': round(nrm_ok / n, 4) if n else '', 'unmatched_hyp_words': extra,
                             'precision_norm_proxy': round(nrm_ok / max(1, len(hyp)), 4), 'cer_norm': round(ce / cn, 4) if cn else '', 'char_errors': ce, 'ref_chars': cn,
                             'elapsed_s': el, 'peak_rss_mb': rss, 'tile_errors': terr})
            else:
                rows.append({'unit': uid, 'source_key': sk, 'page': pi + 1, 'reference': 'NONE (raster; agreement only)', 'route': rt, 'ref_words': '', 'detected': len(hyp),
                             'exact_raw': '', 'exact_norm': '', 'recall_norm': '', 'unmatched_hyp_words': '', 'precision_norm_proxy': '', 'cer_norm': '', 'char_errors': '', 'ref_chars': '',
                             'elapsed_s': el, 'peak_rss_mb': rss, 'tile_errors': terr})
        # field level: typed cells/codes per route vs native typed cells (vector units)
        nat_f = {(C.norm_key(o['subject']), o['attribute'].upper()): o for o in con.execute("SELECT * FROM observation WHERE source_key=? AND page_index=? AND route='native' AND kind='table_cell'", (sk, pi))}
        nat_codes = {o['subject'] for o in con.execute("SELECT subject FROM observation WHERE source_key=? AND page_index=? AND route='native' AND kind IN ('code_definition','code_mention')", (sk, pi))}
        for rt in ['native'] + ROUTES:
            f = list(con.execute("SELECT * FROM observation WHERE source_key=? AND page_index=? AND route=? AND kind='table_cell'", (sk, pi, rt)))
            codes = {o['subject'] for o in con.execute("SELECT subject FROM observation WHERE source_key=? AND page_index=? AND route=? AND kind IN ('code_definition','code_mention')", (sk, pi, rt))}
            if not f and not codes and rt != 'native': continue
            ok = wrongrow = false_acc = dup = label_mm = 0; seen = set()
            for o in f:
                k = (C.norm_key(o['subject']), o['attribute'].upper())
                if k in seen: dup += 1
                seen.add(k)
                if not vector or rt == 'native': continue
                # locate the native cell of the same column whose value box overlaps this cell's value position
                same_pos = [v for v in nat_f.values() if v['attribute'].upper() == o['attribute'].upper() and abs(v['y1'] - o['y1']) < 4 and abs(v['x1'] - o['x1']) < 25]
                if same_pos and nrm(same_pos[0]['value_raw']) == nrm(o['value_raw']):
                    if C.norm_key(same_pos[0]['subject']) == k[0]: ok += 1
                    else: label_mm += 1
                elif any(nrm(v['value_raw']) == nrm(o['value_raw']) and v['attribute'].upper() == o['attribute'].upper() for v in nat_f.values()): wrongrow += 1
                else: false_acc += 1
            field_rows.append({'unit': uid, 'route': rt, 'reference': 'native typed cells' if vector else 'NONE', 'cells': len(f), 'native_cells': len(nat_f),
                               'value_unit_location_correct': ok if vector and rt != 'native' else '', 'wrong_row': wrongrow if vector and rt != 'native' else '',
                               'false_accept_or_unmatched': false_acc if vector and rt != 'native' else '', 'correct_value_wrong_label_text': label_mm if vector and rt != 'native' else '', 'duplicates': dup,
                               'codes_found': len(codes), 'codes_native': len(nat_codes) if vector else '',
                               'codes_recall_vs_native': round(len(codes & nat_codes) / len(nat_codes), 4) if vector and nat_codes and rt != 'native' else ''})
        # agreement among OCR routes (all units)
        R = {rt: words(con, sk, pi, rt) for rt in ('ocrmac_300', 'rapidocr_300', 'tesseract_300')}
        base = R['ocrmac_300']
        if base:
            agree2 = agree3 = n = 0
            p_r, _ = match(base, R['rapidocr_300']); p_t, _ = match(base, R['tesseract_300'])
            for (b, hr), (_, ht) in zip(p_r, p_t):
                n += 1
                v = [nrm(b['t']), nrm(hr['t']) if hr else None, nrm(ht['t']) if ht else None]
                c = max(v.count(x) for x in v if x)
                agree2 += c >= 2; agree3 += c == 3
            agree_rows.append({'unit': uid, 'vision_words': n, 'agree_2of3': agree2, 'agree_3of3': agree3, 'rate_2of3': round(agree2 / n, 4), 'rate_3of3': round(agree3 / n, 4),
                               'reference_available': 'native' if vector else 'none'})
    def w(name, rs):
        if not rs: return
        with open(os.path.join(a.out, name), 'w', newline='') as f:
            cw = csv.DictWriter(f, fieldnames=list(rs[0])); cw.writeheader(); cw.writerows(rs)
    w('R14_ROUTE_TEXT_BENCH.csv', rows); w('R14_ROUTE_FIELD_BENCH.csv', field_rows); w('R14_ROUTE_AGREEMENT.csv', agree_rows)
    # pooled + clustered bootstrap by source family (unit) for vector units
    summ = {}
    for rt in ROUTES:
        rs = [r for r in rows if r['route'] == rt and r['ref_chars'] not in ('', 0)]
        if not rs: continue
        ce = sum(r['char_errors'] for r in rs); cn = sum(r['ref_chars'] for r in rs)
        rec = sum(r['exact_norm'] for r in rs) / sum(r['ref_words'] for r in rs)
        boots = []
        rnd = random.Random(14)
        for _ in range(2000):
            sm = [rnd.choice(rs) for _ in rs]
            boots.append(sum(x['char_errors'] for x in sm) / max(1, sum(x['ref_chars'] for x in sm)))
        boots.sort()
        summ[rt] = {'units': len(rs), 'pooled_cer_norm': round(ce / cn, 4), 'word_recall_norm': round(rec, 4), 'cer_ci95_cluster_bootstrap': [round(boots[50], 4), round(boots[1949], 4)],
                    'total_s': round(sum(r['elapsed_s'] or 0 for r in rows if r['route'] == rt), 1), 'max_rss_mb': max((r['peak_rss_mb'] or 0) for r in rows if r['route'] == rt)}
    json.dump(summ, open(os.path.join(a.out, 'R14_ROUTE_SUMMARY.json'), 'w'), indent=1)
    print(json.dumps(summ, indent=1))


if __name__ == '__main__':
    main()
