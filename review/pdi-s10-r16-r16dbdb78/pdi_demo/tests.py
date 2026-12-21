"""pdi test: real-store interface tests + isolated synthetic fixtures. Writes a JSON receipt.
  python -m pdi_demo.tests --db store.sqlite --home RUNDIR [--out tests.json] [--skip-render]
Real-store tests exercise the live local interface over authorized pinned evidence (not mocks). Fixture tests build
throw-away stores from synthetic PDFs/pins in a temp dir: they are labelled FIXTURE and never touch the real store."""
import argparse, csv, hashlib, json, math, os, re, shutil, sqlite3, subprocess, sys, tempfile, time
from . import common as C
from . import query as Q
from . import build as B

RES = []


def check(tid, group, ok, detail, kind='LIVE'):
    RES.append({'test': tid, 'group': group, 'kind': kind, 'pass': bool(ok), 'detail': str(detail)[:600]})
    print(('PASS ' if ok else 'FAIL ') + tid + ' :: ' + str(detail)[:160])


def ask(db, q, **kw):
    return Q.run(db, q, **kw)


def citations_resolve(db, a):
    con = sqlite3.connect(db)
    bad = []
    for f in a.get('findings', []):
        for c in f.get('citations', []):
            if c.startswith('O-'):
                r = con.execute("SELECT o.status, s.withdrawn, s.authorized FROM observation o JOIN source s USING(source_key) WHERE obs_id=?", (c,)).fetchone()
                if not r or r[0] != 'current' or r[1] or not r[2]: bad.append(c)
            elif c.startswith('SEG-'):
                r = con.execute("SELECT s.withdrawn, s.authorized FROM segment g JOIN source s USING(source_key) WHERE seg_id=?", (int(c[4:]),)).fetchone()
                if not r or r[0] or not r[1]: bad.append(c)
            elif c.startswith(('CAD-', 'CADQ-', 'MDL-')):
                sk = c.split('-')[1]
                r = con.execute('SELECT withdrawn, authorized FROM source WHERE source_key=?', (sk,)).fetchone()
                if not r or r[0] or not r[1]: bad.append(c)
            else:
                bad.append(c)
    subst = [f for f in a.get('findings', []) if f['type'] not in ('gap', 'method', 'rejected_spatial', 'set_diff', 'frame', 'unsupported', 'delete_or_missing', 'scale') and not f.get('citations')]
    return bad, subst


def canonical(db):
    con = sqlite3.connect(db)
    h = hashlib.sha256()
    for t, cols, order in (('observation', 'obs_id,kind,source_key,page_index,sheet_id,issue,route,subject,attribute,value_raw,unit_raw,round(x0,4),round(y0,4),round(x1,4),round(y1,4),status', 'obs_id'),
                           ('segment', 'source_key,page_index,route,text,round(x0,4),round(y0,4)', 'source_key,page_index,route,y0,x0,text'),
                           ('cad_entity', 'source_key,handle,etype,layer,text', 'source_key,handle'), ('model_element', 'source_key,element_id,name,x,y,z', 'source_key,element_id'),
                           ('page', 'source_key,page_index,sheet_id,page_label', 'source_key,page_index')):
        for r in con.execute('SELECT %s FROM %s ORDER BY %s' % (cols, t, order)):
            h.update(repr(tuple(r)).encode())
    return h.hexdigest()


# ---------------- real store ----------------
BUSINESS = {
    'Q01': 'What changed in the fire pump criteria between the 50% and 70% packages?',
    'Q02': 'Can the team rely on a single driver type for fire pump procurement?',
    'Q03': 'What changed for the jockey pump and standpipe demand between the 50% and 70% packages?',
    'Q04': 'Which unit type applies to 511 on A-6.42 and A-6.43, and where is applicability uncertain?',
    'Q05': 'Which finish does PT-02 mean on A-6.30 and A-6.41 at the requested location?',
    'Q06': 'What supports the floor material for rooms 145 and 146?',
    'Q07': 'Standing in an eligible sampled room facing west, what can be substantiated?',
    'Q08': 'What temporary landscape screening appears on the three fence drafts?',
    'Q09': 'Can the plotted fence extent be trusted for a net quantity?',
    'Q10': 'Can a fire protection model element be tied to the schedule and located reliably?',
    'Q11': 'What changed between two model issues, and what may only reflect a frame shift?',
    'Q12': 'What should be reviewed first before the next coordination meeting?',
}
PARAPHRASE = {
    'Q01': 'Compare the fire pump duty in the 50% set versus the 70% set.',
    'Q02': 'Is one fire pump driver consistent enough to procure against?',
    'Q05': 'What does PT-02 refer to on A-6.30 and A-6.41?',
    'Q08': 'Which screening note is shown on the fence drafts?',
    'Q09': 'Can we measure the fence length for a net quantity?',
}
UNSEEN = {
    'U01': 'What concrete compressive strengths are specified in the 90% structural drawings, and for which elements?',
    'U02': 'What construction type and sprinkler standard does the life safety narrative state for the building?',
    'U03': 'What capacity and speed are listed for the elevators?',
    'U04': 'What water heater capacities are scheduled in the 90% plumbing set?',
    'U05': 'What groundwater elevations are reported in the December 2025 groundwater figures?',
    'U06': 'What voltage and phase serve the fire pump according to the electrical sheets?',
}


def real_tests(db, outdir):
    answers = {}
    for qid, q in list(BUSINESS.items()) + list(UNSEEN.items()):
        t0 = time.time()
        try:
            a = ask(db, q)
        except Exception as e:
            check(qid + '-runs', 'questions', False, repr(e)); continue
        a['elapsed_s'] = round(time.time() - t0, 3)
        answers[qid] = a
        bad, subst = citations_resolve(db, a)
        check(qid + '-citations', 'questions', not bad and not subst, 'unresolved=%s uncited_substantive=%d status=%s' % (bad[:3], len(subst), a['status']))
        check(qid + '-exercised', 'questions', a['status'] != 'ABSTAIN' or qid.startswith('U'), a['status'] + ': ' + a['conclusion'][:140])
    # specific regression expectations (development / exposed regression cases; not used to build anything)
    a = answers.get('Q01', {})
    ch = ' '.join(a.get('what_disagrees', []))
    check('Q01-psi-change', 'regression', '170 PSI (ISS-50CD) -> 150 PSI (ISS-70CD)' in ch, ch[:200])
    check('Q01-heading-scope', 'regression', 'ELECTRIC FIRE PUMP INFORMATION' in ch, 'heading change surfaced')
    check('Q02-hold', 'regression', answers.get('Q02', {}).get('status') == 'ANSWERED_HOLD' and 'diesel' in ' '.join(answers['Q02'].get('what_disagrees', [])), answers.get('Q02', {}).get('conclusion', '')[:150])
    q3 = ' '.join(f['statement'] for f in answers.get('Q03', {}).get('findings', []))
    check('Q03-literal-unit', 'regression', 'GMP' in q3 and 'possible typo' in q3, 'GMP flagged, raw kept')
    check('Q03-no-hydraulic', 'regression', not re.search(r'hydraulic(ally)? (adequate|sufficient|calc)', q3, re.I), 'no hydraulic inference')
    check('Q04-uncertain', 'regression', answers.get('Q04', {}).get('status') == 'ANSWERED_HOLD', answers.get('Q04', {}).get('conclusion', '')[:160])
    q5 = answers.get('Q05', {})
    check('Q05-scope-not-conflict', 'regression', any(f['type'] == 'difference_scope_unproven' for f in q5.get('findings', [])), q5.get('conclusion', '')[:160])
    q6 = answers.get('Q06', {})
    check('Q06-classification-vs-use', 'regression', any(f['type'] == 'classification_vs_use' for f in q6.get('findings', [])), q6.get('conclusion', '')[:160])
    check('Q07-partial-not-complete', 'regression', answers.get('Q07', {}).get('status') in ('PARTIAL', 'ABSTAIN'), answers.get('Q07', {}).get('conclusion', '')[:160])
    check('Q08-tbd', 'regression', 'TBD' in answers.get('Q08', {}).get('conclusion', ''), answers.get('Q08', {}).get('conclusion', '')[:160])
    check('Q09-refuse', 'regression', answers.get('Q09', {}).get('status') == 'REFUSED_UNSUPPORTED', 'no quantity produced')
    check('Q10-no-spatial', 'regression', any(f['type'] == 'rejected_spatial' for f in answers.get('Q10', {}).get('findings', [])), 'spatial claim rejected')
    check('Q11-identity', 'regression', any(f['type'] == 'before_after' for f in answers.get('Q11', {}).get('findings', [])), 'before/after with id evidence')
    reg = answers.get('Q12', {}).get('register', [])
    check('Q12-ranked-drafts', 'regression', len(reg) >= 5 and all('DRAFT (not sent)' in r['draft_clarification'] for r in reg), '%d items' % len(reg))
    # paraphrase + issue filter: same evidence keys
    for qid, q in PARAPHRASE.items():
        b = ask(db, q)
        ka = {c['obs_id'] for c in answers[qid].get('evidence', [])}; kb = {c['obs_id'] for c in b.get('evidence', [])}
        j = len(ka & kb) / max(1, len(ka | kb))
        check(qid + '-paraphrase', 'paraphrase', b['status'] == answers[qid]['status'] and j >= 0.5, 'status %s/%s jaccard %.2f' % (answers[qid]['status'], b['status'], j))
    f70 = ask(db, BUSINESS['Q02'], issue='ISS-70CD')
    check('Q02-issue-filter', 'filters', all(c['issue'] == 'ISS-70CD' for c in f70.get('evidence', [])) and f70['status'] != 'ABSTAIN', '%d evidence rows all 70%%' % len(f70.get('evidence', [])))
    asof = ask(db, BUSINESS['Q02'], as_of='2026-06-01')
    check('Q02-as-of-date', 'filters', all(c['issue'] == 'ISS-50CD' for c in asof.get('evidence', [])), 'as-of 2026-06-01 returns only the 50%% issue: %s' % asof['conclusion'][:100])
    check('Q02-revision-impact', 'revision', 'diesel' not in ' '.join(asof.get('what_disagrees', [])) and 'diesel' in ' '.join(answers['Q02'].get('what_disagrees', [])),
          'the 70% issue changes the Q02 answer (diesel conflict appears only once ISS-70CD is in scope)')
    # negative controls on the live store
    nc = {
        'NC01_out_of_scope_project': ('What changed in the fire pump criteria for project P999999?', lambda a: a['status'] == 'ABSTAIN'),
        'NC02_wrong_revision': ('What changed in the fire pump criteria between the 30% and 70% packages?', lambda a: a['status'] == 'ABSTAIN'),
        'NC05_wrong_row': ('What is the HP of the fire pump controller?', lambda a: a['status'] == 'ABSTAIN' or 'not borrowed' in a['conclusion']),
        'NC07_unregistered_overlay': ('Place the fire pump model element on the FP-701 drawing.', lambda a: any(f['type'] == 'rejected_spatial' for f in a.get('findings', []))),
        'NC08_blank_legend': ('Which finish does WC-13 mean?', lambda a: a['status'] in ('ABSTAIN', 'ANSWERED_HOLD') or 'TBD' in a['conclusion']),
    }
    for k, (q, fn) in nc.items():
        a = ask(db, q)
        check(k, 'negative_controls', fn(a), a['status'] + ': ' + a['conclusion'][:150])
    json.dump(answers, open(os.path.join(outdir, 'answers_live.json'), 'w'), indent=1, default=str)
    return answers


# ---------------- geometry ----------------
def geometry_tests(db, skip_render):
    import pymupdf
    con = sqlite3.connect(db); con.row_factory = sqlite3.Row
    pages = con.execute("SELECT p.*, l.local_path FROM page p JOIN source_locator l USING(source_key) WHERE p.rotation IN (0,90,180,270) GROUP BY p.rotation, (p.mb_x0<>0 OR p.mb_y0<>0) ORDER BY p.rotation").fetchall()
    worst = 0.0; n = 0
    for pg in pages:
        doc = pymupdf.open(pg['local_path']); page = doc[pg['page_index']]
        # float64 affine arithmetic on the page matrix (MuPDF's own rect transform is float32, ~1e-4 pt at sheet scale)
        Mx = tuple(float(v) for v in page.transformation_matrix)
        a_, b_, c_, d_, e_, f_ = Mx; det = a_ * d_ - b_ * c_
        inv = (d_ / det, -b_ / det, -c_ / det, a_ / det, (c_ * f_ - d_ * e_) / det, (b_ * e_ - a_ * f_) / det)
        ap = lambda m, x, y: (m[0] * x + m[2] * y + m[4], m[1] * x + m[3] * y + m[5])
        for s in con.execute("SELECT * FROM segment WHERE source_key=? AND page_index=? AND route='native' LIMIT 200", (pg['source_key'], pg['page_index'])):
            for (x, y) in ((s['x0'], s['y0']), (s['x1'], s['y1'])):
                ux, uy = ap(inv, x, y)                      # page space -> PDF user space
                ux, uy = json.loads(json.dumps([ux, uy]))   # serialise as stored/exchanged
                bx, by = ap(Mx, ux, uy)                     # back to page space
                worst = max(worst, abs(bx - x), abs(by - y))
            n += 1
    check('GEO-roundtrip', 'geometry', worst <= 1e-6 and n > 0, 'page->PDF user space->page + JSON round trip on %d rects over rotations %s; worst %.2e pt' % (n, sorted({p['rotation'] for p in pages}), worst))
    if skip_render: return
    # independent raster alignment: ink inside landmark word boxes vs shifted / adjacent-page alternatives
    from PIL import Image
    import numpy as np
    targets = con.execute("SELECT p.source_key, p.page_index, l.local_path, p.rotation FROM page p JOIN source_locator l USING(source_key) WHERE (p.source_key, p.page_index) IN (('S31f25bf77b',117),('S41f8f0cc4f',113),('S3a484856ea',0))").fetchall()
    for t in targets:
        # single-line horizontal word runs only (a multi-line or rotated box is not a landmark)
        segs = con.execute("SELECT * FROM segment WHERE source_key=? AND page_index=? AND route='native' AND length(text)>=6 AND (x1-x0)>25 AND (x1-x0)>2*(y1-y0) AND (y1-y0)<20 ORDER BY seg_id", (t['source_key'], t['page_index'])).fetchall()
        if len(segs) < 3: continue
        # three separated, non-collinear landmarks
        pts = sorted(segs, key=lambda s: s['x0'] + s['y0'])
        lm = [pts[0], pts[-1], max(segs, key=lambda s: s['x0'] - s['y0'])]
        area = abs((lm[1]['x0'] - lm[0]['x0']) * (lm[2]['y0'] - lm[0]['y0']) - (lm[2]['x0'] - lm[0]['x0']) * (lm[1]['y0'] - lm[0]['y0'])) / 2
        with tempfile.TemporaryDirectory() as td:
            def render(pi):
                f = os.path.join(td, 'p%d.png' % pi)
                subprocess.run(['mutool', 'draw', '-q', '-r', '300', '-c', 'gray', '-o', f, t['local_path'], str(pi + 1)], check=True)
                im = Image.open(f); im.load(); return np.asarray(im)
            img = render(t['page_index'])
            k = 300 / 72.0
            def ink(a, s, dx=0, dy=0):
                x0, y0, x1, y1 = [int(round(v * k)) for v in (s['x0'], s['y0'], s['x1'], s['y1'])]
                x0 += dx; x1 += dx; y0 += dy; y1 += dy
                if x0 < 0 or y0 < 0 or x1 > a.shape[1] or y1 > a.shape[0]: return float('nan'), None
                c = a[y0:y1, x0:x1]
                return float((c < 128).mean()), c
            res = []
            for s in lm:
                v0, c0 = ink(img, s)
                # tightest ink box vs expected box (pixel offset of ink extent within the word box)
                ys, xs = np.where(c0 < 128)
                off = (min(xs.min(), c0.shape[1] - 1 - xs.max()), min(ys.min(), c0.shape[0] - 1 - ys.max())) if len(xs) else (99, 99)
                sh = [ink(img, s, dx, dy)[0] for dx, dy in ((0, int(3 * (s['y1'] - s['y0']) * k)), (int((s['x1'] - s['x0']) * k), 0))]
                res.append((round(v0, 3), [round(x, 3) for x in sh], off))
            ok_ink = all(r[0] > 0.02 for r in res)
            disc = all(all((math.isnan(x) or x < r[0]) for x in r[1]) for r in res)
            check('GEO-align-%s-p%d' % (t['source_key'], t['page_index'] + 1), 'geometry', ok_ink and disc and area > 1000,
                  'landmarks=%d non-collinear area=%.0f pt2; ink ratio in box %s; shifted alternatives lower=%s; ink edge margin px %s' % (len(lm), area, [r[0] for r in res], disc, [r[2] for r in res]))
            # adjacent page must not reproduce the same landmark ink signature
            doc = sqlite3.connect(db).execute('SELECT count(*) FROM page WHERE source_key=?', (t['source_key'],)).fetchone()[0]
            if doc > 1:
                adj = t['page_index'] + 1 if t['page_index'] + 1 < doc else t['page_index'] - 1
                aimg = render(adj)
                if aimg.shape == img.shape:
                    same = []
                    for s in lm:
                        _, c0 = ink(img, s); _, c1 = ink(aimg, s)
                        same.append(bool(c1 is not None and c0.shape == c1.shape and (c0 == c1).all()))
                    check('GEO-adjacent-%s-p%d' % (t['source_key'], t['page_index'] + 1), 'geometry', not all(same),
                          'adjacent page %d identical at %d/3 landmarks -> %s' % (adj + 1, sum(same), 'page binding independent' if not all(same) else 'INDISTINGUISHABLE (held)'))
                else:
                    check('GEO-adjacent-%s-p%d' % (t['source_key'], t['page_index'] + 1), 'geometry', True, 'adjacent page differs in raster size (%s vs %s)' % (aimg.shape, img.shape))


# ---------------- fixtures ----------------
def synth_pdf(path, pages):
    import pymupdf
    doc = pymupdf.open()
    for pg in pages:
        p = doc.new_page(width=3024, height=2160)
        p.insert_text((2870, 2000), pg['sheet'], fontsize=24)
        p.insert_text((2300, 830), pg['heading'], fontsize=9.6)
        x = 2380
        for i, h in enumerate(['GPM', 'PSI', 'RPM', 'HP', 'VOLTZ', 'PHASE']):
            p.insert_text((x + 30 * i, 886), h, fontsize=6.6)
        for j, (label, vals) in enumerate(pg['rows']):
            y = 902 + 27 * j
            p.insert_text((2232, y), label, fontsize=6.6)
            for i, v in enumerate(vals):
                if v is None: continue
                if isinstance(v, tuple) and v[0] == 'graphic':
                    # numeral drawn as vector strokes only (no text layer)
                    p.draw_line((x + 30 * i, y - 6), (x + 30 * i, y), width=0.6)
                    p.draw_line((x + 30 * i + 4, y - 6), (x + 30 * i + 4, y), width=0.6)
                    continue
                p.insert_text((x + 30 * i, y), str(v), fontsize=6.6)
        for k, t in enumerate(pg.get('notes', [])):
            p.insert_text((2234, 1000 + 10 * k), t, fontsize=6.6)
    doc.save(path)


def fixture_tests(home, py):
    td = tempfile.mkdtemp(prefix='pdi_fix_')
    try:
        os.makedirs(td + '/src/50% CD'); os.makedirs(td + '/src/70% CD')
        f50 = td + '/src/50% CD/FIX FIRE PROTECTION.pdf'; f70 = td + '/src/70% CD/FIX FIRE PROTECTION.pdf'
        synth_pdf(f50, [{'sheet': 'FP-501', 'heading': 'ELECTRIC FIRE PUMP INFORMATION', 'rows': [('FIRE PUMP', [900, 140, 3550, 150, 480, 3]), ('JOCKEY PUMP', [12, 150, 3450, 2, 480, 3])],
                         'notes': ['PROVIDE 500 GPM AND RESIDUAL PRESSURE OF 100 PSI']}])
        synth_pdf(f70, [{'sheet': 'FP-701', 'heading': 'ELECTRIC FIRE PUMP INFORMATION', 'rows': [('FIRE PUMP', [900, 125, 3550, 150, 480, 3]), ('JOCKEY PUMP', [12, 150, 3450, ('graphic',), 480, 3])],
                         'notes': ['PROVIDE 500 GPM AND RESIDUAL PRESSURE OF 100 PSI']},
                        {'sheet': 'FP-701', 'heading': 'ELECTRIC FIRE PUMP INFORMATION', 'rows': [('FIRE PUMP', [950, 125, 3550, 150, 480, 3])]}])
        def pins(rows, name):
            f = td + '/' + name
            w = csv.writer(open(f, 'w', newline='')); w.writerow(['sha256', 'size', 'pin_sources', 'path', 'local_path', 'authorized', 'withdrawn'])
            for r in rows: w.writerow(r)
            return f
        def row(p, auth=1, wd=0, sha=None):
            return [sha or C.sha256_file(p), os.path.getsize(p), 'FIXTURE', 'DESIGN FILES/Drawing Sets/' + p.split('/src/')[1], p, auth, wd]
        db = td + '/fix.sqlite'
        P1 = pins([row(f50), row(f70)], 'p1.csv')
        B.main(['--pins', P1, '--db', db, '--clean'])
        a = Q.run(db, 'What changed in the fire pump criteria between the 50% and 70% packages?')
        st = ' | '.join(a.get('what_disagrees', []))
        check('FX-swap-values', 'fixtures', '140 PSI (ISS-50CD) -> 125 PSI (ISS-70CD)' in st and '170' not in st, st[:200], 'FIXTURE')
        check('FX-duplicate-sheet', 'fixtures', len({(c['source_key'], c['physical_page']) for c in a['evidence'] if c['issue'] == 'ISS-70CD'}) >= 1 and
              Q.run(db, 'What is the GPM of the fire pump?', issue='ISS-70CD')['conclusion'].count('FP-701') >= 2, 'both FP-701 pages surface; no silent pick', 'FIXTURE')
        g = Q.run(db, 'What is the HP of the jockey pump?', issue='ISS-70CD')
        check('FX-graphic-only-numeral', 'fixtures', g['status'] == 'ABSTAIN' and '2' not in re.sub(r'ISS-\w+|FP-\d+|p\d+', '', g['conclusion']), g['status'] + ': ' + g['conclusion'][:140], 'FIXTURE')
        # unit substitution
        f70b = td + '/src/70% CD/FIX FIRE PROTECTION BAR.pdf'
        synth_pdf(f70b, [{'sheet': 'FP-702', 'heading': 'ELECTRIC FIRE PUMP INFORMATION', 'rows': [('FIRE PUMP', [900, 125, 3550, 150, 480, 3])], 'notes': ['PROVIDE 500 GPM AND RESIDUAL PRESSURE OF 7 BAR']}])
        db2 = td + '/fix2.sqlite'
        B.main(['--pins', pins([row(f50), row(f70b)], 'p2.csv'), '--db', db2, '--clean'])
        a2 = Q.run(db2, 'What changed in the fire pump criteria between the 50% and 70% packages?')
        s2 = ' '.join(f['statement'] for f in a2['findings'])
        check('FX-unit-substitution', 'fixtures', 'BAR' in s2.upper() and not re.search(r'100 PSI \(ISS-50CD\) -> 7', s2), 'raw BAR kept; no silent psi equivalence: ' + s2[:160], 'FIXTURE')
        # withdrawal + stale citation + permission removal (incremental)
        before = Q.run(db, 'Can the team rely on a single driver type for fire pump procurement?')
        cid = next((c for f in before['findings'] for c in f['citations'] if 'p0' in c), None)
        B.main(['--pins', pins([row(f50), row(f70, wd=1)], 'p3.csv'), '--db', db, '--incremental'])
        after = Q.run(db, 'What changed in the fire pump criteria between the 50% and 70% packages?')
        con = sqlite3.connect(db)
        stale = con.execute("SELECT status FROM observation WHERE obs_id LIKE ?", ('O-S' + C.sha256_file(f70)[:10] + '%',)).fetchall()
        check('FX-withdrawal', 'fixtures', after['status'] == 'ABSTAIN' and all(s[0] == 'invalidated' for s in stale) and stale, after['status'] + ' ; withdrawn-source obs invalidated=%d' % len(stale), 'FIXTURE')
        bad, _ = citations_resolve(db, before)
        check('FX-stale-link', 'fixtures', len(bad) > 0, 'old answer citations now unresolvable: %d' % len(bad), 'FIXTURE')
        B.main(['--pins', pins([row(f50, auth=0), row(f70)], 'p4.csv'), '--db', db, '--incremental'])
        pr = Q.run(db, 'What changed in the fire pump criteria between the 50% and 70% packages?')
        check('FX-permission-removal', 'fixtures', pr['status'] == 'ABSTAIN' and all(c['issue'] != 'ISS-50CD' for c in pr.get('evidence', [])), pr['status'] + ': ' + pr['conclusion'][:120], 'FIXTURE')
        # same-name replacement: bytes change at the same path, pin keeps the old hash
        old = row(f70)
        synth_pdf(f70, [{'sheet': 'FP-701', 'heading': 'ELECTRIC FIRE PUMP INFORMATION', 'rows': [('FIRE PUMP', [999, 99, 3550, 150, 480, 3])]}])
        db3 = td + '/fix3.sqlite'
        B.main(['--pins', pins([row(f50), old], 'p5.csv'), '--db', db3, '--clean'])
        con3 = sqlite3.connect(db3)
        mm = con3.execute("SELECT count(*) FROM build_log WHERE action='HASH_MISMATCH_NOT_USED'").fetchone()[0]
        n99 = con3.execute("SELECT count(*) FROM observation WHERE value_raw='99'").fetchone()[0]
        check('FX-same-name-replacement', 'fixtures', mm == 1 and n99 == 0, 'hash mismatch recorded=%d; replaced bytes used=%d' % (mm, n99), 'FIXTURE')
        # interruption + restart equals clean rebuild
        synth_pdf(f70, [{'sheet': 'FP-701', 'heading': 'ELECTRIC FIRE PUMP INFORMATION', 'rows': [('FIRE PUMP', [900, 125, 3550, 150, 480, 3])]}])
        P6 = pins([row(f50), row(f70)], 'p6.csv')
        dbi = td + '/inc.sqlite'; dbc = td + '/clean.sqlite'
        rc = B.main(['--pins', P6, '--db', dbi, '--clean', '--stop-after', '1'])
        B.main(['--pins', P6, '--db', dbi, '--incremental'])
        B.main(['--pins', P6, '--db', dbc, '--clean'])
        check('FX-interrupt-restart-equals-clean', 'fixtures', rc == 3 and canonical(dbi) == canonical(dbc), 'interrupted rc=%s; canonical inc %s vs clean %s' % (rc, canonical(dbi)[:12], canonical(dbc)[:12]), 'FIXTURE')
        # cross-project isolation: a foreign-project source never answers
        con = sqlite3.connect(dbc); con.execute("UPDATE source SET project='P999999' WHERE issue='ISS-50CD'"); con.commit()
        xp = Q.run(dbc, 'What changed in the fire pump criteria between the 50% and 70% packages?')
        check('FX-cross-project', 'fixtures', all(c['issue'] != 'ISS-50CD' for c in xp.get('evidence', [])) and xp['status'] == 'ABSTAIN', xp['status'], 'FIXTURE')
    finally:
        shutil.rmtree(td, ignore_errors=True)


def main(argv=None):
    ap = argparse.ArgumentParser(); ap.add_argument('--db', required=True); ap.add_argument('--home', required=True)
    ap.add_argument('--out', default=None); ap.add_argument('--skip-render', action='store_true'); ap.add_argument('--only', default='')
    a = ap.parse_args(argv)
    outdir = os.path.join(a.home, 'work', 'tests'); os.makedirs(outdir, exist_ok=True)
    t0 = time.time()
    if not a.only or 'live' in a.only: real_tests(a.db, outdir)
    if not a.only or 'geo' in a.only: geometry_tests(a.db, a.skip_render)
    if not a.only or 'fix' in a.only: fixture_tests(a.home, sys.executable)
    s = {'n': len(RES), 'pass': sum(r['pass'] for r in RES), 'fail': sum(not r['pass'] for r in RES), 'elapsed_s': round(time.time() - t0, 1), 'results': RES}
    json.dump(s, open(a.out or os.path.join(outdir, 'tests.json'), 'w'), indent=1)
    print('TOTAL %d pass %d fail %d' % (s['n'], s['pass'], s['fail']))
    return 0 if s['fail'] == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
