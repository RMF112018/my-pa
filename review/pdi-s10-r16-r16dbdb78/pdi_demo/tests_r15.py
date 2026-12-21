"""R15 correction tests: F01-F05 fixtures, invalidation cases, comparator sensitivity, effective-output comparison.
  python -m pdi_demo.tests_r15 --out r15_fixtures.json
Expectations are the frozen ones in FREEZE/R15_TEST_FREEZE.json. Fixtures are synthetic (labelled FIXTURE) and built in a
throw-away directory through the real build CLI; they never touch the private real store."""
import argparse, copy, csv, json, os, shutil, sqlite3, sys, tempfile, time
from . import common as C
from . import query as Q
from . import build as B
from . import eligibility as E

RES = []


def copydb(a, b):
    src = sqlite3.connect(a); dst = sqlite3.connect(b); src.backup(dst); dst.close(); src.close()


def check(tid, group, ok, detail, kind='FIXTURE'):
    RES.append({'test': tid, 'group': group, 'kind': kind, 'pass': bool(ok), 'detail': str(detail)[:700]})
    print(('PASS ' if ok else 'FAIL ') + tid + ' :: ' + str(detail)[:170])
    return ok


# ---------------- effective-output comparator ----------------
VOLATILE = {
    'built_seq': 'build sequence number differs by construction between clean and incremental',
    'seg_id': 'surrogate autoincrement key; replaced by (route, text, rounded box) identity',
    'source_locator.verified_utc / build_log / source_state.seq': 'timestamps and job bookkeeping',
    'membership.since_seq/until_seq and inactive membership rows': 'private supersession history, intentionally retained only by incremental builds',
    'observation rows with status!=current and sources removed from pins': 'not effective (invisible through eligibility)',
}


def eff_r15_legacy(db):
    """canonical sorted records of every effective output visible through the unconstrained eligibility rule"""
    con = sqlite3.connect(db); con.row_factory = sqlite3.Row
    sc = E.Scope(); E.apply(con, sc)
    seg = {r['seg_id']: (r['route'], r['text'], round(r['x0'], 3), round(r['y0'], 3)) for r in con.execute('SELECT * FROM main.segment')}
    out = {}
    out['source'] = sorted(tuple(r) for r in con.execute('SELECT source_key, sha256, size, project, issue, discipline, modality, doc_label, authorized, withdrawn FROM source'))
    out['membership'] = sorted(tuple(r) for r in con.execute('SELECT * FROM temp.elig_m'))
    oc = [c for c in E._cols(con, 'observation') if c not in ('built_seq', 'seg_ids')]
    out['observation'] = sorted(tuple(r[c] if not isinstance(r[c], float) else round(r[c], 3) for c in oc) + (tuple(seg.get(int(x)) for x in (r['seg_ids'] or '').split(',') if x.strip().isdigit()),)
                                for r in con.execute('SELECT * FROM observation'))
    out['segment'] = sorted((r['source_key'], r['page_index'], r['route'], r['text'], round(r['x0'], 3), round(r['y0'], 3), round(r['x1'], 3), round(r['y1'], 3), r['conf'], r['raw_ref']) for r in con.execute('SELECT * FROM segment'))
    out['page'] = sorted(tuple(round(v, 3) if isinstance(v, float) else v for v in r) for r in con.execute('SELECT * FROM page'))
    out['model_element'] = sorted(tuple(r) for r in con.execute('SELECT * FROM model_element'))
    out['cad_entity'] = sorted(tuple(r) for r in con.execute('SELECT * FROM cad_entity'))
    out['cad_layer'] = sorted(tuple(r) for r in con.execute('SELECT * FROM cad_layer'))
    out['cad_block'] = sorted(tuple(r) for r in con.execute('SELECT * FROM cad_block'))
    out['coverage'] = sorted(tuple(r) for r in con.execute("SELECT c.* FROM main.coverage c JOIN main.source s USING(source_key) WHERE coalesce(s.status_reason,'')!='removed from pins'"))
    out['relation'] = sorted(tuple(r)[1:] for r in con.execute("SELECT * FROM main.relation WHERE status='current'"))
    con.close()
    return out


# R16 (D04): the comparison used by every fixture and real check is the JSON-parsing, link-resolving multiset comparator
from .compare16 import effective as eff, diff  # noqa: E402


def norm_answer(a):
    a = copy.deepcopy(a)
    for k in ('elapsed_s',): a.pop(k, None)
    ev = sorted((e['obs_id'] if not e['obs_id'].startswith('SEG-') else 'SEG', e['source_key'], e['issue'], e.get('value_raw'), e.get('physical_page')) for e in a.get('evidence', []))
    fs = sorted(re_seg(f['statement']) for f in a.get('findings', []))
    return {'status': a['status'], 'conclusion': a['conclusion'], 'evidence': ev, 'findings': fs, 'withheld': a.get('withheld', False)}


def re_seg(s):
    import re
    return re.sub(r'SEG-\d+', 'SEG', s)


def answers(db, qs):
    return {json.dumps(q, sort_keys=True): norm_answer(Q.run(db, q['q'], **{k: v for k, v in q.items() if k != 'q'})) for q in qs}


def diff_r15_legacy(a, b):
    d = {}
    for t in sorted(set(a) | set(b)):
        x, y = a.get(t), b.get(t)
        if isinstance(x, list) or isinstance(y, list):
            sx, sy = set(map(repr, x or [])), set(map(repr, y or []))
            if sx != sy: d[t] = {'only_first': len(sx - sy), 'only_second': len(sy - sx), 'sample_first': sorted(sx - sy)[:2], 'sample_second': sorted(sy - sx)[:2]}
        elif x != y:
            d[t] = {'first': x, 'second': y}
    return d


def same(name, dba, dbb, qs, group='invalidation', kind='FIXTURE', record=None):
    ea, eb = eff(dba), eff(dbb)
    d = diff(ea, eb); da = diff(answers(dba, qs), answers(dbb, qs)) if qs else {}
    counts = {t: len(v) for t, v in ea.items()}
    if record is not None: record[name] = {'tables': counts, 'record_diff': d, 'answer_diff': {k[:80]: v for k, v in da.items()}}
    return check(name, group, not d and not da, 'effective records %s; record diffs=%d answer diffs=%d %s' % (sum(counts.values()), len(d), len(da), (json.dumps(d)[:300] + json.dumps(da)[:200]) if d or da else ''), kind)


# ---------------- fixture corpus ----------------
def pdf(path, lines):
    import pymupdf
    os.makedirs(os.path.dirname(path), exist_ok=True)
    doc = pymupdf.open(); pg = doc.new_page(width=1224, height=792)
    for i, t in enumerate(lines): pg.insert_text((72, 72 + 16 * i), t, fontsize=10)
    pg.insert_text((1100, 760), lines[0].split()[0] if lines else 'X', fontsize=14)
    doc.save(path); doc.close()


def model(path, csvpath, shift):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    open(path, 'wb').write(('FIXTURE RVT ' + os.path.basename(path) + ' ' + str(shift)).encode())
    with open(csvpath, 'w', newline='') as f:
        w = csv.writer(f); w.writerow(['revit_element_id', 'ifc_type', 'name', 'level', 'x_ft', 'y_ft', 'z_ft'])
        for i in range(6):
            w.writerow([1000 + i, 'IFCPIPESEGMENT', 'Pipe %d' % i, 'L1', 10 * i + shift, 5, 0])


class Fx:
    def __init__(self):
        self.td = tempfile.mkdtemp(prefix='pdi_r15_')
        self.src = self.td + '/src'; self.mdl = self.td + '/model'; self.ocr = self.td + '/ocr'
        os.makedirs(self.mdl); os.makedirs(self.ocr)
        open(self.ocr + '/index.csv', 'w').write('file,source_key,page_index\n')
        self.files = {}

    def add_pdf(self, key, rel, lines):
        p = self.src + '/' + key + '.pdf'
        pdf(p, lines); self.files[key] = (p, rel)

    def add_model(self, key, rel, shift):
        p = self.src + '/' + key + '.rvt'
        tmp = self.td + '/tmp.csv'
        model(p, tmp, shift)
        sha = C.sha256_file(p); shutil.move(tmp, '%s/%s.elements.csv' % (self.mdl, sha[:8]))
        self.files[key] = (p, rel)

    def sk(self, key): return 'S' + C.sha256_file(self.files[key][0])[:10]

    def pins(self, name, rows):
        """rows: list of (key, rel_override or None, authorized, withdrawn)"""
        f = self.td + '/' + name
        with open(f, 'w', newline='') as fh:
            w = csv.writer(fh); w.writerow(['sha256', 'size', 'pin_sources', 'path', 'local_path', 'authorized', 'withdrawn'])
            for r in rows:
                r = r if isinstance(r, tuple) else (r,)
                key = r[0]; rel = r[1] if len(r) > 1 else None; au = r[2] if len(r) > 2 else 1; wd = r[3] if len(r) > 3 else 0
                p, rel0 = self.files[key]
                w.writerow([C.sha256_file(p), os.path.getsize(p), 'FIXTURE', rel or rel0, p, 1 if au is None else au, wd or 0])
        return f

    def build(self, pins, db, mode, *extra):
        return B.main(['--pins', pins, '--db', self.td + '/' + db, '--' + mode, '--model-dir', self.mdl, '--ocr-dir', self.ocr] + list(extra))

    def db(self, name): return self.td + '/' + name


def scope_set(a):
    return {(e['issue'], e['discipline'], e['source_key']) for e in a.get('evidence', [])}


def fixtures(record):
    fx = Fx()
    try:
        D = 'DESIGN FILES/Drawing Sets/'
        for iss, v in (('50', '80'), ('70', '100'), ('90', '120')):
            fx.add_pdf('PL' + iss, D + iss + '% CD/MEPF/FIX PLUMBING.pdf', ['P-601 WATER HEATER SCHEDULE', 'WH-1 WATER HEATER %s GAL 199 MBH' % v, 'WH-2 WATER HEATER %s GAL 150 MBH' % v])
        fx.add_pdf('EL90', D + '90% CD/MEPF/FIX ELECTRICAL.pdf', ['E-601 PANEL SCHEDULE', 'WH-1 WATER HEATER FEEDER 30A 208V', 'WH-2 WATER HEATER FEEDER 20A 208V'])
        fx.add_pdf('OTH', 'Submittals/FIX PLUMBING SUBMITTAL.pdf', ['P-1 WATER HEATER SUBMITTAL', 'WH-1 WATER HEATER 90 GAL 175 MBH'])
        for iss, sh in (('50', 0), ('70', 0), ('90', 2.0)):
            fx.add_model('M' + iss, 'DESIGN FILES/Revit & Cad/' + iss + '% CD/Revit/FIX FIRE PROTECTION.rvt', sh)
        keys = ['PL50', 'PL70', 'PL90', 'EL90', 'OTH', 'M50', 'M70', 'M90']
        P = fx.pins('all.csv', keys)
        fx.build(P, 'f.sqlite', 'clean')
        db = fx.db('f.sqlite')
        sk = {k: fx.sk(k) for k in keys}
        WH = 'What water heater capacities are scheduled?'
        WH90 = 'What water heater capacities are scheduled in the 90% plumbing set?'
        # F01
        a = Q.run(db, WH90); s = scope_set(a)
        check('F01a-nl-90-plumbing', 'F01', s and s == {('ISS-90CD', 'PLUMB', sk['PL90'])}, '%s %s' % (a['status'], sorted(s)))
        b = Q.run(db, WH, issue='ISS-90CD'); sb = scope_set(b)
        check('F01b-explicit-90-positive', 'F01', sb and {i for i, _, _ in sb} == {'ISS-90CD'} and ('ISS-90CD', 'PLUMB', sk['PL90']) in sb, '%s %s' % (b['status'], sorted(sb)))
        c = Q.run(db, WH, issue='ISS-90CD', discipline='PLUMB'); sc_ = scope_set(c)
        check('F01c-explicit-90-plumb-equals-nl', 'F01', sc_ == s and s, 'explicit issue+discipline evidence equals the natural-language scope: %s' % sorted(sc_))
        cx = Q.run(db, WH90, issue='ISS-70CD')
        check('F01d-contradiction-withheld', 'F01', cx['status'] == 'ABSTAIN' and not cx['evidence'] and not cx['findings'], cx['conclusion'][:160])
        # F02
        a = Q.run(db, WH, as_of='2026-06-01'); s = scope_set(a)
        check('F02a-asof-only-50', 'F02', s and {i for i, _, _ in s} == {'ISS-50CD'} and ('ISS-50CD', 'PLUMB', sk['PL50']) in s, '%s %s' % (a['status'], sorted(s)))
        b = Q.run(db, WH90, as_of='2026-06-01')
        check('F02b-90-and-asof-empty-withheld', 'F02', b['status'] == 'ABSTAIN' and b.get('withheld') and not b['evidence'] and not b['findings'], b['conclusion'][:200])
        bd = Q.run(db, WH, as_of='2026-08-24'); bd1 = Q.run(db, WH, as_of='2026-08-23')
        check('F02c-inclusive-boundary', 'F02', 'ISS-70CD' in {i for i, _, _ in scope_set(bd)} and 'ISS-70CD' not in {i for i, _, _ in scope_set(bd1)} and scope_set(bd1),
              'as_of=70%% date includes 70%%: %s; day before excludes it: %s' % (sorted({i for i, _, _ in scope_set(bd)}), sorted({i for i, _, _ in scope_set(bd1)})))
        un = Q.run(db, WH); asof_far = Q.run(db, WH, as_of='2030-01-01')
        check('F02d-missing-date-fail-closed', 'F02', 'ISS-OTHER' in {i for i, _, _ in scope_set(un)} and 'ISS-OTHER' not in {i for i, _, _ in scope_set(asof_far)},
              'undated ISS-OTHER source visible without a cutoff, excluded under any as-of (unknown date): %s' % asof_far['eligibility']['excluded_issues'].get('ISS-OTHER'))
        nm = Q.run(db, 'What water heater capacities are scheduled in the 90% landscape set?')
        check('F02e-no-match-withheld', 'F02', nm['status'] == 'ABSTAIN' and not nm['evidence'], nm['conclusion'][:150])
        # F03/F04 model comparisons
        MQ = 'What changed between two model issues?'
        a = Q.run(db, MQ, as_of='2026-06-01')
        check('F03-model-asof-withheld', 'F03', a['status'] == 'ABSTAIN' and a.get('withheld') and not a['evidence'] and not a['findings'] and 'pair' not in a and 'Between' not in a['conclusion'], a['conclusion'][:160])
        a = Q.run(db, MQ, issue='ISS-70CD')
        check('F04a-model-issue70-withheld', 'F04', a['status'] == 'ABSTAIN' and a.get('withheld') and not a['evidence'] and 'pair' not in a, a['conclusion'][:160])
        a = Q.run(db, MQ, as_of='2026-09-01')
        check('F04b-valid-two-issue-control', 'F04', a.get('pair') == ['ISS-50CD', 'ISS-70CD'] and all(e['issue'] in ('ISS-50CD', 'ISS-70CD') for e in a['evidence']) and a['evidence'], '%s %s' % (a.get('pair'), a['conclusion'][:120]))
        bad, mism, subst, oos = Q.resolve_citations(db, a)
        check('F04b-citations-resolve', 'F04', not bad and not mism and not subst and not oos, 'unresolved=%s mismatch=%s uncited=%d out_of_scope=%s' % (bad[:3], mism[:3], len(subst), oos[:3]))
        a = Q.run(db, 'What changed between the 70% and 50% model issues?')
        check('F04c-reversed-pair', 'F04', a.get('pair') == ['ISS-50CD', 'ISS-70CD'] and 'reversed' in a['conclusion'], a['conclusion'][:160])
        a = Q.run(db, MQ)
        check('F04d-ambiguous-withheld', 'F04', a['status'] == 'ABSTAIN' and 'ambiguous' in a['conclusion'] and not a['evidence'], a['conclusion'][:160])
        a = Q.run(db, 'What changed between the 50%, 70% and 90% model issues?')
        check('F04e-three-named-withheld', 'F04', a['status'] == 'ABSTAIN' and 'ambiguous' in a['conclusion'], a['conclusion'][:160])
        a = Q.run(db, 'What changed between the 50% and 90% model issues?')
        check('F04f-named-valid-pair', 'F04', a.get('pair') == ['ISS-50CD', 'ISS-90CD'] and 'common displacement exists' in a['conclusion'] and 'No physical movement is concluded' in a['conclusion'], a['conclusion'][:200])
        a = Q.run(db, 'What changed between the 50% and 90% model issues?', as_of='2026-09-01')
        check('F04g-named-pair-ineligible-endpoint', 'F04', a['status'] == 'ABSTAIN' and not a['evidence'], a['conclusion'][:160])
        QS = [{'q': WH}, {'q': WH90}, {'q': WH, 'as_of': '2026-06-01'}, {'q': MQ, 'as_of': '2026-09-01'}, {'q': 'What changed between the 50% and 90% model issues?'}]
        # F05 reclassification of identical bytes
        fx.add_pdf('RC', D + '50% CD/MEPF/FIX RECLASS PLUMBING.pdf', ['P-602 WATER HEATER SCHEDULE', 'WH-9 WATER HEATER 60 GAL 120 MBH'])
        base = [k for k in keys if k != 'OTH']
        p50 = fx.pins('rc50.csv', base + [('RC', None)]); p70 = fx.pins('rc70.csv', base + [('RC', D + '70% CD/MEPF/FIX RECLASS PLUMBING.pdf')])
        fx.build(p50, 'rc_inc.sqlite', 'clean'); fx.build(p70, 'rc_inc.sqlite', 'incremental'); fx.build(p70, 'rc_clean70.sqlite', 'clean')
        con = sqlite3.connect(fx.db('rc_inc.sqlite'))
        act = con.execute('SELECT issue FROM membership WHERE source_key=? AND active=1', (fx.sk('RC'),)).fetchall()
        hist = con.execute('SELECT issue, until_seq FROM membership WHERE source_key=? AND active=0', (fx.sk('RC'),)).fetchall()
        con.close()
        vis = {e['source_key'] for e in Q.run(fx.db('rc_inc.sqlite'), WH, issue='ISS-70CD')['evidence']}
        check('F05a-positive-control-visible-at-70', 'F05', fx.sk('RC') in vis, 'reclassified source is served under its new 70%% membership: %s' % (fx.sk('RC') in vis))
        check('F05a-active-70-history-kept', 'F05', act == [('ISS-70CD',)] and hist and hist[0][0] == 'ISS-50CD', 'active=%s history=%s' % (act, hist))
        a = Q.run(fx.db('rc_inc.sqlite'), WH, issue='ISS-50CD')
        check('F05a-no-stale-50', 'F05', fx.sk('RC') not in {e['source_key'] for e in a['evidence']}, '50%% query evidence sources %s' % sorted({e['source_key'] for e in a['evidence']}))
        same('F05a-incremental-equals-clean70', fx.db('rc_inc.sqlite'), fx.db('rc_clean70.sqlite'), QS, 'F05', record=record)
        # F05b simultaneous memberships
        pb = fx.pins('both.csv', base + [('RC', None), ('RC', D + '70% CD/MEPF/FIX RECLASS PLUMBING.pdf')])
        fx.build(pb, 'both.sqlite', 'clean')
        con = sqlite3.connect(fx.db('both.sqlite'))
        act = sorted(r[0] for r in con.execute('SELECT issue FROM membership WHERE source_key=? AND active=1', (fx.sk('RC'),)))
        con.close()
        a5 = Q.run(fx.db('both.sqlite'), WH, issue='ISS-50CD'); a7 = Q.run(fx.db('both.sqlite'), WH, issue='ISS-70CD')
        check('F05b-simultaneous-memberships', 'F05', act == ['ISS-50CD', 'ISS-70CD'] and ('ISS-50CD', fx.sk('RC')) in {(e['issue'], e['source_key']) for e in a5['evidence']}
              and ('ISS-70CD', fx.sk('RC')) in {(e['issue'], e['source_key']) for e in a7['evidence']}, 'active=%s; 50%% and 70%% queries each return the source with their own issue label' % act)
        fx.build(p70, 'both.sqlite', 'incremental')
        same('F05b-remove-one-membership-equals-clean', fx.db('both.sqlite'), fx.db('rc_clean70.sqlite'), QS, 'F05', record=record)
        # ---------- invalidation cases ----------
        P0 = fx.pins('inv0.csv', base + [('RC', None)])
        fx.build(P0, 'inv.sqlite', 'clean')
        r0 = sqlite3.connect(fx.db('inv.sqlite')).execute('SELECT max(seq) FROM build_log').fetchone()[0]
        fx.build(P0, 'inv.sqlite', 'incremental')
        con = sqlite3.connect(fx.db('inv.sqlite')); last = con.execute("SELECT detail FROM build_log WHERE action='end' ORDER BY seq DESC LIMIT 1").fetchone()[0]; con.close()
        fx.build(P0, 'inv_clean0.sqlite', 'clean')
        check('INV-noop-processes-zero', 'invalidation', last.startswith('processed=0'), last)
        same('INV-noop-equals-clean', fx.db('inv.sqlite'), fx.db('inv_clean0.sqlite'), QS, record=record)
        # metadata-only (discipline path)
        P1 = fx.pins('inv1.csv', base + [('RC', D + '50% CD/MEPF/FIX RECLASS ELECTRICAL.pdf')])
        fx.build(P1, 'inv.sqlite', 'incremental'); fx.build(P1, 'inv_clean1.sqlite', 'clean')
        same('INV-metadata-only-discipline', fx.db('inv.sqlite'), fx.db('inv_clean1.sqlite'), QS, record=record)
        # altered OCR derivative
        skrc = fx.sk('RC')
        js = {'pdf_page_index': 0, 'engine': 'fixocr', 'dpi': 300, 'tile_px': 4000, 'detections': [{'box_px': [300, 300, 900, 340], 'text': 'WH-9 WATER HEATER 60 GAL', 'conf': 0.9, 'tile': [0, 0]}]}
        json.dump(js, open(fx.ocr + '/rc.json', 'w')); open(fx.ocr + '/index.csv', 'a').write('rc.json,%s,0\n' % skrc)
        B._OCRIDX.clear(); fx.build(P1, 'inv.sqlite', 'incremental')
        js['detections'][0]['text'] = 'WH-9 WATER HEATER 66 GAL'; json.dump(js, open(fx.ocr + '/rc.json', 'w'))
        B._OCRIDX.clear(); fx.build(P1, 'inv.sqlite', 'incremental'); B._OCRIDX.clear(); fx.build(P1, 'inv_clean2.sqlite', 'clean')
        n66 = sqlite3.connect(fx.db('inv.sqlite')).execute("SELECT count(*) FROM segment WHERE text LIKE '%66 GAL%'").fetchone()[0]
        n60 = sqlite3.connect(fx.db('inv.sqlite')).execute("SELECT count(*) FROM segment WHERE route LIKE 'fixocr%' AND text LIKE '%60 GAL%'").fetchone()[0]
        check('INV-ocr-derivative-reprocessed', 'invalidation', n66 == 1 and n60 == 0, 'altered OCR text present=%d, stale OCR text present=%d' % (n66, n60))
        same('INV-ocr-derivative-equals-clean', fx.db('inv.sqlite'), fx.db('inv_clean2.sqlite'), QS, record=record)
        # parser/config identity change
        os.environ['PDI_PARSER_SALT'] = 'r15-test-parser-v2'
        fx.build(P1, 'inv.sqlite', 'incremental')
        con = sqlite3.connect(fx.db('inv.sqlite')); last = con.execute("SELECT detail FROM build_log WHERE action='end' ORDER BY seq DESC LIMIT 1").fetchone()[0]; con.close()
        fx.build(P1, 'inv_clean3.sqlite', 'clean')
        check('INV-parser-change-reprocesses-all', 'invalidation', last.startswith('processed=%d ' % len(base + ['RC'])), last)
        same('INV-parser-change-equals-clean', fx.db('inv.sqlite'), fx.db('inv_clean3.sqlite'), QS, record=record)
        os.environ.pop('PDI_PARSER_SALT')
        fx.build(P1, 'inv.sqlite', 'incremental')
        # removal
        P2 = fx.pins('inv2.csv', [k for k in base if k != 'PL70'] + [('RC', D + '50% CD/MEPF/FIX RECLASS ELECTRICAL.pdf')])
        fx.build(P2, 'inv.sqlite', 'incremental'); B._OCRIDX.clear(); fx.build(P2, 'inv_clean4.sqlite', 'clean')
        same('INV-removal-equals-clean', fx.db('inv.sqlite'), fx.db('inv_clean4.sqlite'), QS, record=record)
        # withdrawal then restoration
        P3 = fx.pins('inv3.csv', [k for k in base if k != 'PL70'] + [('RC', D + '50% CD/MEPF/FIX RECLASS ELECTRICAL.pdf', 1, 1)])
        fx.build(P3, 'inv.sqlite', 'incremental')
        w = Q.run(fx.db('inv.sqlite'), WH)
        check('INV-withdrawal-hides', 'invalidation', skrc not in {e['source_key'] for e in w['evidence']}, 'withdrawn source absent from evidence')
        fx.build(P2, 'inv.sqlite', 'incremental')
        same('INV-restoration-equals-clean', fx.db('inv.sqlite'), fx.db('inv_clean4.sqlite'), QS, record=record)
        # interrupted job, no stale exposure, resume
        P4 = fx.pins('inv4.csv', [k for k in base if k != 'PL70'] + [('RC', D + '70% CD/MEPF/FIX RECLASS ELECTRICAL.pdf')] + ['PL70'])
        order_first = fx.sk('PL50')
        rc = fx.build(P4, 'inv.sqlite', 'incremental', '--stop-after', '1')
        mid = Q.run(fx.db('inv.sqlite'), WH, issue='ISS-50CD')
        check('INV-interrupted-no-stale-exposure', 'invalidation', rc in (0, 3) and skrc not in {e['source_key'] for e in mid['evidence']},
              'rc=%s; the reclassified source (pending) is not served under its superseded 50%% membership mid-build' % rc)
        fx.build(P4, 'inv.sqlite', 'incremental'); B._OCRIDX.clear(); fx.build(P4, 'inv_clean5.sqlite', 'clean')
        same('INV-interrupt-resume-equals-clean', fx.db('inv.sqlite'), fx.db('inv_clean5.sqlite'), QS, record=record)
        # failed job then retry
        P5 = fx.pins('inv5.csv', [k for k in base if k != 'PL70'] + [('RC', D + '50% CD/MEPF/FIX RECLASS ELECTRICAL.pdf')] + ['PL70'])
        fx.build(P5, 'inv.sqlite', 'incremental', '--fail-keys', skrc)
        f = Q.run(fx.db('inv.sqlite'), WH)
        cov = sqlite3.connect(fx.db('inv.sqlite')).execute("SELECT state FROM coverage WHERE source_key=?", (skrc,)).fetchall()
        check('INV-failed-job-withheld', 'invalidation', skrc not in {e['source_key'] for e in f['evidence']} and ('FAILED',) in cov, 'failed job evidence hidden; coverage=%s' % cov)
        fx.build(P5, 'inv.sqlite', 'incremental'); B._OCRIDX.clear(); fx.build(P5, 'inv_clean6.sqlite', 'clean')
        same('INV-retry-equals-clean', fx.db('inv.sqlite'), fx.db('inv_clean6.sqlite'), QS, record=record)
        # comparator sensitivity: deliberate single-value and single-membership mismatches must be detected
        copydb(fx.db('inv_clean6.sqlite'), fx.db('mut.sqlite'))
        con = sqlite3.connect(fx.db('mut.sqlite')); con.execute("UPDATE observation SET value_raw=value_raw||'X' WHERE rowid=(SELECT min(rowid) FROM observation WHERE status='current')"); con.commit(); con.close()
        d = diff(eff(fx.db('inv_clean6.sqlite')), eff(fx.db('mut.sqlite')))
        check('CMP-sensitivity-value', 'comparator', 'observation' in d, 'single mutated value detected in tables %s' % sorted(d))
        copydb(fx.db('inv_clean6.sqlite'), fx.db('mut2.sqlite'))
        con = sqlite3.connect(fx.db('mut2.sqlite')); con.execute("UPDATE membership SET issue='ISS-70CD' WHERE source_key=? AND active=1", (skrc,)); con.commit(); con.close()
        d2 = diff(eff(fx.db('inv_clean6.sqlite')), eff(fx.db('mut2.sqlite'))); da2 = diff(answers(fx.db('inv_clean6.sqlite'), QS), answers(fx.db('mut2.sqlite'), QS))
        check('CMP-sensitivity-membership', 'comparator', 'membership' in d2 and da2, 'membership-only mutation detected in records %s and %d answer payloads' % (sorted(d2), len(da2)))
        copydb(fx.db('inv_clean6.sqlite'), fx.db('mut3.sqlite'))
        con = sqlite3.connect(fx.db('mut3.sqlite')); con.execute("UPDATE coverage SET state=state||'_MUTATED' WHERE rowid=(SELECT min(rowid) FROM coverage)"); con.commit(); con.close()
        check('CMP-sensitivity-coverage', 'comparator', 'coverage' in diff(eff(fx.db('inv_clean6.sqlite')), eff(fx.db('mut3.sqlite'))), 'coverage-state mutation detected')
    finally:
        shutil.rmtree(fx.td, ignore_errors=True)


def main(argv=None):
    ap = argparse.ArgumentParser(); ap.add_argument('--out', required=True); ap.add_argument('--record', default=None)
    a = ap.parse_args(argv)
    t0 = time.time(); rec = {}
    fixtures(rec)
    s = {'n': len(RES), 'pass': sum(r['pass'] for r in RES), 'fail': sum(not r['pass'] for r in RES), 'elapsed_s': round(time.time() - t0, 1), 'volatile_exclusions': VOLATILE, 'results': RES}
    json.dump(s, open(a.out, 'w'), indent=1)
    if a.record: json.dump(rec, open(a.record, 'w'), indent=1, default=str)
    print('TOTAL %d pass %d fail %d' % (s['n'], s['pass'], s['fail']))
    return 0 if s['fail'] == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
