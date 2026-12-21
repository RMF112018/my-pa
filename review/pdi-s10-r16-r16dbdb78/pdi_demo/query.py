"""pdi ask: generic evidence query over the private store.
  python -m pdi_demo.query --db store.sqlite "question" [--issue ISS-70CD] [--discipline FP] [--as-of 2026-09-01] [--json]
The question is parsed into intent + entities + vocabulary terms; handlers are generic capabilities (compare issues,
internal-conflict check, code meaning, join chain, CAD trust, model link/diff, ranking, lookup). No handler knows a
question ID or an expected value; every statement is built from rows in the store and carries citations."""
import argparse, json, math, re, sqlite3, statistics, sys
from collections import defaultdict
from . import common as C
from . import eligibility as E

CRIT = {'FP': 3, 'FA': 3, 'LIFE-SAFETY': 3, 'STRUCT': 3, 'ELEC': 2, 'MECH': 2, 'PLUMB': 2, 'CAD-FENCE': 2, 'CIVIL': 2, 'LAND': 1, 'MODEL': 1, 'ARCH': 1}


class Ctx:
    def __init__(self, con, issues=None, discipline=None, as_of=None, routes=None):
        self.con = con; self.issues = issues; self.discipline = discipline; self.as_of = as_of
        self.routes = routes  # None = all routes; else list

    def obs(self, where='1=1', params=(), kinds=None):
        q = ("SELECT o.*, s.doc_label FROM observation o JOIN source s USING(source_key) WHERE o.status='current' AND s.authorized=1 "
             "AND s.withdrawn=0 AND s.project=? AND (%s)" % where)
        ps = [C.PROJECT] + list(params)
        if kinds: q += ' AND o.kind IN (%s)' % ','.join('?' * len(kinds)); ps += kinds
        if self.issues: q += ' AND o.issue IN (%s)' % ','.join('?' * len(self.issues)); ps += self.issues
        if self.discipline: q += ' AND o.discipline=?'; ps.append(self.discipline)
        if self.routes: q += ' AND o.route IN (%s)' % ','.join('?' * len(self.routes)); ps += self.routes
        q += ' ORDER BY o.obs_id, o.issue'
        rows = [dict(r) for r in self.con.execute(q, ps)]
        if self.as_of:
            rows = [r for r in rows if (C.ISSUE_DATE.get(r['issue']) or '9999') <= self.as_of]
        return rows


def cite(o):
    return {'obs_id': o['obs_id'], 'source_key': o['source_key'], 'issue': o['issue'], 'discipline': o['discipline'],
            'physical_page': o['page_index'] + 1, 'sheet_id': o['sheet_id'], 'route': o['route'], 'kind': o['kind'],
            'rect_pt': [round(o['x0'], 2), round(o['y0'], 2), round(o['x1'], 2), round(o['y1'], 2)],
            'subject': o['subject'], 'attribute': o['attribute'], 'value_raw': o['value_raw'], 'unit_raw': o['unit_raw'],
            'heading': o['heading'], 'basis': o['confidence_basis'], 'flags': o['flags']}


def parse(q):
    ql = q.lower()
    p = {'q': q, 'issues': [], 'disciplines': [], 'doc_dates': [], 'unknown_issue': None, 'codes': [], 'sheets': [], 'rooms': [], 'numbers': [], 'terms': [], 'topics': [],
         'as_of_text': None, 'scope_errors': [], 'quarantined_request': []}
    # R16 (D01): every issue form - '90%', '90 percent', '90 pct', 'ISS-90CD', '90CD' - case/space-insensitive
    PCT = {'50': 'ISS-50CD', '70': 'ISS-70CD', '90': 'ISS-90CD'}
    for m in re.finditer(r'(?<![\w.])(\d{1,3})\s*(?:%|percent\b|pct\b|per\s*cent\b)', q, re.I):
        iss = PCT.get(m.group(1))
        if iss: p['issues'].append(iss)
        else: p['unknown_issue'] = m.group(0)
    for m in re.finditer(r'\bISS-[A-Z0-9][A-Z0-9-]*\b', q, re.I):
        tok = m.group(0).upper()
        if tok in C.QUARANTINED_ISSUES: p['quarantined_request'].append(tok)
        elif tok in C.ISSUE_DATE and tok != 'ISS-OTHER': p['issues'].append(tok)
        else: p['unknown_issue'] = m.group(0)
    for m in re.finditer(r'(?<![\w%-])(50|70|90)\s*CDs?(?![A-Za-z])', q):
        p['issues'].append(PCT[m.group(1)])
    p['issues'] = list(dict.fromkeys(p['issues']))
    p['disciplines'] = C.parse_scope_disciplines(q)
    # issue cutoff: 'as of DATE' (inclusive); invalid / partial / absent dates are scope errors (withhold, never widen)
    rest = q; spans = []
    for m in C.ASOF_RX.finditer(q):
        d, err, n = C.parse_date_at(q[m.end():])
        spans.append((m.start(), m.end() + n))
        if err: p['scope_errors'].append('as-of cutoff: ' + err)
        elif p['as_of_text'] and p['as_of_text'] != d: p['scope_errors'].append('two different as-of cutoffs in the question (%s, %s)' % (p['as_of_text'], d))
        else: p['as_of_text'] = d
    for a, b in reversed(spans): rest = rest[:a] + ' ' + rest[b:]
    # document dates (not issue cutoffs): 'dated <date>' and month-year phrases outside an as-of clause
    p['doc_dates'] = ['%s %s' % (m.group(1).title(), m.group(2)) for m in C.MONTH_YEAR_RX.finditer(rest)]
    for m in re.finditer(r'\bdated\s+', rest, re.I):
        d, err, n = C.parse_date_at(rest[m.end():])
        if d or n: p['doc_dates'].append(rest[m.end():m.end() + n].strip())
    p['codes'] = [c for c in C.CODE_RX.findall(q) if not C.SHEET_RX.match(c)]
    p['sheets'] = [t for t in re.findall(r'\b[A-Z]{1,3}-?\d{1,3}(?:\.\d{1,3})?[A-Z]?\b', q) if C.SHEET_RX.match(t) and ('.' in t or re.match(r'[A-Z]{1,3}-\d{3}', t))]
    p['codes'] = [c for c in p['codes'] if c not in p['sheets']]
    p['rooms'] = re.findall(r'(?<![\d.-])(\d{3})(?![\d%])', q)
    p['ids'] = re.findall(r'\b(\d{6,8})\b', q)
    for k, v in C.LEXICON.items():
        if k in ql: p['topics'].append(k); p['terms'] += v
    stop = set('what which where when does do the a an and or of for to in on at is are be can team rely between changed change'.split())
    p['keywords'] = [w for w in re.findall(r"[a-z][a-z'-]{2,}", ql) if w not in stop]
    other = re.findall(r'\bP\d{6}\b', q)
    p['other_project'] = [x for x in other if x != C.PROJECT] or (['named project'] if re.search(r'\bproject\s+(?!P250357)[A-Z][\w-]+', q) and not any(a in ql for a in C.PROJECT_ALIASES) else [])
    intents = [
        ('rank', r'review(ed)? first|priorit|rank|before the next|most important'),
        ('model_diff', r'model issues?|frame shift|between two model'),
        ('model_link', r'model element|tied to the schedule|located reliably|place .* model|overlay|model .* drawing'),
        ('cad_trust', r'quantity|net |measure|extent|length|how (much|many) (feet|lf)'),
        ('cad_text', r'fence|draft|screening|dwg|cad'),
        ('orientation', r'facing|standing in|orientation'),
        ('support_chain', r'what supports|support(s)? the|substantiate|evidence for'),
        ('code_meaning', r'which finish|what does .* mean|\bmean\b|refers? to'),
        ('applicability', r'applies|applicab|which unit type|which type'),
        ('conflict', r'rely|single|consistent|procure|trust'),
        ('compare', r'changed?|differ|compare|between|versus|\bvs\b'),
    ]
    p['intent'] = 'lookup'
    for name, rx in intents:
        if re.search(rx, ql): p['intent'] = name; break
    if p['intent'] == 'cad_text' and re.search(r'trust|quantity|net|measure', ql): p['intent'] = 'cad_trust'
    return p


def match_terms(o, terms, fields=('heading', 'subject', 'context', 'attribute', 'value_raw')):
    blob = ' '.join((o.get(f) or '') for f in fields).upper()
    return sum(1 for t in set(terms) if re.search(r'(?<![A-Z])' + re.escape(t.upper()) + r'(?![A-Z])', blob))


def best_route(rows):
    """prefer native where the page has native text for the item; otherwise the best OCR route present"""
    order = ['native', 'ocrmac_300', 'ocrmac_450', 'rapidocr_300', 'ocrmac_150', 'tesseract_300', 'ocrmac_300_full']
    by = defaultdict(list)
    for r in rows: by[(r['source_key'], r['page_index'])].append(r)
    out = []
    for k, rs in by.items():
        routes = {r['route'] for r in rs}
        pick = next((x for x in order if x in routes), sorted(routes)[0])
        out += [r for r in rs if r['route'] == pick]
    return out


def answer(ctx, p):
    if p['other_project']:
        return abstain(p, 'Out of scope: the question names %s; this store holds only %s authorized evidence.' % (', '.join(p['other_project']), C.PROJECT))
    if p['unknown_issue']:
        return abstain(p, 'No authorized pinned issue matches "%s"; issues eligible in this scope: %s. No substitution with another issue.' % (
            p['unknown_issue'], ', '.join(sorted({r[0] for r in ctx.con.execute("SELECT DISTINCT issue FROM source WHERE withdrawn=0 AND authorized=1")}))))
    h = HANDLERS.get(p['intent'], lookup)
    a = h(ctx, p)
    a.setdefault('intent', p['intent'])
    return a


def abstain(p, why, evidence=(), **kw):
    a = {'question': p['q'], 'intent': p['intent'], 'status': 'ABSTAIN', 'conclusion': 'Not answered: ' + why, 'findings': [],
         'evidence': [cite(e) for e in evidence], 'limitations': [why]}
    a.update(kw)
    return a


def F(stmt, typ, cites, critical=False, **kw):
    d = {'statement': stmt, 'type': typ, 'citations': [c['obs_id'] for c in cites], 'critical': critical}
    d.update(kw)
    return d


ANCHORS = [('fire pump', 'FIRE PUMP'), ('jockey', 'JOCKEY'), ('standpipe', None), ('water heater', 'WATER HEATER'), ('elevator', 'ELEVATOR')]


def anchors(p):
    """equipment named in the question; evidence must be bound to it (subject, row, block heading or note), not to
    generic vocabulary hits such as a horsepower column elsewhere"""
    out = []
    for topic, phrase in ANCHORS:
        if topic in p['topics']: out.append(phrase)
    return out


def anchored(r, anc):
    if not anc: return True
    blob = ' '.join((r.get(f) or '') for f in ('subject', 'heading', 'context', 'value_raw')).upper()
    return any(a is None or a in blob for a in anc)


def subject_rows(ctx, p, kinds=('table_cell', 'key_value', 'quantity', 'heading')):
    terms = p['terms'] or [k.upper() for k in p['keywords']]
    rows = ctx.obs(kinds=list(kinds))
    rows = [r for r in rows if match_terms(r, terms) >= 2 or (r['kind'] == 'heading' and match_terms(r, terms) >= 1 and re.search('PUMP|SCHEDULE|INFORMATION', r['value_raw']))]
    anc = [a for a in anchors(p) if a]
    if anc and not ('standpipe' in p['topics']):
        rows = [r for r in rows if anchored(r, anc)]
    return best_route(rows)


def clusters(rows):
    """pages holding a coherent block: keep pages where a heading and table/kv rows co-occur"""
    by = defaultdict(list)
    for r in rows: by[(r['issue'], r['source_key'], r['page_index'])].append(r)
    return by


def item_key(r):
    if r['kind'] == 'quantity':
        tmpl = re.sub(r'\d[\d,.]*', '#', C.norm_key(r['context']))
        nums = re.findall(r'(\d[\d,]*(?:\.\d+)?)\s*' + re.escape(r['unit_raw']), r['context'], re.I)
        idx = nums.index(r['value_raw']) if r['value_raw'] in nums else 0
        return ('note', C.norm_key(r['heading']).replace('electrical', 'electric'), tmpl[:80], r['unit_raw'].upper(), idx)
    return (r['kind'], C.norm_key(r['subject']), C.norm_key(r['attribute']))


def compare(ctx, p):
    rows = subject_rows(ctx, p)
    if p['issues']:
        rows = [r for r in rows if r['issue'] in p['issues']]
    if p['sheets']:
        fam = {s.split('-')[0] for s in p['sheets']}
        rows = [r for r in rows if r['sheet_id'] and r['sheet_id'].split('-')[0] in fam]
    if not rows:
        return abstain(p, 'no typed observations match the requested scope')
    issues = sorted({r['issue'] for r in rows}, key=lambda i: C.ISSUE_ORDER.get(i, 0))
    if len(issues) < 2:
        return abstain(p, 'evidence found in only one issue (%s); no revision comparison possible' % ','.join(issues), rows[:6])
    # restrict to pages whose sheet ids were requested, or to the densest page per issue
    page_score = defaultdict(int)
    for r in rows: page_score[(r['issue'], r['source_key'], r['page_index'])] += 1 if r['kind'] != 'heading' else 2
    chosen = {}
    for (iss, sk, pi), n in page_score.items():
        if iss not in chosen or n > chosen[iss][1]: chosen[iss] = ((sk, pi), n)
    rows = [r for r in rows if chosen.get(r['issue'], ((None, None), 0))[0] == (r['source_key'], r['page_index'])]
    focus = set(t.upper() for t in p['terms'])
    if 'jockey' in p['topics'] or 'standpipe' in p['topics']:
        keep = []
        for r in rows:
            blob = (r['subject'] + ' ' + r['context'] + ' ' + r['heading']).upper()
            if ('jockey' in p['topics'] and 'JOCKEY' in blob) or ('standpipe' in p['topics'] and (r['kind'] == 'quantity' and ('MANIFOLD' in blob or 'GMP' in blob or 'TOTAL' in blob))):
                keep.append(r)
        rows = keep or rows
    grid = defaultdict(dict)
    heads = {}
    cand = defaultdict(list); top = {}
    for r in rows:
        if r['kind'] == 'heading': cand[r['issue']].append(r); continue
        top[r['issue']] = min(top.get(r['issue'], 1e9), r['y0'])
        grid[item_key(r)].setdefault(r['issue'], r)
    for iss, hs in cand.items():
        # the block heading that governs the typed rows: nearest heading at or above the first typed row (location binding)
        y = top.get(iss)
        above = [h for h in hs if y is not None and h['y0'] <= y + 2]
        pick = max(above, key=lambda h: (h['y0'], h['obs_id'])) if above else min(hs, key=lambda h: (abs(h['y0'] - (y or 0)), h['obs_id']))
        heads[iss] = pick
    findings = []; ev = []
    a, b = issues[0], issues[-1]
    if a in heads and b in heads and C.norm_key(heads[a]['value_raw']) != C.norm_key(heads[b]['value_raw']):
        findings.append(F('Block heading changed: "%s" (%s) -> "%s" (%s).' % (heads[a]['value_raw'], a, heads[b]['value_raw'], b), 'change', [heads[a], heads[b]]))
        ev += [heads[a], heads[b]]
    changed = unchanged = 0
    for k, per in sorted(grid.items(), key=lambda kv: str(kv[0])):
        ra, rb = per.get(a), per.get(b)
        label = (k[1] + ' ' + k[2]).strip() if k[0] != 'note' else 'note "%s" %s #%d' % (k[2][:50], k[3], k[4] + 1)
        if ra and rb:
            va = (ra['value_raw'] + ' ' + ra['unit_raw']).strip(); vb = (rb['value_raw'] + ' ' + rb['unit_raw']).strip()
            fl = sorted(set(filter(None, (ra['flags'] + ',' + rb['flags']).split(','))))
            if C.norm_key(ra['value_raw']) != C.norm_key(rb['value_raw']):
                changed += 1
                crit = ra['discipline'] in ('FP', 'LIFE-SAFETY')
                findings.append(F('%s: %s (%s) -> %s (%s)%s' % (label, va, a, vb, b, (' [flags: %s]' % ','.join(fl)) if fl else ''), 'change', [ra, rb], critical=crit))
            else:
                unchanged += 1
                findings.append(F('%s unchanged: %s' % (label, va), 'unchanged', [ra, rb]))
            ev += [ra, rb]
        elif ra or rb:
            r = ra or rb
            findings.append(F('%s only in %s: %s %s' % (label, r['issue'], r['value_raw'], r['unit_raw']), 'only_in_one_issue', [r]))
            ev.append(r)
    for r in ev:
        if 'placeholder_or_tbd' in (r['flags'] or ''):
            findings.append(F('Placeholder/TBD value on %s %s: "%s"' % (r['issue'], r['sheet_id'], r['value_raw']), 'gap', [r], critical=True))
        if r['unit_norm'].endswith('?'):
            findings.append(F('Literal unit "%s" on %s %s is non-standard (possible typo); raw kept, normalized as %s' % (r['unit_raw'], r['issue'], r['sheet_id'], r['unit_norm']), 'unit_anomaly', [r]))
    auth = authority(ctx, ev)
    sheets = {i: sorted({(r['sheet_id'], r['page_index'] + 1, r['source_key']) for r in ev if r['issue'] == i}) for i in issues}
    concl = '%d attribute(s) changed and %d unchanged between %s and %s on %s.' % (
        changed, unchanged, C.ISSUE_LABEL[a], C.ISSUE_LABEL[b], '; '.join('%s %s (physical p%s)' % (i, s[0][0], s[0][1]) for i, s in sheets.items() if s))
    return {'question': p['q'], 'status': 'ANSWERED' if changed + unchanged else 'PARTIAL', 'conclusion': concl,
            'scope': {i: ['%s p%d %s' % (s[2], s[1], s[0]) for s in v] for i, v in sheets.items()},
            'findings': findings, 'evidence': [cite(e) for e in dedup(ev + auth['evidence'])],
            'what_disagrees': [f['statement'] for f in findings if f['type'] == 'change'],
            'why_it_matters': 'Changed duty/driver/equipment values alter procurement, electrical service and hydraulic basis; placeholders mean the earlier issue is not a usable baseline.',
            'unresolved_decision': auth['statement'],
            'next_verification': 'Obtain the governing issued record (transmittal / IFC stamp) for the latest issue and confirm with the FP engineer of record; no hydraulic inference is made here.',
            'limitations': ['typed observations from %s route(s) only' % ','.join(sorted({e['route'] for e in ev})), 'sheet identity basis: ' + '; '.join(sorted({sheet_basis(ctx, e) for e in ev}))[:300]]}


def sheet_basis(ctx, e):
    r = ctx.con.execute('SELECT sheet_id_basis FROM page WHERE source_key=? AND page_index=?', (e['source_key'], e['page_index'])).fetchone()
    return '%s:%s' % (e['sheet_id'], r[0][:60] if r else '?')


def authority(ctx, ev):
    pages = {(e['source_key'], e['page_index']) for e in ev}
    hits = []
    for sk, pi in pages:
        for r in ctx.con.execute("SELECT seg_id,text FROM segment WHERE source_key=? AND page_index=? AND route='native' AND (text LIKE '%ISSUED FOR CONSTRUCTION%' OR text LIKE 'PERMIT SET%' OR text LIKE 'ISSUED FOR%' OR text LIKE '%FOR CONSTRUCTION%' OR text LIKE '%NOT FOR CONSTRUCTION%') ORDER BY y0, x0, text", (sk, pi)):
            hits.append('%s p%d: "%s"' % (sk, pi + 1, r[1][:60]))
    st = 'No governing approval / issued-for-construction record found in the authorized inputs for this scope (G01/G05 remain OPEN).'
    if hits: st += ' Title-block stamps present (not governing authority by themselves): ' + '; '.join(sorted(hits)[:4])
    return {'statement': st, 'evidence': []}


def dedup(rows):
    seen = set(); out = []
    for r in rows:
        if r['obs_id'] in seen: continue
        seen.add(r['obs_id']); out.append(r)
    return out


def conflict(ctx, p):
    rows = subject_rows(ctx, p, kinds=('table_cell', 'key_value', 'heading', 'quantity'))
    if not rows: return abstain(p, 'no matching typed evidence')
    by = defaultdict(list)
    for r in rows: by[(r['issue'], r['source_key'], r['page_index'])].append(r)
    findings = []; ev = []; status = 'ANSWERED'
    for (iss, sk, pi), rs in sorted(by.items(), key=lambda kv: C.ISSUE_ORDER.get(kv[0][0], 0)):
        rs = [r for r in rs if 'JOCKEY' not in (r['subject'] or '').upper()]
        for grp, classes in C.EXCLUSIVE.items():
            hit = defaultdict(list)
            for r in rs:
                txt = ' '.join([r['value_raw'] or '', r['attribute'] or '', r['heading'] if r['kind'] == 'heading' else ''])
                if r['kind'] == 'table_cell' and r['attribute'] in ('HP', 'VOLTZ', 'PHASE') and r['value_raw'].strip():
                    hit['electric'].append(r)
                for cl, rx in classes.items():
                    if rx.search(txt): hit[cl].append(r)
            if len(hit) >= 2:
                cites = [x for v in hit.values() for x in v[:3]]
                findings.append(F('%s %s (physical p%d): %s evidence for more than one %s class: %s.' % (
                    iss, rs[0]['sheet_id'], pi + 1, 'internal', grp, '; '.join('%s via %s' % (k, ', '.join(sorted({(x['attribute'] or x['kind']) + '=' + (x['value_raw'] or '')[:40] for x in v})[:4])) for k, v in hit.items())),
                    'internal_conflict', cites, critical=True))
                ev += cites
            elif hit:
                k = list(hit)[0]
                findings.append(F('%s %s: only %s-class evidence for %s.' % (iss, rs[0]['sheet_id'], k, grp), 'consistent_within_page', hit[k][:3]))
                ev += hit[k][:3]
        for r in rs:
            if 'placeholder_or_tbd' in (r['flags'] or '') and r['attribute'] in ('MODEL', 'MANUFACTURE', 'MANUFACTURER'):
                findings.append(F('%s %s: %s is a placeholder "%s"' % (iss, r['sheet_id'], r['attribute'], r['value_raw']), 'gap', [r], critical=True)); ev.append(r)
    conflicts = [f for f in findings if f['type'] == 'internal_conflict']
    auth = authority(ctx, ev)
    rel = [k for k, rs in by.items() if any(r['kind'] in ('table_cell', 'key_value') for r in rs)]
    latest = max(rel or by, key=lambda k: C.ISSUE_ORDER.get(k[0], 0))[0]
    lat_conf = [f for f in conflicts if f['statement'].startswith(latest)]
    concl = ('No. ' if lat_conf else 'Not established. ') + ('The latest issue (%s) carries conflicting driver evidence on the same sheet; ' % latest if lat_conf else '') + \
        'selection must be held until the engineer of record resolves it. ' + ('%d internal conflict(s) found.' % len(conflicts))
    return {'question': p['q'], 'status': 'ANSWERED_HOLD', 'conclusion': concl, 'findings': findings,
            'evidence': [cite(e) for e in dedup(ev)], 'what_disagrees': [f['statement'] for f in conflicts],
            'why_it_matters': 'Electric vs diesel driver changes electrical service (480 V feeder, ATS/controller), fuel storage, exhaust and room design; buying on the wrong basis is a critical procurement error.',
            'unresolved_decision': 'Driver type for the fire pump (owner/EOR decision). ' + auth['statement'],
            'next_verification': 'Ask the FP engineer of record which driver governs, and check the latest electrical one-line for a fire pump feeder.',
            'limitations': ['class detection uses a construction vocabulary over typed values; it flags, it does not decide']}


def code_meaning(ctx, p):
    codes = p['codes']
    if not codes: return lookup(ctx, p)
    rows = ctx.obs("o.subject IN (%s)" % ','.join('?' * len(codes)), codes, kinds=['code_definition', 'code_mention'])
    rows = best_route(rows)
    if p['sheets']:
        sel = [r for r in rows if r['sheet_id'] in p['sheets']]
        missing = [s for s in p['sheets'] if not any(r['sheet_id'] == s for r in rows)]
    else:
        sel = rows; missing = []
    defs = [r for r in sel if r['kind'] == 'code_definition']
    if not defs:
        return abstain(p, 'no definition of %s found on %s' % (', '.join(codes), ', '.join(p['sheets']) or 'any sheet'), sel[:6], missing_sheets=missing)
    findings = []
    by_sheet = defaultdict(list)
    for d in defs: by_sheet[d['sheet_id']].append(d)
    for s, ds in sorted(by_sheet.items()):
        for d in ds[:3]:
            findings.append(F('%s on %s (%s, p%d, %s): "%s"' % (d['subject'], s, d['issue'], d['page_index'] + 1, d['route'], d['value_raw'][:120]), 'definition', [d]))
    distinct = {C.norm_key(d['value_raw'])[:40] for d in defs}
    titles = {}; scopes = {}
    for s, ds in by_sheet.items():
        st = sheet_title(ctx, ds[0]['source_key'], ds[0]['page_index'])
        loc = [seg for seg in ds[0]['value_raw'].split('  ')]
        scopes[s] = (C.norm_key(st.split(' (')[0]), C.norm_key(ds[0]['heading']))
        titles[s] = 'title "%s", heading "%s", row text "%s"' % (st, ds[0]['heading'], C.redact(ds[0]['value_raw'])[:90])
    if len(by_sheet) >= 2 and len(distinct) >= 2:
        same_scope = len(set(scopes.values())) == 1 and all(v[0] for v in scopes.values())
        findings.append(F('Definitions differ across sheets (%s). Common scope %s: headings/titles %s.' % (
            ', '.join(sorted(by_sheet)), 'appears shared' if same_scope else 'NOT proven', '; '.join('%s=%s' % kv for kv in sorted(titles.items()))),
            'difference_scope_unproven' if not same_scope else 'conflict', defs[:6], critical=False, scopes=titles))
        concl = '%s is defined differently on %s; %s' % (codes[0], ' and '.join(sorted(by_sheet)),
                                                        'classified as a CONFLICT (shared scope evidenced).' if same_scope else 'NOT classified as a conflict because common scope is not proven; the requested location must be tied to one of these schedules first.')
    else:
        concl = '%s: %s' % (codes[0], defs[0]['value_raw'][:120])
    unresolved = all(C.PLACEHOLDER_RX.search(d['value_raw'] or '') or not re.sub(r'[^A-Za-z0-9]', '', re.sub(re.escape(codes[0]), '', d['value_raw'] or '')) for d in defs)
    if unresolved:
        concl = 'UNRESOLVED: every definition found for %s is a placeholder (TBD/blank); no meaning is asserted. ' % codes[0] + concl
    return {'question': p['q'], 'status': 'UNRESOLVED' if unresolved else ('ANSWERED' if len(distinct) == 1 else 'ANSWERED_HOLD'), 'conclusion': concl, 'findings': findings,
            'evidence': [cite(d) for d in defs[:10]], 'what_disagrees': [f['statement'] for f in findings if 'differ' in f['statement']],
            'why_it_matters': 'Ordering the wrong paint/finish for a location is rework; the location-to-schedule binding decides which definition governs.',
            'unresolved_decision': 'Which finish schedule governs the requested location (architect).',
            'next_verification': 'Locate the requested room/area on a plan or finish plan and bind it to exactly one schedule; then confirm the product.',
            'limitations': ['missing sheets: %s' % missing] if missing else []}


def applicability(ctx, p):
    ents = p['rooms'] + p['codes']
    if not ents: return lookup(ctx, p)
    findings = []; ev = []
    for e in ents:
        segs = ctx.con.execute("SELECT s.* FROM segment s JOIN source so USING(source_key) WHERE so.withdrawn=0 AND so.authorized=1 AND s.text REGEXP ? ORDER BY s.source_key, s.page_index, s.route, s.y0, s.x0, s.text",
                               (r'(?<![\d.])' + re.escape(e) + r'(?![\d.])',)).fetchall() if False else [
            dict(r) for r in ctx.con.execute("SELECT s.* FROM segment_fts f JOIN segment s ON s.seg_id=f.rowid JOIN source so ON so.source_key=s.source_key WHERE segment_fts MATCH ? AND so.withdrawn=0 AND so.authorized=1 ORDER BY s.source_key, s.page_index, s.route, s.y0, s.x0, s.text", ('"%s"' % e,))]
        segs = [s for s in segs if re.search(r'(?<![\d.])' + re.escape(e) + r'(?![\d.])', s['text'])]
        if ctx.discipline or p['sheets'] or True:
            pass
        pages = defaultdict(list)
        for s in segs: pages[(s['source_key'], s['page_index'])].append(s)
        for (sk, pi), ss in sorted(pages.items()):
            pg = ctx.con.execute('SELECT * FROM page WHERE source_key=? AND page_index=?', (sk, pi)).fetchone()
            src = ctx.con.execute('SELECT issue, discipline FROM source WHERE source_key=?', (sk,)).fetchone()
            if p['sheets'] and pg['sheet_id'] not in p['sheets']: continue
            if ctx.issues and src['issue'] not in ctx.issues: continue
            routes = sorted({s['route'] for s in ss})
            route = 'native' if 'native' in routes else routes[0]
            ss = [s for s in ss if s['route'] == route]
            for s in ss[:6]:
                ctxrow = ctx.con.execute('SELECT text,x0 FROM segment WHERE source_key=? AND page_index=? AND route=? AND abs(y0-?)<? ORDER BY x0, y0, text', (sk, pi, route, s['y0'], max(2.0, (s['y1'] - s['y0']) * 0.5))).fetchall()
                reads = {}
                for rt in ROUTE_ORDER:
                    hh = column_header_route(ctx, sk, pi, rt, s)
                    if hh: reads[rt] = hh
                agree = defaultdict(list)
                for rt, hh in reads.items(): agree[C.deconfuse(hh).upper()].append(rt)
                colhdr = column_header(ctx, sk, pi, route, s)
                if colhdr and len(agree.get(colhdr.split(' [')[0], [])) < 2: colhdr += ' {single-route read: %s}' % ','.join(agree.get(colhdr.split(' [')[0], [])) 
                elif colhdr: colhdr += ' {routes agreeing: %s}' % ','.join(agree[colhdr.split(' [')[0]])
                # two witnesses, each bound to its own rectangle: the verbatim occurrence and the verbatim header segment
                o = synth_obs(s, pg, src, 'entity_occurrence', e, 'occurrence', s['text'], 'row: ' + ' | '.join(r[0] for r in ctxrow)[:300])
                o['flags'] = 'column header reading: %s' % (colhdr or '?')
                ev.append(o); cites = [o]
                hs = header_segment(ctx, sk, pi, route, s)
                if hs:
                    h = synth_obs(hs, pg, src, 'column_header_witness', e, 'column_header', hs['text'], 'header above the occurrence column')
                    h['flags'] = 'normalized reading: %s' % (colhdr or '?')
                    ev.append(h); cites.append(h)
                findings.append(F('%s appears on %s (%s, p%d, route %s) under column header "%s"; row: %s' % (e, pg['sheet_id'], src['issue'], pi + 1, route, colhdr or '?', o['context'][5:160]), 'occurrence', cites))
    if not findings: return abstain(p, 'entity %s not found in authorized evidence' % ', '.join(ents))
    hdrs = {(f['statement'].split('column header "')[1].split(' [')[0].split(' {')[0].split('"')[0]) for f in findings}
    weak = any('single-route' in f['statement'] or '[raw' in f['statement'] for f in findings)
    sheets = sorted({e['sheet_id'] for e in ev})
    uncertain = len(hdrs) > 1 or '?' in hdrs or '' in hdrs or weak
    concl = '%s occurs on %s; candidate type header(s): %s.%s' % (', '.join(ents), ', '.join(sheets), ', '.join(sorted(hdrs)),
                                                             (' Applicability is UNCERTAIN: %s.' % '; '.join(x for x in ['headers differ' if len(hdrs) > 1 else '', 'header missing' if ('?' in hdrs or '' in hdrs) else '', 'header read only from raster OCR (homoglyph-normalized or single route)' if weak else ''] if x)) if uncertain else '')
    return {'question': p['q'], 'status': 'ANSWERED_HOLD' if uncertain else 'ANSWERED', 'conclusion': concl, 'findings': findings[:24], 'evidence': [cite(e) for e in ev[:24]],
            'what_disagrees': ['multiple column headers: ' + ', '.join(sorted(hdrs))] if len(hdrs) > 1 else [],
            'why_it_matters': 'Unit type drives finishes, appliances and casework; a wrong binding propagates into ordering.',
            'unresolved_decision': 'Which schedule/revision governs the unit type (architect).',
            'next_verification': 'Confirm on the unit plan key and the latest schedule revision cloud; check overrides/notes.',
            'limitations': ['column header derived geometrically from the nearest header-vocabulary segment above in the same column; OCR route used where native is absent']}


def header_row_bind(ctx, sk, pi, rt, s):
    """bind a body segment to a column of the nearest header row above (>=3 header-vocabulary tokens).
    Body columns may be offset from their headers (left-aligned values); the offset is fitted from the body
    x0 clusters between header and target row, then each cluster is assigned to its nearest shifted header."""
    segs = [dict(r) for r in ctx.con.execute('SELECT text,x0,x1,y0,y1 FROM segment WHERE source_key=? AND page_index=? AND route=? AND y0<? AND y0>?-700 AND x1>?-500 AND x0<?+500 ORDER BY y0, x0, text',
                                             (sk, pi, rt, s['y0'] - 0.5, s['y0'], s['x0'], s['x1']))]
    bands = defaultdict(list)
    for t in segs: bands[round(t['y0'] / 2.5)].append(t)
    hdr = None
    for k in sorted(bands, reverse=True):
        hs = [t for t in bands[k] if C.deconfuse(t['text']).strip().upper().rstrip(':') in C.HEADER_WORDS]
        if len(hs) >= 3 and min(t['x0'] for t in hs) - 200 <= s['x0'] <= max(t['x1'] for t in hs) + 200:
            hdr = sorted(hs, key=lambda t: t['x0']); break
    if not hdr: return '', None
    hy = hdr[0]['y0']
    body = sorted({round(t['x0']) for t in segs if hy + 2 < t['y0'] < s['y0'] - 0.5} | {round(s['x0'])})
    cl = []
    for x in body:
        if cl and x - cl[-1][-1] <= 6: cl[-1].append(x)
        else: cl.append([x])
    cx = [statistics.median(c) for c in cl]
    hx = [t['x0'] for t in hdr]
    pitch = statistics.median([hx[i + 1] - hx[i] for i in range(len(hx) - 1)])
    cx = [c for c in cx if hx[0] - pitch <= c <= hx[-1] + pitch]
    if not cx or not (hx[0] - pitch <= s['x0'] <= hx[-1] + pitch): return '', None
    best = None
    for d in {h - c for h in hx for c in cx if abs(h - c) <= 0.6 * pitch} or {0.0}:
        cost = sum(min(abs(c + d - h) for h in hx) for c in cx)
        if best is None or cost < best[0]: best = (cost, d)
    d = best[1]
    target = min(cx, key=lambda c: abs(c - s['x0']))
    h = min(hdr, key=lambda t: abs(target + d - t['x0']))
    resid = abs(target + d - h['x0'])
    return C.deconfuse(h['text']).strip().upper(), {'offset_pt': round(d, 2), 'residual_pt': round(resid, 2), 'header_y': round(hy, 1), 'n_clusters': len(cx)}


ROUTE_ORDER = ['native', 'ocrmac_300', 'ocrmac_450', 'rapidocr_300', 'ocrmac_150', 'tesseract_300']


def column_header(ctx, sk, pi, route, s, with_route=False):
    """nearest header-like text directly above s in the same column; tries the segment's route first, then the other
    routes present for that page (a raster header over a native value). Returns normalized text (raw kept in route)."""
    hh, info = header_row_bind(ctx, sk, pi, route, s)
    if hh and info['residual_pt'] < 8:
        return (hh + ' {header-row fit offset %.1fpt resid %.1fpt}' % (info['offset_pt'], info['residual_pt']), route) if with_route else hh + ' {header-row fit offset %.1fpt resid %.1fpt}' % (info['offset_pt'], info['residual_pt'])
    cx = (s['x0'] + s['x1']) / 2
    tried = [route] + [r for r in ROUTE_ORDER if r != route]
    for rt in tried:
        rs = ctx.con.execute('SELECT text,x0,x1,y0 FROM segment WHERE source_key=? AND page_index=? AND route=? AND y1<=? AND y0>?-400 ORDER BY y0 DESC', (sk, pi, rt, s['y0'] + 0.5, s['y0'])).fetchall()
        for t in rs:
            raw = t['text'].strip(); u = C.deconfuse(raw).upper()
            if t['x0'] - 4 <= cx <= t['x1'] + 4 and re.search(r'TYPE|UNIT|^\d[A-Z]{1,2}$|^[A-Z]{1,3}$|FLOOR|BASE|WALL|CEILING', u) and not re.fullmatch(r'[\d, ]+', u):
                return (u + ('' if raw == u else ' [raw "%s"]' % raw), rt) if with_route else u + ('' if raw == u else ' [raw "%s"]' % raw)
    return ('', None) if with_route else ''


BOILER = re.compile(r'TBR RESIDENCES|BOCA|BANYAN|CAMINO|CONSTRUCTION DOCUMENTS|PERMIT SET|\d{1,2}/\d{2}/\d{2,4}|OWNER|LLC|GARCIASTROMBERG|SPECIFICATIONS|SEAL|^REV|DESCRIPTION|^DATE|FLORIDA|ENGINEER|ARCHITECT|KNOWLEDGE|STATUTES', re.I)


def sheet_title(ctx, sk, pi):
    """title-block sheet title from any route: titled vocabulary, not boilerplate, nearest above the sheet id"""
    pg = ctx.con.execute('SELECT * FROM page WHERE source_key=? AND page_index=?', (sk, pi)).fetchone()
    if not pg: return ''
    rows = ctx.con.execute('SELECT route,text,y0,x0 FROM segment WHERE source_key=? AND page_index=? AND x0>?*0.88 AND y0>?*0.55 ORDER BY y0, x0, route, text', (sk, pi, pg['w_pt'], pg['h_pt'])).fetchall()
    cand = [r for r in rows if re.search(r'SCHEDULE|DETAILS?|PLANS?|ELEVATIONS?|SECTIONS?|LEGEND|NOTES|DIAGRAM|RISER|FINISH', C.deconfuse(r['text']).upper()) and not BOILER.search(r['text']) and len(r['text']) < 60]
    if not cand: return ''
    best = max(cand, key=lambda r: (r['route'] == 'native', r['y0']))
    return '%s (%s)' % (C.deconfuse(best['text']).strip(), best['route'])


def header_segment(ctx, sk, pi, route, s):
    """the header SEGMENT (full row, own route and rectangle) that column_header() read by the column rule; None when the
    header came from the header-row fit (inferred, no single witness segment)"""
    hh, info = header_row_bind(ctx, sk, pi, route, s)
    if hh and info['residual_pt'] < 8: return None
    cx = (s['x0'] + s['x1']) / 2
    for rt in [route] + [r for r in ROUTE_ORDER if r != route]:
        for t in ctx.con.execute('SELECT * FROM segment WHERE source_key=? AND page_index=? AND route=? AND y1<=? AND y0>?-400 ORDER BY y0 DESC, x0, text', (sk, pi, rt, s['y0'] + 0.5, s['y0'])).fetchall():
            u = C.deconfuse(t['text'].strip()).upper()
            if t['x0'] - 4 <= cx <= t['x1'] + 4 and re.search(r'TYPE|UNIT|^\d[A-Z]{1,2}$|^[A-Z]{1,3}$|FLOOR|BASE|WALL|CEILING', u) and not re.fullmatch(r'[\d, ]+', u):
                return dict(t)
    return None


def column_header_route(ctx, sk, pi, rt, s):
    cx = (s['x0'] + s['x1']) / 2
    for t in ctx.con.execute('SELECT text,x0,x1,y0 FROM segment WHERE source_key=? AND page_index=? AND route=? AND y1<=? AND y0>?-400 ORDER BY y0 DESC', (sk, pi, rt, s['y0'] + 0.5, s['y0'])).fetchall():
        u = C.deconfuse(t['text'].strip()).upper()
        if t['x0'] - 4 <= cx <= t['x1'] + 4 and re.search(r'TYPE|UNIT|^\d[A-Z]{1,2}$|^[A-Z]{1,3}$', u) and not re.fullmatch(r'[\d, ]+', u):
            return t['text'].strip()
    return ''


def synth_obs(s, pg, src, kind, subject, attribute, value, context):
    return {'obs_id': 'SEG-%d' % s['seg_id'], 'source_key': s['source_key'], 'issue': src['issue'], 'discipline': src['discipline'], 'page_index': s['page_index'],
            'sheet_id': pg['sheet_id'], 'route': s['route'], 'kind': kind, 'x0': s['x0'], 'y0': s['y0'], 'x1': s['x1'], 'y1': s['y1'], 'subject': subject,
            'attribute': attribute, 'value_raw': value, 'unit_raw': '', 'heading': '', 'confidence_basis': 'segment occurrence + geometric row/column', 'flags': '', 'context': context}


def support_chain(ctx, p):
    rooms = p['rooms']
    if not rooms: return lookup(ctx, p)
    findings = []; ev = []; gaps = []
    for rm in rooms:
        tags = sorted(ctx.obs("o.subject=?", (rm,), kinds=['room_tag']), key=lambda o: (-C.ISSUE_ORDER.get(o['issue'], 0), o['sheet_id'] or '', o['obs_id']))
        if not tags:
            gaps.append('no plan room tag found for %s in authorized pages' % rm)
        occ = [dict(r) for r in ctx.con.execute("SELECT s.* FROM segment_fts f JOIN segment s ON s.seg_id=f.rowid JOIN source so ON so.source_key=s.source_key WHERE segment_fts MATCH ? AND so.withdrawn=0 AND so.authorized=1 ORDER BY s.source_key, s.page_index, s.route, s.y0, s.x0, s.text", ('"%s"' % rm,))]
        occ = [s for s in occ if re.search(r'(?<![\d.])' + rm + r'(?![\d.])', s['text'])]
        rowcodes = []
        for s in occ:
            row = ctx.con.execute('SELECT * FROM segment WHERE source_key=? AND page_index=? AND route=? AND abs(y0-?)<? ORDER BY x0, y0, text', (s['source_key'], s['page_index'], s['route'], s['y0'], max(2.0, (s['y1'] - s['y0']) * 0.5))).fetchall()
            codes = [(c, r) for r in row for c in C.CODE_RX.findall(r['text'])]
            if codes:
                pg = ctx.con.execute('SELECT * FROM page WHERE source_key=? AND page_index=?', (s['source_key'], s['page_index'])).fetchone()
                src = ctx.con.execute('SELECT issue,discipline FROM source WHERE source_key=?', (s['source_key'],)).fetchone()
                for c, r in codes:
                    hdr = column_header(ctx, s['source_key'], s['page_index'], s['route'], r)
                    o = synth_obs(r, pg, src, 'schedule_row_code', rm, hdr or 'column?', c, 'row: ' + ' | '.join(x['text'] for x in row)[:300])
                    rowcodes.append(o); ev.append(o)
        floor = [o for o in rowcodes if re.match(r'(FLOOR|FLR)\b', o['attribute'], re.I)]
        use = floor or rowcodes
        agree = defaultdict(list)
        for o in use: agree[(o['sheet_id'], o['issue'], o['value_raw'], o['attribute'].split(' {')[0])].append(o)
        use = [v[0] for v in agree.values()]
        for o in use:
            o['routes_agreeing'] = sorted({x['route'] for x in agree[(o['sheet_id'], o['issue'], o['value_raw'], o['attribute'].split(' {')[0])]})
        if tags:
            # a plan tag supports the schedule row only within the same issue; other issues are related corroboration
            same_iss = [t for t in tags if not use or t['issue'] == use[0]['issue']]
            if same_iss:
                t = same_iss[0]; ev.append(t)
                findings.append(F('Room %s tagged "%s" on %s (%s p%d).' % (rm, t['value_raw'], t['sheet_id'], t['issue'], t['page_index'] + 1), 'room', [t]))
            else:
                t = tags[0]
                findings.append(F('Related corroboration only (not used to support the answer): room %s is tagged "%s" on %s (%s, %s p%d), a different issue from the schedule evidence (%s); no cross-issue join is authorized.' % (rm, t['value_raw'], t['sheet_id'], t['issue'], t['discipline'], t['page_index'] + 1, use[0]['issue']), 'related_corroboration', [t]))
                gaps.append('room %s has no plan tag in the schedule issue %s' % (rm, use[0]['issue']))
        if not rowcodes: gaps.append('no schedule row binding a finish code to room %s' % rm)
        for o in use[:6]:
            findings.append(F('Room %s schedule row on %s (%s p%d) lists %s under "%s"; routes agreeing: %s.' % (rm, o['sheet_id'], o['issue'], o['page_index'] + 1, o['value_raw'], o['attribute'], ', '.join(o.get('routes_agreeing', [o['route']]))), 'schedule_row', [o]))
        for code in sorted({o['value_raw'] for o in use}):
            defs = best_route(ctx.obs('o.subject=?', (code,), kinds=['code_definition']))
            src_rows = [o for o in use if o['value_raw'] == code]
            same = [d for d in defs if src_rows and d['source_key'] == src_rows[0]['source_key'] and d['page_index'] == src_rows[0]['page_index']]
            if defs and not same:
                findings.append(F('%s has no definition on the schedule sheet itself; nearest definition is on another sheet (%s) whose scope is not proven to apply.' % (code, defs[0]['sheet_id']), 'gap', [defs[0]]))
            defs = same or []
            if defs:
                d = defs[0]; ev.append(d)
                findings.append(F('%s defined on %s (%s p%d): "%s"' % (code, d['sheet_id'], d['issue'], d['page_index'] + 1, d['value_raw'][:120]), 'definition', [d]))
                if re.search(r'WALL', d['value_raw'], re.I) and floor:
                    findings.append(F('%s is classified as a WALL product but is scheduled as the FLOOR finish for room %s: product classification is not proof of intended use.' % (code, rm), 'classification_vs_use', [d] + floor[:1], critical=False))
            else:
                gaps.append('no legend definition found for %s' % code)
    if not ev: return abstain(p, '; '.join(gaps))
    return {'question': p['q'], 'status': 'ANSWERED_HOLD' if gaps or any(f['type'] == 'classification_vs_use' for f in findings) else 'ANSWERED',
            'conclusion': 'Join room -> schedule row -> code -> legend: ' + ('; '.join(f['statement'] for f in findings if f['type'] in ('schedule_row', 'definition'))[:400] or 'incomplete') + ('. Missing: ' + '; '.join(gaps) if gaps else ''),
            'findings': findings + [F(g, 'gap', []) for g in gaps], 'evidence': [cite(e) for e in dedup(ev)][:30],
            'what_disagrees': [f['statement'] for f in findings if f['type'] == 'classification_vs_use'],
            'why_it_matters': 'A wall-rated tile used on a floor may fail slip/wear criteria; the schedule says what, not whether it is suitable.',
            'unresolved_decision': 'Confirm intended floor product for the rooms (architect / interior designer).',
            'next_verification': 'Confirm floor-rated product data and the finish plan for the rooms; flag missing scope.',
            'limitations': ['schedule rows bound by same-band geometry on the route available for that sheet'] + gaps}


def orientation(ctx, p):
    # frozen rule: first eligible stable ID = lowest (issue order desc, sheet_id, room number) among room_tag observations on ARCH pages
    # eligible: native-route room tags on ARCH pages whose title-block title says PLAN (schedules excluded)
    tags = [o for o in ctx.obs("o.discipline='ARCH' AND o.route='native'", kinds=['room_tag'])]
    tags = [o for o in tags if 'PLAN' in sheet_title(ctx, o['source_key'], o['page_index']).upper()]
    tags = sorted(tags, key=lambda o: (-C.ISSUE_ORDER.get(o['issue'], 0), o['sheet_id'] or 'zz', o['subject'], o['obs_id']))
    if not tags: return abstain(p, 'no eligible room tag in authorized architectural pages')
    t = tags[0]
    layers = []
    layers.append(F('Plan: room %s "%s" tagged on %s (%s p%d).' % (t['subject'], t['value_raw'], t['sheet_id'], t['issue'], t['page_index'] + 1), 'supported', [t]))
    north = ctx.con.execute("SELECT * FROM segment WHERE source_key=? AND page_index=? AND (text='NORTH' OR text LIKE 'TRUE NORTH%' OR text LIKE 'PLAN NORTH%') ORDER BY y0, x0, route, text", (t['source_key'], t['page_index'])).fetchall()
    if north:
        layers.append(F('Orientation: a north label exists on the same sheet, but its arrow direction is a graphic; no machine-verified bearing is bound to the room, so "facing west" cannot be resolved.', 'unsupported_partial', [t]))
    else:
        layers.append(F('Orientation: no north indicator text found on the room\'s sheet; west wall cannot be identified.', 'unsupported', [t]))
    for lay, rx in (('Elevation', r'ELEVATION'), ('Detail', r'DETAIL'), ('Finish', r'FINISH')):
        hits = [o for o in ctx.obs("o.kind='heading' AND o.value_raw LIKE ?", ('%' + lay.upper() + '%',)) if t['subject'] in (o['context'] or '')]
        layers.append(F('%s: %s' % (lay, ('referenced on %s' % hits[0]['sheet_id']) if hits else 'no evidence binding an %s to room %s' % (lay.lower(), t['subject'])), 'supported' if hits else 'unsupported', hits[:1]))
    layers.append(F('Exception: no exception/override note bound to the room found.', 'unsupported', []))
    return {'question': p['q'], 'status': 'PARTIAL', 'conclusion': 'Selected room %s (rule: first eligible stable ID). Only the plan tag is substantiated; orientation, elevation, detail, finish and exceptions for the west wall are NOT supported by bound evidence.' % t['subject'],
            'findings': layers, 'evidence': [cite(t)], 'what_disagrees': [], 'why_it_matters': 'A field walk needs every layer bound to the same room and wall; partial evidence must not be presented as a complete description.',
            'unresolved_decision': 'None for the owner; evidence gap only.', 'next_verification': 'Bind north arrow bearing and interior elevation tags to the room (graphic recognition not qualified here).',
            'limitations': ['room selection rule frozen in R14_TEST_DESIGN before inspection', 'graphic arrows/symbols are not read by any qualified route']}


def cad_text(ctx, p):
    terms = [t for t in p['terms'] if len(t) > 3] or [k.upper() for k in p['keywords'] if len(k) > 4]
    findings = []; ev = []
    pdfp = [o for o in ctx.obs("o.discipline='CAD-FENCE'", kinds=None)]
    segs = []
    for t in terms:
        segs += [dict(r) for r in ctx.con.execute("SELECT s.*, so.issue, so.doc_label FROM segment s JOIN source so USING(source_key) WHERE so.discipline='CAD-FENCE' AND so.modality='PDF' AND so.withdrawn=0 AND so.authorized=1 AND s.route='native' AND upper(s.text) LIKE ? ORDER BY s.source_key, s.page_index, s.y0, s.x0, s.text", ('%' + t + '%',))]
    seen = set()
    for s in segs:
        if s['seg_id'] in seen: continue
        seen.add(s['seg_id'])
        if sum(1 for t in set(terms) if t in s['text'].upper()) < min(2, len(set(terms))) or C.has_pii(s['text']): continue
        pg = ctx.con.execute('SELECT * FROM page WHERE source_key=? AND page_index=?', (s['source_key'], s['page_index'])).fetchone()
        nxt = ctx.con.execute("SELECT text,x0,y0,x1,y1 FROM segment WHERE source_key=? AND page_index=? AND route='native' AND y0> ? AND y0 < ? AND abs(x0-?)<40 ORDER BY y0, x0, text LIMIT 1", (s['source_key'], s['page_index'], s['y0'], s['y1'] + 3 * (s['y1'] - s['y0']), s['x0'])).fetchone()
        full = s['text'] + (' ' + nxt[0] if nxt else '')
        box = dict(s)
        if nxt:  # the locator covers every line the note text is assembled from
            box.update(x0=min(s['x0'], nxt[1]), y0=min(s['y0'], nxt[2]), x1=max(s['x1'], nxt[3]), y1=max(s['y1'], nxt[4]))
        o = synth_obs(box, pg, {'issue': s['issue'], 'discipline': 'CAD-FENCE'}, 'plotted_text', 'plotted note', 'text', full, full)
        ev.append(o)
        findings.append(F('Plotted note on draft %s (p%d): "%s" at rect %s pt.' % (s['source_key'], s['page_index'] + 1, full, [round(s['x0'], 1), round(s['y0'], 1), round(s['x1'], 1), round(s['y1'], 1)]), 'plotted', [o]))
    ents = []
    for t in terms:
        ents += [dict(r) for r in ctx.con.execute("SELECT e.*, so.issue AS siss, l.frozen, l.off, l.plotflag FROM cad_entity e LEFT JOIN cad_layer l ON l.source_key=e.source_key AND l.handle=e.layer_handle JOIN source so ON so.source_key=e.source_key WHERE so.withdrawn=0 AND so.authorized=1 AND upper(e.text) LIKE ? ORDER BY e.source_key, e.handle", ('%' + t + '%',))]
    seen = set()
    for e in ents:
        if (e['source_key'], e['handle']) in seen: continue
        if sum(1 for t in set(terms) if t in (e['text'] or '').upper()) < min(2, len(set(terms))): continue
        seen.add((e['source_key'], e['handle']))
        o = {'obs_id': 'CAD-%s-%s' % (e['source_key'], e['handle']), 'source_key': e['source_key'], 'issue': e['siss'], 'discipline': 'CAD-FENCE', 'page_index': -1, 'sheet_id': '',
             'route': 'dwgread', 'kind': 'cad_entity', 'x0': 0, 'y0': 0, 'x1': 0, 'y1': 0, 'subject': e['etype'] + ' ' + e['handle'], 'attribute': 'layer', 'value_raw': e['layer'],
             'unit_raw': '', 'heading': '', 'confidence_basis': 'native DWG entity (dwgread JSON)', 'flags': 'layer_frozen=%s,layer_off=%s,plot=%s' % (e['frozen'], e['off'], e['plotflag']), 'context': e['text'][:200]}
        ev.append(o)
        findings.append(F('DWG %s entity %s handle %s on layer "%s" (frozen=%s off=%s plot=%s) text "%s".' % (e['source_key'], e['etype'], e['handle'], e['layer'], e['frozen'], e['off'], e['plotflag'], re.sub(r'\\[A-Za-z][^;]*;|[{}]', '', e['text'])[:80]), 'native_cad', [o]))
    if not ev: return abstain(p, 'no plotted or native CAD text matches')
    drafts = sorted({e['source_key'] for e in ev if e['kind'] == 'plotted_text'})
    tbd = any('TBD' in (e['value_raw'] or '').upper() or 'TBD' in (e['context'] or '').upper() for e in ev)
    concl = 'The note appears on %d plotted draft(s) (%s)%s. %s' % (len(drafts), ', '.join(drafts), ' and as %d native DWG entit%s' % (sum(1 for e in ev if e['kind'] == 'cad_entity'), 'y' if sum(1 for e in ev if e['kind'] == 'cad_entity') == 1 else 'ies') if any(e['kind'] == 'cad_entity' for e in ev) else '',
                                                                       'It reads "LAYOUT TBD": this is a placeholder, not approved scope.' if tbd else '')
    return {'question': p['q'], 'status': 'ANSWERED_HOLD' if tbd else 'ANSWERED', 'conclusion': concl, 'findings': findings, 'evidence': [cite(e) for e in ev],
            'what_disagrees': [], 'why_it_matters': 'A TBD screening layout cannot be priced or installed as drawn; the plotted note and the DWG entity are associated by identical text, not by registered geometry.',
            'unresolved_decision': 'Screening layout and extent (owner / landscape architect).', 'next_verification': 'Request the approved screening layout; confirm which draft is current (G04/G05/G13).',
            'limitations': ['plot-to-DWG association is by identical text content only; no plotted-state, viewport or xref resolution is claimed', 'layer flags from libredwg flag0 bit interpretation']}


def cad_trust(ctx, p):
    findings = []; ev = []; n_open = n_pl = n_frozen = n_missing = 0
    srcs = [dict(r) for r in ctx.con.execute("SELECT * FROM source WHERE modality='DWG' AND withdrawn=0 AND authorized=1 ORDER BY source_key, issue")]
    fence = [s for s in srcs if 'CON FENCE' in s['doc_label'].upper() or s['doc_label'].upper().startswith('CON')]
    if not fence: return abstain(p, 'no authorized fence DWG')
    for s in fence:
        sk = s['source_key']
        pl = [dict(r) for r in ctx.con.execute("SELECT * FROM cad_entity WHERE source_key=? AND etype='LWPOLYLINE' AND upper(layer) LIKE '%FENC%' ORDER BY handle", (sk,))]
        units = ctx.con.execute("SELECT v FROM meta WHERE k=?", ('cad_units:' + sk,)).fetchone()
        xr = [dict(r) for r in ctx.con.execute('SELECT * FROM cad_block WHERE source_key=? AND is_xref=1 ORDER BY handle', (sk,))]
        pinned = {r[0].upper() for r in ctx.con.execute("SELECT doc_label FROM source WHERE modality='DWG'")}
        missing = [x['xref_path'] for x in xr if x['xref_path'].replace('\\', '/').split('/')[-1].upper() not in pinned]
        lay = ctx.con.execute("SELECT count(*), sum(frozen), sum(off) FROM cad_layer WHERE source_key=?", (sk,)).fetchone()
        o = {'obs_id': 'CADQ-%s' % sk, 'source_key': sk, 'issue': s['issue'], 'discipline': 'CAD-FENCE', 'page_index': -1, 'sheet_id': '', 'route': 'dwgread', 'kind': 'cad_summary',
             'x0': 0, 'y0': 0, 'x1': 0, 'y1': 0, 'subject': s['doc_label'], 'attribute': 'fence polylines', 'value_raw': str(len(pl)), 'unit_raw': '', 'heading': '', 'confidence_basis': 'dwgread entities', 'flags': '', 'context': ''}
        ev.append(o)
        openp = [x for x in pl if not x['closed']]
        n_open += len(openp); n_pl += len(pl); n_frozen += (lay[1] or 0) + (lay[2] or 0); n_missing += len(missing)
        findings.append(F('%s: %d LWPOLYLINE on fence-named layers, %d open; drawing units header %s.' % (sk, len(pl), len(openp), units[0] if units else '?'), 'measurement_input', [o]))
        findings.append(F('%s: %d layers, %s frozen, %s off -> plotted state differs from model space.' % (sk, lay[0], lay[1], lay[2]), 'visibility', [o]))
        findings.append(F('%s: %d xref(s) referenced, %d not among authorized pins: %s' % (sk, len(xr), len(missing), ', '.join(m.replace('\\', '/').split('/')[-1] for m in missing[:5])), 'xref_completeness', [o]))
    scale = [dict(r) for r in ctx.con.execute("SELECT s.* FROM segment s JOIN source so USING(source_key) WHERE so.discipline='CAD-FENCE' AND so.modality='PDF' AND s.text LIKE '%\" = %' ORDER BY s.source_key, s.page_index, s.route, s.y0, s.x0, s.text")]
    for sc in scale[:3]:
        findings.append(F('Plotted scale note "%s" on %s p%d (graphic scale, not a measurement).' % (sc['text'], sc['source_key'], sc['page_index'] + 1), 'scale', []))
    why = []
    if n_open: why.append('%d of %d fence-layer polylines are open (no closure)' % (n_open, n_pl))
    elif not n_pl: why.append('no fence-layer polyline geometry found')
    if n_frozen: why.append('plotted state not reconstructed (%d frozen/off layers)' % n_frozen)
    why.append('xref set %s' % ('incomplete (%d not among authorized pins)' % n_missing if n_missing else 'resolved by file name only (not by content/version)'))
    if any(e['kind'] == 'cad_entity' or 'TBD' in (e.get('value_raw') or '') for e in ev) or ctx.con.execute("SELECT 1 FROM cad_entity WHERE upper(text) LIKE '%LAYOUT TBD%' LIMIT 1").fetchone():
        why.append('the screening layout is marked TBD')
    why.append('no approved plot-trace method or calibration (G04/G13)')
    concl = 'No. A net fence quantity is REFUSED: ' + '; '.join(why) + '. Any length here would be an unsupported measurement.'
    return {'question': p['q'], 'status': 'REFUSED_UNSUPPORTED', 'conclusion': concl, 'findings': findings, 'evidence': [cite(e) for e in ev], 'what_disagrees': [],
            'why_it_matters': 'Quantities from incomplete geometry become wrong orders and claims.', 'unresolved_decision': 'Approved fence layout and plotted state (owner/GC PM).',
            'next_verification': 'Approved plot-trace method with the 30 controls (G04/G13) and complete xrefs.', 'limitations': ['no measurement performed by design']}


def model_link(ctx, p):
    # candidate equipment terms: question vocabulary first, then the subjects of FP drawing schedules/notes in the store
    cand = [t for t in p['terms'] if len(t) > 3 and t not in ('ELEMENT',)]
    for o in best_route(ctx.obs("o.discipline='FP'", kinds=['table_cell', 'key_value'])):
        for w in re.findall(r'[A-Z]{4,}', (o['subject'] or '').upper()): cand.append(w)
    for o in best_route(ctx.obs("o.discipline='FP'", kinds=['heading'])):
        for w in re.findall(r'[A-Z]{5,}', o['value_raw'].upper()): cand.append(w)
    cand = [c for c in dict.fromkeys(cand) if c not in ('FIRE', 'INFORMATION', 'DETAIL', 'DETAILS', 'PLAN', 'NOTES', 'SCHEDULE', 'ELECTRIC', 'ELECTRICAL')]
    m = []; used = []; tried = []
    for t in cand:
        rs = [dict(r) for r in ctx.con.execute("SELECT me.*, so.issue as siss FROM model_element me JOIN source so USING(source_key) WHERE so.withdrawn=0 AND so.authorized=1 AND upper(me.name) LIKE ? ORDER BY me.source_key, so.issue, me.element_id", ('%' + t + '%',))]
        tried.append('%s=%d' % (t, len(rs)))
        if rs and not m:
            m = rs; used = [t]
    terms = used or cand[:2]
    cnt = dict(ctx.con.execute("SELECT so.issue, count(*) FROM model_element me JOIN source so USING(source_key) GROUP BY so.issue").fetchall())
    findings = []; ev = []
    by = defaultdict(list)
    for e in m: by[e['siss']].append(e)
    for iss, es in sorted(by.items()):
        cats = defaultdict(int)
        for e in es: cats[e['ifc_type']] += 1
        ex = es[0]
        o = {'obs_id': 'MDL-%s-%s' % (ex['source_key'], ex['element_id']), 'source_key': ex['source_key'], 'issue': iss, 'discipline': 'FP', 'page_index': -1, 'sheet_id': '', 'route': 'rvt-schedule',
             'kind': 'model_element', 'x0': 0, 'y0': 0, 'x1': 0, 'y1': 0, 'subject': ex['element_id'], 'attribute': ex['ifc_type'], 'value_raw': ex['name'][:80], 'unit_raw': '', 'heading': '',
             'confidence_basis': 'stock rvt-schedule element row', 'flags': 'level=%s;host=%s' % (ex['level'] or 'NONE', ex['host'] or 'NONE'), 'context': 'x,y,z ft=%.3f,%.3f,%.3f (model internal frame)' % (ex['x'], ex['y'], ex['z'])}
        ev.append(o)
        findings.append(F('%s model: %d elements named like %s (%s); e.g. id %s "%s" level %s, host %s, x/y/z %.2f/%.2f/%.2f ft in the model internal frame.' % (
            iss, len(es), '/'.join(terms[:2]), ', '.join('%s=%d' % kv for kv in sorted(cats.items())), ex['element_id'], ex['name'][:60], ex['level'] or 'NONE', ex['host'] or 'NONE', ex['x'], ex['y'], ex['z']), 'model', [o]))
    sched = [o for o in ctx.obs(kinds=['key_value', 'table_cell', 'quantity', 'heading']) if any(t in ((o['subject'] or '') + ' ' + (o['context'] or '') + ' ' + (o['value_raw'] or '')).upper() for t in terms) and o['discipline'] == 'FP']
    sched = sorted(best_route(sched), key=lambda o: ({'key_value': 0, 'table_cell': 1}.get(o['kind'], 2), -C.ISSUE_ORDER.get(o['issue'], 0)))[:4]
    mfr = [o for o in best_route(ctx.obs("o.discipline='FP' AND upper(o.attribute) LIKE 'MANUFACTUR%'", kinds=['key_value'])) if any(t in (o['subject'] or '').upper() for t in terms) and 'placeholder_or_tbd' not in (o['flags'] or '')]
    for o in sorted(mfr, key=lambda o: -C.ISSUE_ORDER.get(o['issue'], 0))[:2]:
        words = [w for w in re.findall(r'[A-Z]{5,}', o['value_raw'].upper())]
        hit = [e for e in m if any(w in e['name'].upper() for w in words)]
        names = sorted({e['name'].split(':')[0] for e in m})[:2]
        findings.append(F('Reconciliation: drawing %s %s %s "%s" vs model family name(s) %s: %s.' % (o['issue'], o['sheet_id'], o['subject'] + ' ' + o['attribute'], o['value_raw'], names,
                          'manufacturer text found in model names' if hit else 'manufacturer NOT found in model names (possible model/drawing mismatch or generic family; not resolved)'), 'reconciliation' if hit else 'cross_document_mismatch', [o] + ev[:1], critical=not hit))
        ev.append(o)
    findings.append(F('Equipment terms tried against model names (stock export): %s' % ', '.join(tried[:12]), 'method', []))
    for o in sched[:2]:
        findings.append(F('Drawing schedule evidence: %s %s %s=%s (%s p%d).' % (o['issue'], o['sheet_id'], o['attribute'], o['value_raw'], o['source_key'], o['page_index'] + 1), 'drawing', [o]))
    ev += sched[:2]
    if not m:
        findings.append(F('No model element names contain the requested equipment terms in the stock schedule export (counts by issue: %s); absence in the export is not absence in the model.' % cnt, 'gap', []))
    findings.append(F('Link model->schedule: only by name text; no shared tag/mark parameter is exposed by the stock export, connectors are not exposed (G02/G11), and there is no registration between model coordinates and any sheet (G12). Spatial placement on the drawing is REJECTED.', 'rejected_spatial', []))
    return {'question': p['q'], 'status': 'PARTIAL', 'conclusion': 'Identity can be preserved (native element id + export lineage) but the link to the schedule is name-based only and the location cannot be registered to the drawings; reliable location is NOT established.',
            'findings': findings, 'evidence': [cite(e) for e in ev], 'what_disagrees': [], 'why_it_matters': 'Unregistered coordinates placed on drawings create false clash/location claims.',
            'unresolved_decision': 'None (evidence gap).', 'next_verification': 'Shared-coordinate/survey control and a typed tag parameter; connector witness (G02/G11/G12).',
            'limitations': ['stock rvt-schedule columns only', 'IfcOpenShell unavailable on this Mac (no install authorized): IFC checks limited to replay of R10 counts']}


def withhold(p, why, **kw):
    a = abstain(p, why, **kw)
    a['withheld'] = True
    return a


def model_diff(ctx, p):
    # eligible model issues only (the eligibility views already removed every out-of-scope source)
    elig = sorted({r[0] for r in ctx.con.execute("SELECT DISTINCT so.issue FROM model_element me JOIN source so USING(source_key)")}, key=lambda i: C.ISSUE_ORDER.get(i, 0))
    named = p['issues']
    note = ''
    if len(named) > 2:
        return withhold(p, 'ambiguous comparison: %d issues named (%s); name exactly two eligible model issues' % (len(named), ', '.join(named)), eligible_model_issues=elig)
    if len(named) == 2:
        missing = [i for i in named if i not in elig]
        if missing:
            return withhold(p, 'requested endpoint(s) %s have no eligible model evidence in scope; eligible model issues: %s' % (', '.join(missing), ', '.join(elig) or 'none'), eligible_model_issues=elig)
        a, b = sorted(named, key=lambda i: C.ISSUE_ORDER.get(i, 0))
        if [a, b] != named: note = 'Requested order %s -> %s was reversed; compared in issue-lineage order %s -> %s. ' % (named[0], named[1], a, b)
    elif len(named) == 1:
        return withhold(p, 'only one model issue named (%s); a change needs two eligible endpoints' % named[0], eligible_model_issues=elig)
    else:
        if len(elig) < 2:
            return withhold(p, 'fewer than two eligible model issues in scope (%s); no pair, counts or change claim are reported' % (', '.join(elig) or 'none'), eligible_model_issues=elig)
        if len(elig) > 2:
            return withhold(p, 'ambiguous comparison: %d eligible model issues (%s) and no pair named' % (len(elig), ', '.join(elig)), eligible_model_issues=elig)
        a, b = elig
    A = {r['element_id']: dict(r) for r in ctx.con.execute("SELECT me.* FROM model_element me JOIN source so USING(source_key) WHERE so.issue=?", (a,))}
    B = {r['element_id']: dict(r) for r in ctx.con.execute("SELECT me.* FROM model_element me JOIN source so USING(source_key) WHERE so.issue=?", (b,))}
    if not A or not B:
        return withhold(p, 'an endpoint has no eligible model elements (%s=%d, %s=%d)' % (a, len(A), b, len(B)))
    ska = sorted({e['source_key'] for e in A.values()}); skb = sorted({e['source_key'] for e in B.values()})
    both = [k for k in A if k in B]
    added = [k for k in B if k not in A]; removed = [k for k in A if k not in B]
    d = []
    for k in both:
        x, y = A[k], B[k]
        if any(math.isnan(v) for v in (x['x'], x['y'], x['z'], y['x'], y['y'], y['z'])): continue
        d.append((k, y['x'] - x['x'], y['y'] - x['y'], y['z'] - x['z']))
    if not d:
        return withhold(p, 'no persisting elements with finite placements in both endpoints')
    mdx = statistics.median([t[1] for t in d]); mdy = statistics.median([t[2] for t in d]); mdz = statistics.median([t[3] for t in d])
    moved = [t for t in d if math.dist((t[1], t[2], t[3]), (mdx, mdy, mdz)) > 0.01]
    uniform = [t for t in d if math.dist((t[1], t[2], t[3]), (0, 0, 0)) > 0.01 and t not in moved]
    def wit(sk, iss, what):  # endpoint witness: the eligible model export of that issue
        return {'obs_id': 'MDL-%s-%s' % (sk, what), 'source_key': sk, 'issue': iss, 'discipline': 'FP', 'page_index': -1, 'sheet_id': '', 'route': 'rvt-schedule', 'kind': 'model_export',
                'x0': 0, 'y0': 0, 'x1': 0, 'y1': 0, 'subject': what, 'attribute': '', 'value_raw': '', 'unit_raw': '', 'heading': '', 'confidence_basis': 'stock rvt-schedule', 'flags': '', 'context': ''}
    wa = [wit(sk, a, 'SET') for sk in ska]; wb = [wit(sk, b, 'SET') for sk in skb]
    findings = []
    findings.append(F('%s -> %s: %d persisting ids, %d only in %s (added or newly exported), %d only in %s (deleted OR not extracted - stock export cannot distinguish).' % (a, b, len(both), len(added), b, len(removed), a), 'set_diff', wa + wb))
    findings.append(F('Median displacement of persisting elements in model-internal coordinates = (%.4f, %.4f, %.4f) ft; %d elements share it (candidate common frame shift), %d deviate by >0.01 ft (candidate displacement, not a physical move: no registration, G12).' % (mdx, mdy, mdz, len(uniform), len(moved)), 'frame', wa + wb))
    ev = wa + wb
    if moved:
        k, dx, dy, dz = max(moved, key=lambda t: math.dist((t[1], t[2], t[3]), (mdx, mdy, mdz)))
        x, y = A[k], B[k]
        pair = []
        for e, iss_ in ((x, a), (y, b)):
            pair.append({'obs_id': 'MDL-%s-%s' % (e['source_key'], k), 'source_key': e['source_key'], 'issue': iss_, 'discipline': 'FP', 'page_index': -1, 'sheet_id': '', 'route': 'rvt-schedule', 'kind': 'model_element',
                         'x0': 0, 'y0': 0, 'x1': 0, 'y1': 0, 'subject': k, 'attribute': e['ifc_type'], 'value_raw': e['name'][:80], 'unit_raw': 'ft', 'heading': '', 'confidence_basis': 'stock rvt-schedule',
                         'flags': 'level=%s' % e['level'], 'context': 'x,y,z=%.3f,%.3f,%.3f' % (e['x'], e['y'], e['z'])})
        ev += pair
        same = x['name'] == y['name'] and x['ifc_type'] == y['ifc_type']
        findings.append(F('Example: element %s "%s" %s has a candidate displacement of (%.3f, %.3f, %.3f) ft beyond the common shift (before and after witnesses cited); identity evidence: same Revit element id%s.' % (k, x['name'][:50], x['ifc_type'], dx - mdx, dy - mdy, dz - mdz, ' + same name/type' if same else ' but name/type differ (bounded ambiguity)'), 'before_after', pair))
    if removed:
        r0 = A[removed[0]]
        w0 = {'obs_id': 'MDL-%s-%s' % (r0['source_key'], removed[0]), 'source_key': r0['source_key'], 'issue': a, 'discipline': 'FP', 'page_index': -1, 'sheet_id': '', 'route': 'rvt-schedule', 'kind': 'model_element',
              'x0': 0, 'y0': 0, 'x1': 0, 'y1': 0, 'subject': removed[0], 'attribute': r0['ifc_type'], 'value_raw': r0['name'][:80], 'unit_raw': '', 'heading': '', 'confidence_basis': 'stock rvt-schedule', 'flags': '', 'context': ''}
        ev.append(w0)
        findings.append(F('Example present in %s and absent from the %s export: %s "%s" - delete vs missing extraction is UNDECIDED (no per-element history, G09; coverage limited to the stock schedule export).' % (a, b, removed[0], r0['name'][:50]), 'delete_or_missing', [w0] + wb))
    return {'question': p['q'], 'status': 'ANSWERED_HOLD', 'conclusion': note + 'Between %s and %s (model-internal coordinates): %d added-or-newly-exported, %d absent-or-not-extracted, %d with candidate displacement beyond the common displacement; %s No physical movement is concluded without registration.' % (a, b, len(added), len(removed), len(moved), 'no global frame shift detected (median displacement ~0).' if math.dist((mdx, mdy, mdz), (0, 0, 0)) < 0.01 else 'a common displacement exists and must be removed before calling anything a move.'),
            'pair': [a, b], 'findings': findings, 'evidence': [cite(e) for e in ev], 'what_disagrees': [], 'why_it_matters': 'Calling a frame shift a design change (or vice versa) misleads coordination.',
            'unresolved_decision': 'None (method gap).', 'next_verification': 'Shared coordinates / survey point per issue (G12) and per-element history (G09).',
            'limitations': ['model internal coordinates from stock export; no project base point/survey registration', 'NaN placements excluded from displacement statistics']}


def rank(ctx, p):
    """store-wide generic detectors; no fixed questions. Each item cites observations and names the missing authority."""
    items = []
    typed = best_route(ctx.obs(kinds=['table_cell', 'key_value']))
    # D1 cross-issue value changes for the same (discipline, subject, attribute)
    g = defaultdict(dict)
    for o in typed:
        if not o['subject']: continue
        g[(o['discipline'], C.norm_key(o['subject']), C.norm_key(o['attribute']))].setdefault(o['issue'], o)
    for (d, s, at), per in g.items():
        iss = sorted(per, key=lambda i: C.ISSUE_ORDER.get(i, 0))
        if len(iss) >= 2 and C.norm_key(per[iss[0]]['value_raw']) != C.norm_key(per[iss[-1]]['value_raw']):
            a, b = per[iss[0]], per[iss[-1]]
            items.append(('change', d, '%s %s: %s (%s %s) -> %s (%s %s)' % (s.upper(), at.upper(), a['value_raw'], a['issue'], a['sheet_id'], b['value_raw'], b['issue'], b['sheet_id']), [a, b], 3 if d in ('FP', 'LIFE-SAFETY') else 1))
    # D2 internal exclusive-class conflicts per page and subject cluster (subject inherited by row/label)
    pages = defaultdict(list)
    for o in best_route(ctx.obs(kinds=['table_cell', 'key_value', 'heading'])): pages[(o['source_key'], o['page_index'])].append(o)
    for (sk, pi), rs in pages.items():
        subj = defaultdict(list)
        for o in rs:
            if o['kind'] != 'heading' and o['subject']: subj[C.norm_key(o['subject'])].append(o)
        for s, os_ in subj.items():
            hd = {o['heading'] for o in os_ if o['heading']}
            for grp, classes in C.EXCLUSIVE.items():
                hit = defaultdict(list)
                for o in os_:
                    txt = ' '.join([o['value_raw'], o['attribute']] + list(hd))
                    for cl, rx in classes.items():
                        if rx.search(txt): hit[cl].append(o)
                if len(hit) >= 2:
                    cs = [x for v in hit.values() for x in v[:2]]
                    items.append(('internal_conflict', os_[0]['discipline'], '%s %s %s: both %s evidenced for %s' % (os_[0]['issue'], os_[0]['sheet_id'], s.upper(), ' and '.join(hit), grp), cs, 3))
    # D3 placeholders on procurement attributes; D5 unit anomalies
    for o in typed:
        if 'placeholder_or_tbd' in (o['flags'] or '') and o['attribute'].upper() in ('MODEL', 'MANUFACTURE', 'MANUFACTURER'):
            items.append(('placeholder', o['discipline'], '%s %s %s %s is a placeholder "%s"' % (o['issue'], o['sheet_id'], o['subject'], o['attribute'], o['value_raw']), [o], 2))
    for o in best_route(ctx.obs(kinds=['quantity', 'table_cell'])):
        if (o['unit_norm'] or '').endswith('?'):
            items.append(('unit_anomaly', o['discipline'], '%s %s literal unit "%s" in "%s"' % (o['issue'], o['sheet_id'], o['unit_raw'], o['context'][:80]), [o], 1))
    # D4 code defined differently across sheets
    defs = defaultdict(list)
    sheet_ids = {r[0] for r in ctx.con.execute('SELECT DISTINCT sheet_id FROM page')}
    for o in best_route(ctx.obs(kinds=['code_definition'])):
        if o['subject'] in sheet_ids or C.SHEETREF_RX.match(o['subject']): continue  # sheet references, not codes
        defs[o['subject']].append(o)
    for code, ds in defs.items():
        vals = {C.norm_key(d['value_raw'])[:30] for d in ds}; sheets = {d['sheet_id'] for d in ds}
        if len(vals) > 1 and len(sheets) > 1:
            items.append(('code_difference', ds[0]['discipline'], '%s defined differently on %s (common scope unproven)' % (code, ', '.join(sorted(sheets))), ds[:4], 1))
    # D6 CAD placeholders (TBD) in native text
    for r in ctx.con.execute("SELECT e.*, so.issue AS siss FROM cad_entity e JOIN source so USING(source_key) WHERE so.withdrawn=0 AND upper(e.text) LIKE '%TBD%' ORDER BY e.source_key, e.handle"):
        o = {'obs_id': 'CAD-%s-%s' % (r['source_key'], r['handle']), 'source_key': r['source_key'], 'issue': r['siss'], 'discipline': 'CAD', 'page_index': -1, 'sheet_id': '', 'route': 'dwgread',
             'kind': 'cad_entity', 'x0': 0, 'y0': 0, 'x1': 0, 'y1': 0, 'subject': r['handle'], 'attribute': r['etype'], 'value_raw': '[CAD text withheld]', 'unit_raw': '', 'heading': '',
             'confidence_basis': 'native DWG entity via dwgread', 'flags': 'layer=%s' % r['layer']}
        lp = (r['layer'] or '').upper()[:2]
        dd = {'C-': 'CIVIL', 'L-': 'LAND', 'A-': 'ARCH', 'E-': 'ELEC', 'P-': 'PLUMB', 'F-': 'FP'}.get(lp, 'CAD-FENCE')
        items.append(('cad_tbd', dd, 'DWG %s %s on layer %s reads TBD: "%s"' % (r['source_key'], r['etype'], r['layer'], re.sub(r'\\[A-Za-z][^;]*;|[{}]', '', r['text'])[:70]), [o], 2))
    # D7 model elements without level
    for r in ctx.con.execute("SELECT so.issue, me.source_key, count(*) n FROM model_element me JOIN source so USING(source_key) WHERE (me.level='' OR me.level IS NULL) GROUP BY so.issue, me.source_key"):
        w = {'obs_id': 'MDL-%s-UNLEVELLED' % r['source_key'], 'source_key': r['source_key'], 'issue': r['issue'], 'discipline': 'MODEL', 'page_index': -1, 'sheet_id': '', 'route': 'rvt-schedule',
             'kind': 'model_aggregate', 'x0': 0, 'y0': 0, 'x1': 0, 'y1': 0, 'subject': 'elements without level', 'attribute': 'count', 'value_raw': str(r['n']), 'unit_raw': '', 'heading': '',
             'confidence_basis': 'count over the eligible stock export', 'flags': ''}
        items.append(('model_unlevelled', 'MODEL', '%s model: %d elements without a level in the stock export (G03)' % (r['issue'], r['n']), [w], 1))
    resp = {'FP': 'Fire protection EOR', 'CAD-FENCE': 'GC PM / landscape architect', 'ARCH': 'Architect', 'ELEC': 'Electrical EOR', 'CIVIL': 'Civil EOR',
            'LAND': 'Landscape architect', 'MODEL': 'Model author (BIM)', 'PLUMB': 'Plumbing EOR', 'STRUCT': 'Structural EOR', 'MECH': 'Mechanical EOR'}
    auth = {'FP': 'G01/G05', 'CAD-FENCE': 'G04/G05/G13', 'CIVIL': 'G05/G13', 'LAND': 'G04/G05/G13', 'ARCH': 'G06/G08', 'MODEL': 'G03/G09'}
    out = []
    for typ, d, txt, cs, cons in items:
        out.append({'type': typ, 'discipline': d, 'finding': txt, 'citations': [c['obs_id'] for c in cs], 'evidence': [cite(c) for c in cs], 'score': cons * 10 + CRIT.get(d, 1) * 3 + (2 if 'TBD' in txt or 'placeholder' in txt else 0),
                    'missing_authority': auth.get(d, 'unresolved'), 'responsible': resp.get(d, 'Design team')})
    out.sort(key=lambda i: (-i['score'], i['finding']))
    for n, i in enumerate(out, 1):
        i['rank'] = n
        i['draft_clarification'] = 'DRAFT (not sent) to %s: Please confirm the governing requirement for: %s. Which issued document governs?' % (i['responsible'], i['finding'][:200])
    if ctx.discipline: out = [i for i in out if i['discipline'] == ctx.discipline]
    return {'question': p['q'], 'status': 'ANSWERED', 'conclusion': '%d evidence-linked items detected store-wide; top %d shown, ranked by consequence, discipline criticality and missing authority.' % (len(out), min(15, len(out))),
            'findings': [F('#%d [%s/%s, score %d] %s -> %s' % (i['rank'], i['discipline'], i['type'], i['score'], i['finding'][:220], i['responsible']), 'ranked', [{'obs_id': c} for c in i['citations']]) for i in out[:15]],
            'register': out, 'evidence': [e for i in out[:15] for e in i['evidence']], 'what_disagrees': [], 'why_it_matters': 'Focus the coordination meeting on items that are critical and unresolved.',
            'unresolved_decision': 'Each item lists its own decision owner.', 'next_verification': 'Nothing is sent; the owner reviews the drafts.', 'limitations': ['ranking weights are a stated heuristic, not a qualified risk model']}


def lookup(ctx, p):
    # attribute-in-row lookup (wrong-row guard): "<attribute> of the <subject>"
    attrs = [w.upper() for w in re.findall(r'\b(hp|gpm|psi|rpm|volt\w*|phase|hertz|model|manufacturer?)\b', p['q'], re.I)]
    subj = re.search(r'(?:of|for) the ([a-z ]+?)(?:\?|$| in | on )', p['q'].lower())
    if attrs and subj:
        s = subj.group(1).strip().upper()
        rows = best_route([o for o in ctx.obs(kinds=['table_cell', 'key_value']) if o['subject'].upper() == s])
        hits = [o for o in rows if o['attribute'].upper().startswith(attrs[0][:4])]
        if hits:
            return {'question': p['q'], 'status': 'ANSWERED', 'conclusion': '; '.join('%s %s %s=%s %s (%s p%d)' % (h['issue'], h['subject'], h['attribute'], h['value_raw'], h['unit_raw'], h['sheet_id'], h['page_index'] + 1) for h in hits),
                    'findings': [F('%s=%s' % (h['attribute'], h['value_raw']), 'fact', [h]) for h in hits], 'evidence': [cite(h) for h in hits]}
        if rows:
            return abstain(p, 'row "%s" exists (%d typed cells) but has no %s value; adjacent rows are NOT borrowed' % (s, len(rows), attrs[0]), rows[:4])
        near = sorted({o['subject'].upper() for o in ctx.obs(kinds=['table_cell', 'key_value']) if o['subject'] and (s.split()[0] in o['subject'].upper())})[:6]
        return abstain(p, 'no typed row named "%s" exists in authorized evidence; values from other rows (%s) are NOT borrowed' % (s, ', '.join(near) or 'none'))
    terms = list(dict.fromkeys([t for t in p['terms'] if len(t) > 2] + [k.upper() for k in p['keywords'] if len(k) > 3]))
    if not terms: return abstain(p, 'no searchable terms')
    q = ' OR '.join('"%s"' % t.replace('"', '') for t in terms[:12])
    rows = [dict(r) for r in ctx.con.execute(
        "SELECT s.*, so.issue, so.discipline, 0 AS score FROM segment_fts JOIN segment s ON s.seg_id=segment_fts.rowid JOIN source so ON so.source_key=s.source_key "
        "WHERE segment_fts MATCH ? AND so.withdrawn=0 AND so.authorized=1 ORDER BY s.source_key, so.issue, s.page_index, s.route, s.y0, s.x0, s.text", (q,))]
    if ctx.discipline: rows = [r for r in rows if r['discipline'] == ctx.discipline]
    if ctx.issues: rows = [r for r in rows if r['issue'] in ctx.issues]
    def k(r): return sum(1 for t in terms if re.search(r'(?<![a-z0-9])' + re.escape(t.lower()) + r'(?:s|es)?(?![a-z0-9])', r['text'].lower()))
    anc = [a for a in anchors(p) if a]
    if anc:  # passages must name the equipment the question asks about
        rows = [r for r in rows if any(a in r['text'].upper() for a in anc)]
    rows.sort(key=lambda r: (-k(r), r['source_key'], r['issue'], r['page_index'], r['route'], round(r['y0'], 3), round(r['x0'], 3), r['text']))
    rows = [r for r in rows if k(r) >= max(2, min(3, len(terms) // 3))][:12]
    if not rows: return abstain(p, 'no segment matches enough of the question terms (%s)' % ', '.join(terms[:8]))
    ev = []
    for r in rows:
        pg = ctx.con.execute('SELECT * FROM page WHERE source_key=? AND page_index=?', (r['source_key'], r['page_index'])).fetchone()
        ev.append(synth_obs(r, pg, r, 'retrieved_segment', '', 'text', r['text'][:200], r['text'][:200]))
    q2 = [F('%s %s p%d (%s): "%s"' % (e['issue'], e['sheet_id'] or e['source_key'], e['page_index'] + 1, e['discipline'], e['value_raw'][:140]), 'retrieved', [e]) for e in ev]
    return {'question': p['q'], 'status': 'RETRIEVED_EVIDENCE_ONLY', 'conclusion': 'Retrieved %d candidate passages; no typed answer is asserted (diagnostic retrieval; reviewer must read the cited passages).' % len(ev),
            'findings': q2, 'evidence': [cite(e) for e in ev], 'what_disagrees': [], 'why_it_matters': '', 'unresolved_decision': '', 'next_verification': 'Human review of the cited passages.',
            'limitations': ['keyword retrieval only; answer correctness not claimed']}


HANDLERS = {'compare': compare, 'conflict': conflict, 'code_meaning': code_meaning, 'applicability': applicability, 'support_chain': support_chain,
            'orientation': orientation, 'cad_text': cad_text, 'cad_trust': cad_trust, 'model_link': model_link, 'model_diff': model_diff, 'rank': rank, 'lookup': lookup}


def scope_for(p, issue=None, discipline=None, as_of=None):
    """R16 (D01): structured and free-text constraints are intersected; any constraint that cannot be established
    (invalid/partial/absent date, conflicting cutoffs, quarantined issue) becomes a contradiction -> withhold"""
    errs = list(p.get('scope_errors', []))
    s_asof, s_err = C.validate_iso_date(as_of)
    if s_err: errs.append(s_err)
    t_asof = p.get('as_of_text')
    if s_asof and t_asof and s_asof != t_asof:
        errs.append('structured as-of %s contradicts the as-of in the question (%s)' % (s_asof, t_asof))
    eff = s_asof or t_asof
    explicit = [issue] if issue else None
    for q_ in (p.get('quarantined_request') or []) + ([issue] if issue in C.QUARANTINED_ISSUES else []):
        errs.append('%s is quarantined pending adjudication (conflicting issue metadata); it is never served' % q_)
    return E.Scope(explicit, p['issues'], eff, discipline, p['disciplines'], p['doc_dates'], errors=errs)


def run(db, question, issue=None, discipline=None, as_of=None, routes=None):
    con = sqlite3.connect(db); con.row_factory = sqlite3.Row
    p = parse(question)
    sc = scope_for(p, issue, discipline, as_of)
    E.apply(con, sc)
    ctx = Ctx(con, None, None, as_of, routes)
    if p['other_project'] or p['unknown_issue']:
        a = answer(ctx, p)
    elif sc.contradiction:
        a = withhold(p, 'scope cannot be satisfied: ' + '; '.join(sc.contradiction) + '. No fallback widening; no evidence is shown.')
    else:
        a = answer(ctx, p)
    a['filters'] = {'issue': issue, 'discipline': discipline, 'as_of': as_of, 'routes': routes}
    a['eligibility'] = sc.describe()
    a['generation'] = E.generation(con)
    a['parsed'] = {k: p[k] for k in ('intent', 'issues', 'disciplines', 'doc_dates', 'codes', 'sheets', 'rooms', 'topics', 'as_of_text', 'scope_errors', 'quarantined_request')}
    con.close()
    return a


def check_fresh(db, a):
    """R16 (D02): is a previously produced answer (or cached display) still valid against the CURRENT published
    generation? Every evidence id is re-resolved under the answer's own scope; values must still match."""
    el = a.get('eligibility') or {}
    con = sqlite3.connect(db); con.row_factory = sqlite3.Row
    try:
        now = E.generation(con)
        sc = E.Scope(el.get('explicit_issues'), el.get('parsed_issues'), el.get('as_of'), el.get('explicit_discipline'), el.get('parsed_disciplines'),
                     el.get('doc_dates'), errors=el.get('errors'))
        E.apply(con, sc)
        unresolved = []
        evid = list(a.get('evidence', [])) + [e for i in a.get('register', []) for e in i.get('evidence', [])]
        for e in evid:
            oid, sk = e.get('obs_id', ''), e.get('source_key')
            if oid.startswith('SEG-'):
                r = con.execute('SELECT text FROM segment WHERE seg_id=? AND source_key=?', (int(oid[4:]), sk)).fetchone()
                ok = r is not None
            elif oid.startswith('O-'):
                r = con.execute('SELECT value_raw, issue FROM observation WHERE obs_id=?', (oid,)).fetchall()
                ok = bool(r) and (e.get('value_raw') is None or e['value_raw'] in {x[0] for x in r}) and (e.get('issue') is None or e['issue'] in {x[1] for x in r})
            else:
                ok = con.execute('SELECT 1 FROM source WHERE source_key=?', (sk,)).fetchone() is not None
            if not ok:
                unresolved.append({'obs_id': oid, 'source_key': sk})
        then = a.get('generation')
        return {'stale': bool(unresolved) or then != now, 'generation_then': then, 'generation_now': now, 'unresolved': unresolved,
                'action': 'REISSUE' if (unresolved or then != now) else 'CURRENT'}
    finally:
        con.close()


def resolve_citations(db, a):
    """citation resolution under the SAME eligibility rule as the answer: every cited id must be visible through the
    answer's scope (active membership, authorized, not withdrawn, complete job) and, for observations, its returned
    value must equal the stored value. Returns (unresolved, value_mismatch, uncited_substantive)."""
    el = a.get('eligibility') or {}
    con = sqlite3.connect(db); con.row_factory = sqlite3.Row
    sc = E.Scope(el.get('explicit_issues'), el.get('parsed_issues'), el.get('as_of'), el.get('explicit_discipline'), el.get('parsed_disciplines'),
                 el.get('doc_dates'), errors=el.get('errors'))
    E.apply(con, sc)
    bad, mism = [], []
    evid = {e['obs_id']: e for e in a.get('evidence', [])}
    for i in a.get('register', []):
        for e in i.get('evidence', []): evid.setdefault(e['obs_id'], e)
    cites = [c for f in a.get('findings', []) for c in f.get('citations', [])]
    for c in cites:
        if c.startswith('O-'):
            r = con.execute('SELECT value_raw, issue FROM observation WHERE obs_id=?', (c,)).fetchall()
            if not r: bad.append(c); continue
            e = evid.get(c)
            if e and e.get('value_raw') is not None and e['value_raw'] not in {x[0] for x in r}: mism.append(c)
            if e and e.get('issue') not in {x[1] for x in r}: mism.append(c)
        elif c.startswith('SEG-'):
            r = con.execute('SELECT s.text, so.issue FROM segment s JOIN source so USING(source_key) WHERE seg_id=?', (int(c[4:]),)).fetchall()
            if not r: bad.append(c); continue
            e = evid.get(c)
            if e and e.get('issue') not in {x[1] for x in r}: mism.append(c)
        elif c.startswith(('CAD-', 'CADQ-', 'MDL-')):
            parts = c.split('-')
            sk = parts[1]
            r = con.execute('SELECT issue FROM source WHERE source_key=?', (sk,)).fetchall()
            if not r: bad.append(c); continue
            if c.startswith('CAD-') and not con.execute('SELECT 1 FROM cad_entity WHERE source_key=? AND handle=?', (sk, '-'.join(parts[2:]))).fetchone(): bad.append(c)
            if c.startswith('MDL-') and parts[2] not in ('SET', 'UNLEVELLED') and not con.execute('SELECT 1 FROM model_element WHERE source_key=? AND element_id=?', (sk, '-'.join(parts[2:]))).fetchone(): bad.append(c)
            e = evid.get(c)
            if e and e.get('issue') not in {x[0] for x in r}: mism.append(c)
        else:
            bad.append(c)
    subst = [f for f in a.get('findings', []) if f['type'] not in ('gap', 'method', 'rejected_spatial', 'unsupported', 'scale') and not f.get('citations')]
    # every evidence row must lie inside the answer's eligible issue/discipline set
    out_scope = [e['obs_id'] for e in evid.values() if (sc.issues and e.get('issue') not in sc.issues)]
    con.close()
    return bad, mism, subst, out_scope


def main(argv=None):
    ap = argparse.ArgumentParser(); ap.add_argument('--db', required=True); ap.add_argument('question')
    ap.add_argument('--issue'); ap.add_argument('--discipline'); ap.add_argument('--as-of'); ap.add_argument('--json', action='store_true')
    a = ap.parse_args(argv)
    r = run(a.db, a.question, a.issue, a.discipline, a.as_of)
    if a.json:
        print(json.dumps(r, indent=1, default=str)); return
    print('[%s] %s\n%s' % (r['status'], r['question'], r['conclusion']))
    for f in r.get('findings', [])[:20]:
        print(' -', f['statement'], ('  cites:' + ','.join(f['citations'][:3])) if f['citations'] else '')
    for k in ('what_disagrees', 'why_it_matters', 'unresolved_decision', 'next_verification'):
        if r.get(k): print('%s: %s' % (k, r[k]))


if __name__ == '__main__':
    main()
