"""Coverage / loss ledgers from the built store. Privacy-safe: opaque source keys, no paths or document names.
  python -m pdi_demo.ledgers --db store.sqlite --out DIR"""
import argparse, csv, json, os, sqlite3
from collections import Counter, defaultdict

FULL = {'NATIVE_TEXT', 'NATIVE_LOW+OCR', 'NATIVE_ENTITIES', 'STOCK_SCHEDULE'}
REASON = {
    'NATIVE_LOW_NO_OCR_BUDGET': 'fewer than 50 native words and no OCR run in this pass; raster/vector-outlined content unread (PDF-03 not met for this unit)',
    'NO_TEXT_LAYER_NO_OCR_BUDGET': 'no text layer and no OCR in this pass; content unread',
    'FAILED': 'reader failed; accountable state, no recovery credit',
    'NOT_PROCESSED': 'not processed in this run',
}


def main(argv=None):
    ap = argparse.ArgumentParser(); ap.add_argument('--db'); ap.add_argument('--out'); a = ap.parse_args(argv)
    os.makedirs(a.out, exist_ok=True)
    con = sqlite3.connect(a.db); con.row_factory = sqlite3.Row
    src = {r['source_key']: dict(r) for r in con.execute('SELECT source_key, sha256, size, issue, discipline, modality, authorized, withdrawn, status_reason FROM source')}
    seg = defaultdict(Counter)
    for r in con.execute('SELECT source_key, route, count(*) n FROM segment GROUP BY 1, 2'): seg[r['source_key']][r['route']] = r['n']
    obs = defaultdict(Counter)
    for r in con.execute("SELECT source_key, kind, count(*) n FROM observation WHERE status='current' GROUP BY 1, 2"): obs[r['source_key']][r['kind']] = r['n']
    cov = defaultdict(Counter)
    for r in con.execute('SELECT source_key, state, count(*) n FROM coverage GROUP BY 1, 2'): cov[r['source_key']][r['state']] = r['n']
    pages = {r[0]: r[1] for r in con.execute('SELECT source_key, count(*) FROM page GROUP BY 1')}
    cad = {r[0]: r[1] for r in con.execute('SELECT source_key, count(*) FROM cad_entity GROUP BY 1')}
    mdl = {r[0]: r[1] for r in con.execute('SELECT source_key, count(*) FROM model_element GROUP BY 1')}
    rows = []
    for sk, s in sorted(src.items(), key=lambda x: (x[1]['modality'], x[1]['issue'] or '', x[1]['discipline'] or '', x[0])):
        units = sum(cov[sk].values())
        full = sum(v for k, v in cov[sk].items() if k in FULL)
        rows.append({'source_key': sk, 'sha256_prefix': s['sha256'][:16], 'bytes': s['size'], 'modality': s['modality'], 'issue': s['issue'], 'discipline': s['discipline'],
                     'authorized': s['authorized'], 'withdrawn': s['withdrawn'], 'pages': pages.get(sk, ''), 'units': units, 'units_read': full, 'units_unread_or_failed': units - full,
                     'states': ';'.join('%s=%d' % kv for kv in sorted(cov[sk].items())),
                     'segments_by_route': ';'.join('%s=%d' % kv for kv in sorted(seg[sk].items())),
                     'observations_by_kind': ';'.join('%s=%d' % kv for kv in sorted(obs[sk].items())),
                     'cad_entities': cad.get(sk, ''), 'model_elements': mdl.get(sk, ''), 'status_reason': s['status_reason'] or ''})
    with open(os.path.join(a.out, 'R14_COVERAGE_LEDGER.csv'), 'w', newline='') as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0])); w.writeheader(); w.writerows(rows)
    # denominators by dimension
    summ = []
    unitrows = list(con.execute('SELECT c.state, c.modality, s.issue, s.discipline FROM coverage c JOIN source s USING(source_key)'))
    for dim in ('modality', 'issue', 'discipline'):
        agg = defaultdict(Counter)
        for r in unitrows: agg[r[dim]][r['state']] += 1
        for k, c in sorted(agg.items(), key=lambda x: str(x[0])):
            n = sum(c.values()); rd = sum(v for s_, v in c.items() if s_ in FULL)
            summ.append({'dimension': dim, 'value': k, 'units': n, 'read': rd, 'unread_or_failed': n - rd, 'read_rate': round(rd / n, 4), 'states': ';'.join('%s=%d' % kv for kv in sorted(c.items()))})
    rc = Counter()
    for r in con.execute('SELECT route, count(DISTINCT source_key || ":" || page_index) n FROM segment GROUP BY route'): rc[r[0]] = r[1]
    for k, v in sorted(rc.items()):
        summ.append({'dimension': 'route', 'value': k, 'units': v, 'read': v, 'unread_or_failed': '', 'read_rate': '', 'states': 'pages with >=1 segment from this route'})
    st = Counter(r['state'] for r in unitrows)
    for k, v in sorted(st.items()):
        summ.append({'dimension': 'state', 'value': k, 'units': v, 'read': v if k in FULL else 0, 'unread_or_failed': 0 if k in FULL else v, 'read_rate': '', 'states': REASON.get(k, 'read')})
    with open(os.path.join(a.out, 'R14_COVERAGE_DENOMINATORS.csv'), 'w', newline='') as f:
        w = csv.DictWriter(f, fieldnames=list(summ[0])); w.writeheader(); w.writerows(summ)
    # loss register: every unit not fully read, plus build-log anomalies
    loss = []
    for r in con.execute('SELECT c.unit, c.source_key, c.page_index, c.modality, c.state, c.reason, s.issue, s.discipline FROM coverage c JOIN source s USING(source_key) ORDER BY c.state, c.source_key, c.page_index'):
        if r['state'] in FULL: continue
        loss.append({'unit': r['unit'], 'source_key': r['source_key'], 'page': (r['page_index'] + 1) if r['page_index'] is not None and r['page_index'] >= 0 else '', 'modality': r['modality'],
                     'issue': r['issue'], 'discipline': r['discipline'], 'state': r['state'], 'reason': REASON.get(r['state'], '') + ((' | ' + r['reason'][:160]) if r['reason'] else ''),
                     'recoverable_by': 'selective OCR (Vision 300 dpi tiled) under heavy gate' if 'OCR' in r['state'] else ('decoder repair / alternate reader' if r['state'] == 'FAILED' else 'scheduled reader run')})
    for r in con.execute("SELECT unit, action, detail FROM build_log WHERE action NOT IN ('processed','start','end','skipped_unchanged')"):
        loss.append({'unit': 'build_log', 'source_key': r['unit'], 'page': '', 'modality': '', 'issue': '', 'discipline': '', 'state': r['action'], 'reason': (r['detail'] or '')[:200], 'recoverable_by': ''})
    with open(os.path.join(a.out, 'R14_LOSS_REGISTER.csv'), 'w', newline='') as f:
        w = csv.DictWriter(f, fieldnames=['unit', 'source_key', 'page', 'modality', 'issue', 'discipline', 'state', 'reason', 'recoverable_by']); w.writeheader(); w.writerows(loss)
    tot = {'sources': len(src), 'units': len(unitrows), 'units_read': sum(1 for r in unitrows if r['state'] in FULL), 'loss_rows': len(loss),
           'pages': sum(pages.values()), 'segments': con.execute('SELECT count(*) FROM segment').fetchone()[0],
           'observations_current': con.execute("SELECT count(*) FROM observation WHERE status='current'").fetchone()[0],
           'cad_entities': sum(cad.values()), 'model_elements': sum(mdl.values()), 'states': dict(st)}
    json.dump(tot, open(os.path.join(a.out, 'R14_COVERAGE_TOTALS.json'), 'w'), indent=1)
    print(json.dumps(tot, indent=1))


if __name__ == '__main__':
    main()
