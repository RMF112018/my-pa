"""R15 per-case audit on the private real store. For every business/unseen/negative-control case: candidate status vs
baseline, scope (requested vs returned issue/discipline), scope-aware citation resolution, and verification of EVERY
returned evidence row against local source bytes (PDF text inside the cited rectangle via PyMuPDF; OCR rows against the
stored OCR derivative; CAD/model rows against the DWG JSON / model export). Publishes only content-free counts.
  python r15_case_audit.py --db C1.sqlite --baseline-answers answers_live.json --ocr-dir D --cad-dir D --model-dir D --out audit.json --private private.json"""
import argparse, collections, csv, glob, json, os, re, sqlite3, sys
from pdi_demo import query as Q, tests as T, common as C

NC = {'NC01': 'What changed in the fire pump criteria for project P999999?', 'NC02': 'What changed in the fire pump criteria between the 30% and 70% packages?',
      'NC05': 'What is the HP of the fire pump controller?', 'NC07': 'Place the fire pump model element on the FP-701 drawing.', 'NC08': 'Which finish does WC-13 mean?'}


def nk(t): return re.sub(r'[\W_]+', '', (t or '').upper())


def toks(t): return [w for w in re.findall(r'\w+', (t or '').upper()) if w]


class Verifier:
    def __init__(self, db, ocr, cad, model):
        import pymupdf
        self.pm = pymupdf; self.con = sqlite3.connect(db); self.docs = {}; self.dbpath = db; self.ocrpath = ocr
        self.ocr = collections.defaultdict(list)
        if ocr and os.path.exists(ocr + '/index.csv'):
            for r in csv.DictReader(open(ocr + '/index.csv')): self.ocr[(r['source_key'], int(r['page_index']))].append(os.path.join(ocr, r['file']))
        self.cad = cad; self.model = model; self.cadcache = {}; self.mdlcache = {}

    def path(self, sk):
        r = self.con.execute('SELECT local_path FROM source_locator WHERE source_key=?', (sk,)).fetchone()
        return r[0] if r else None

    def page(self, sk, pi):
        if sk not in self.docs: self.docs[sk] = self.pm.open(self.path(sk))
        return self.docs[sk][pi]

    def verify(self, e):
        """R16 (D03): the strict verifier decides; the legacy permissive checks below are kept only as verify_r15_legacy"""
        if not hasattr(self, '_strict'):
            from tools.r16_verify import Verifier as V16
            self._strict = V16(self.dbpath, self.ocrpath, self.cad, self.model)
            self._strict.docs = self.docs; self._strict.ocr = self.ocr  # same opened documents and derivative index
        st = self._strict.verify(e)
        return {'VERIFIED': 'verified_strict'}.get(st['status'], 'NOT_FOUND_%s' % st['status'] if st['status'] != 'UNVERIFIED' else 'unverifiable_' + st['reason'].replace(' ', '_'))

    def verify_r15_legacy(self, e):
        oid = e['obs_id']; sk = e['source_key']
        if oid.startswith('MDL-'):
            sha = self.con.execute('SELECT sha256 FROM source WHERE source_key=?', (sk,)).fetchone()[0]
            f = os.path.join(self.model, sha[:8] + '.elements.csv')
            if not os.path.exists(f): return 'unverifiable_no_export'
            if sk not in self.mdlcache: self.mdlcache[sk] = {r['revit_element_id']: r for r in csv.DictReader(open(f, encoding='utf-8-sig'))}
            sub = e.get('subject')
            if sub in ('SET', 'elements without level'): return 'verified_export_present'
            r = self.mdlcache[sk].get(sub)
            return 'verified_model_element' if r and (not e.get('value_raw') or e['value_raw'][:40] in r.get('name', '')) else 'NOT_FOUND'
        if oid.startswith(('CAD-', 'CADQ-')):
            f = os.path.join(self.cad, sk + '.json')
            if not os.path.exists(f): return 'unverifiable_no_cad_json'
            if sk not in self.cadcache:
                raw = open(f, errors='ignore').read()
                # libredwg JSON writes handles as [code, size, value] with a decimal value; compare as hex
                self.cadcache[sk] = {format(int(m.group(1)), 'X') for m in re.finditer(r'"handle":\s*\[\s*\d+,\s*\d+,\s*(\d+)\s*\]', raw)}
            h = oid.split('-', 2)[2].upper() if oid.startswith('CAD-') else ''  # citation id = CAD-<source>-<hex handle>
            return 'verified_cad_handle' if (oid.startswith('CADQ-') or h in self.cadcache[sk]) else 'NOT_FOUND'
        pi = e.get('physical_page', 0) - 1
        if pi < 0: return 'no_page_locator'
        val = e.get('value_raw') or ''
        route = e.get('route') or ''
        if route != 'native':
            for f in self.ocr.get((sk, pi), []):
                js = json.load(open(f))
                if nk(val) and nk(val) in nk(' '.join(d['text'] for d in js['detections'])): return 'verified_ocr_derivative'
            for f in self.ocr.get((sk, pi), []):
                js = json.load(open(f))
                # route-assembled value: every token present in detections inside the cited rectangle (pt -> px at js dpi)
                k = js['dpi'] / 72.0; x0, y0, x1, y1 = [v * k for v in e['rect_pt']]
                inside = ' '.join(d['text'] for d in js['detections'] if d['box_px'][0] >= x0 - 6 and d['box_px'][2] <= x1 + 6 and d['box_px'][1] >= y0 - 6 and d['box_px'][3] <= y1 + 6)
                tv = toks(val)
                if tv and all(t in toks(inside) for t in tv): return 'verified_ocr_derivative_tokens_in_rect'
            return 'NOT_FOUND_IN_OCR_DERIVATIVE'
        x0, y0, x1, y1 = e['rect_pt']
        pg = self.page(sk, pi)
        txt = pg.get_textbox(self.pm.Rect(x0 - 2, y0 - 2, x1 + 2, y1 + 2))
        if nk(val) and nk(val) in nk(txt): return 'verified_in_rect'
        if toks(val) and all(t in toks(txt) for t in toks(val)): return 'verified_tokens_in_rect'
        if nk(val) and nk(val) in nk(pg.get_text()): return 'verified_on_page_not_rect'
        if not nk(val): return 'empty_value'
        return 'NOT_FOUND'


def requested_scope(a):
    el = a.get('eligibility') or {}
    d = el.get('disciplines')
    return set(el.get('issues') or []), (None if d in (None, 'all') else d)


def main(argv=None):
    ap = argparse.ArgumentParser()
    for k in ('db', 'baseline_answers', 'ocr_dir', 'cad_dir', 'model_dir', 'out', 'private'): ap.add_argument('--' + k.replace('_', '-'), required=True)
    a = ap.parse_args(argv)
    base = json.load(open(a.baseline_answers))
    V = Verifier(a.db, a.ocr_dir, a.cad_dir, a.model_dir)
    cases = dict(T.BUSINESS); cases.update(T.UNSEEN); cases.update(NC)
    out = {}; priv = {}
    for cid, q in cases.items():
        r = Q.run(a.db, q)
        bad, mism, subst, oos = Q.resolve_citations(a.db, r)
        iss, disc = requested_scope(r)
        evid = list(r.get('evidence', []))
        if cid == 'Q12':
            evid = [e for i in r.get('register', [])[:15] for e in i.get('evidence', [])]
        leak = [e['obs_id'] for e in evid if (iss and e['issue'] not in iss) or (disc and e['discipline'] not in disc and e['discipline'] not in ('CAD', 'MODEL'))]
        ver = collections.Counter(); vrow = []
        for e in evid:
            v = V.verify(e); ver[v] += 1; vrow.append((e['obs_id'], v))
        b = base.get(cid, {})
        # baseline evidence, judged by the same requested scope and verified against the same local bytes
        bver = collections.Counter(V.verify(e) for e in b.get('evidence', [])) if b else collections.Counter()
        bleak = sum(1 for e in b.get('evidence', []) if (iss and e['issue'] not in iss) or (disc and e['discipline'] not in disc)) if b else 0
        rec = {'baseline_scope_violations': bleak, 'baseline_source_verification': dict(bver),'status_baseline': b.get('status', 'n/a (not in baseline answers)'), 'status_candidate': r['status'], 'withheld': r.get('withheld', False),
               'evidence_rows_baseline': len(b.get('evidence', [])), 'evidence_rows_candidate': len(evid),
               'issues_candidate': dict(collections.Counter(e['issue'] for e in evid)), 'disciplines_candidate': dict(collections.Counter(e['discipline'] for e in evid)),
               'issues_baseline': dict(collections.Counter(e['issue'] for e in b.get('evidence', []))), 'disciplines_baseline': dict(collections.Counter(e['discipline'] for e in b.get('evidence', []))),
               'requested_issues': sorted(iss) if (r.get('eligibility') or {}).get('parsed_issues') or (r.get('eligibility') or {}).get('as_of') else 'all',
               'requested_disciplines': disc or 'all', 'scope_violations': len(leak),
               'citations_unresolved': len(bad), 'citation_value_or_issue_mismatch': len(mism), 'substantive_findings_without_citation': len(subst), 'evidence_outside_eligible_scope': len(oos),
               'findings': len(r.get('findings', [])), 'source_verification': dict(ver),
               'unsupported_rows': sum(n for k, n in ver.items() if k.startswith('NOT_FOUND'))}
        # case-specific audits
        if cid == 'Q02':
            rec['non_FP_rows'] = sum(e['discipline'] != 'FP' for e in evid)
            rec['rows_not_bound_to_fire_pump'] = sum(not Q.anchored({'subject': e['subject'], 'heading': e['heading'], 'context': '', 'value_raw': e['value_raw']}, ['FIRE PUMP']) for e in evid)
            rec['rows_not_bound_to_fire_pump_note'] = 'binding checked on returned subject/heading/value only (context withheld from answers); rows can be bound via row context in the store'
        if cid == 'Q06':
            rooms = [f for f in r['findings'] if f['type'] == 'room']; sched = [f for f in r['findings'] if f['type'] == 'schedule_row']
            rec['supported_room_tags'] = len(rooms); rec['related_corroboration_only'] = sum(f['type'] == 'related_corroboration' for f in r['findings'])
            ev = {e['obs_id']: e for e in r['evidence']}
            si = {ev[c]['issue'] for f in sched for c in f['citations'] if c in ev}
            rec['cross_issue_supporting_joins'] = sum(1 for f in rooms for c in f['citations'] if c in ev and si and ev[c]['issue'] not in si)
        if cid == 'Q09':
            rec['refused'] = r['status'] == 'REFUSED_UNSUPPORTED'
            rec['numeric_quantity_asserted'] = bool(re.search(r'\b\d[\d,.]*\s*(LF|FT|FEET|M)\b', r['conclusion'], re.I))
        if cid == 'Q11':
            rec['findings_without_citation'] = sum(not f['citations'] for f in r['findings'])
            ba = [f for f in r['findings'] if f['type'] == 'before_after']
            ev = {e['obs_id']: e for e in r['evidence']}
            rec['before_after_with_two_issue_witnesses'] = sum(1 for f in ba if len({ev[c]['issue'] for c in f['citations'] if c in ev}) == 2)
            rec['physical_movement_concluded'] = bool(re.search(r'\bmoved\b', r['conclusion']))
            rec['pair'] = r.get('pair')
        if cid == 'Q12':
            reg = r.get('register', [])[:15]
            rec['items'] = len(reg); rec['distinct_refs'] = len({c for i in reg for c in i['citations']})
            rec['items_with_inline_evidence'] = sum(bool(i.get('evidence')) for i in reg)
            rec['refs_with_inline_locator'] = len({e['obs_id'] for i in reg for e in i.get('evidence', [])})
        if cid == 'NC08':
            rec['explicit_unresolved'] = r['status'] in ('UNRESOLVED', 'ABSTAIN')
        out[cid] = rec
        priv[cid] = {'answer': r, 'verification_rows': vrow}
    json.dump(out, open(a.out, 'w'), indent=1)
    json.dump(priv, open(a.private, 'w'), indent=1, default=str)
    tot = collections.Counter()
    for k, v in out.items():
        tot['scope_violations'] += v['scope_violations']; tot['unsupported_rows'] += v['unsupported_rows']; tot['citations_unresolved'] += v['citations_unresolved']
        tot['mismatch'] += v['citation_value_or_issue_mismatch']; tot['uncited'] += v['substantive_findings_without_citation']; tot['rows'] += v['evidence_rows_candidate']
    print(json.dumps(tot))
    for k, v in out.items():
        print(k, v['status_baseline'], '->', v['status_candidate'], 'rows', v['evidence_rows_baseline'], '->', v['evidence_rows_candidate'], 'leak', v['scope_violations'], 'unsup', v['unsupported_rows'], 'unres', v['citations_unresolved'], 'mism', v['citation_value_or_issue_mismatch'], 'uncited', v['substantive_findings_without_citation'], v['source_verification'])


if __name__ == '__main__':
    main()
