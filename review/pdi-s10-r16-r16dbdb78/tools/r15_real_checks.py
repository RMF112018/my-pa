"""R15 real-corpus checks (private store on the Mac). Expected eligible sets are derived INDEPENDENTLY from the pinned
issue records (authorized pin paths) with rules written here, not from candidate output; witnesses are verified by
direct SQL on the base tables. Writes a content-free JSON receipt (opaque source keys, counts, statuses only).
  python r15_real_checks.py --db cand_clean.sqlite --pins PINS_R15.csv --out R15_REAL_CHECKS.json"""
import argparse, collections, csv, json, re, sqlite3, sys
from pdi_demo import query as Q

RES = []
DATES = {'ISS-50CD': '2026-05-01', 'ISS-70CD': '2026-08-24', 'ISS-FENCE-0820': '2026-08-20', 'ISS-90CD': '2026-10-05', 'ISS-90CD-CONSUMED': '2026-12-01'}


def check(tid, group, ok, detail, kind='REAL'):
    RES.append({'test': tid, 'group': group, 'kind': kind, 'pass': bool(ok), 'detail': str(detail)[:700]})
    print(('PASS ' if ok else 'FAIL ') + tid + ' :: ' + str(detail)[:170])


def indep_issue(path):
    """independent reading of the issue stated by an authorized pin path (folder/file tokens)"""
    p = path.replace('\\', '/')
    if re.search(r'Consumed_selected', p): return 'ISS-90CD-CONSUMED'
    if re.search(r'Construction Fence_Draft', p): return 'ISS-FENCE-0820'
    toks = {(m.group(1) or m.group(2)) for m in re.finditer(r'(?<!\d)(50|70|90)\s*%\s*CDs?\b|(?<!\d)(70|90)CD\b', p)}
    if len(toks) > 1: return 'ISS-UNRESOLVED'  # frozen fail-closed rule: contradictory issue metadata is never resolved
    if toks: return 'ISS-%sCD' % toks.pop()
    if re.search(r'Permit Set', p) and re.search(r'/50', p): return 'ISS-50CD'
    return None


def indep_disc(path):
    b = path.upper()
    for d, toks in (('PLUMB', ('PLUMBING',)), ('ELEC', ('ELECTRICAL',)), ('STRUCT', ('STRUCTUR',)), ('FP', ('FIRE PROTECTION', 'FIRE_PROTECTION'))):
        if any(t in b for t in toks): return d
    return None


def expected(pins):
    by = collections.defaultdict(set)
    for r in csv.DictReader(open(pins)):
        by['S' + r['sha256'][:10]].add((indep_issue(r['path']), indep_disc(r['path']), r['path'].rsplit('.', 1)[-1].upper()))
    out = {}
    for sk, ms in by.items():
        stated = {m for m in ms if m[0]}
        out[sk] = stated or {(None, d, x) for _, d, x in ms}
    return out


def ev_keys(a):
    return {(e['issue'], e['source_key']) for e in a.get('evidence', [])}


def main(argv=None):
    ap = argparse.ArgumentParser(); ap.add_argument('--db', required=True); ap.add_argument('--pins', required=True); ap.add_argument('--out', required=True)
    a = ap.parse_args(argv)
    db = a.db; exp = expected(a.pins)
    con = sqlite3.connect(db)
    # 0. membership records vs independent reading of the issue records
    mem = collections.defaultdict(set)
    for sk, iss in con.execute('SELECT source_key, issue FROM membership WHERE active=1'): mem[sk].add(iss)
    disagree = [sk for sk, ms in exp.items() if {m[0] or 'ISS-OTHER' for m in ms} != mem.get(sk, set())]
    multi = {sk: sorted(v) for sk, v in mem.items() if len(v) > 1}
    check('R-MEM-membership-vs-issue-records', 'memberships', not disagree and len(exp) == 110,
          '110 sources; store memberships equal the independent reading for %d; disagreements=%s; multi-membership sources=%d' % (len(exp) - len(disagree), disagree, len(multi)))
    # R-F01 natural-language 90% plumbing
    E90P = {sk for sk, ms in exp.items() if any(m[0] == 'ISS-90CD' and m[1] == 'PLUMB' for m in ms)}
    wit = {r[0] for r in con.execute("SELECT DISTINCT source_key FROM segment WHERE upper(text) LIKE '%WATER HEATER%'") if r[0] in E90P}
    U04 = 'What water heater capacities are scheduled in the 90% plumbing set?'
    r1 = Q.run(db, U04); k1 = ev_keys(r1)
    out1 = sorted(sk for i, sk in k1 if i != 'ISS-90CD' or sk not in E90P)
    check('R-F01a-nl-scope', 'F01', not out1 and k1, 'expected eligible sources=%d; returned=%d rows from %d sources; out-of-scope=%s' % (len(E90P), len(r1['evidence']), len({s for _, s in k1}), out1))
    check('R-F01a-real-positive', 'F01', bool(wit) and bool({s for _, s in k1} & wit), 'independent witnesses (WATER HEATER text in expected sources)=%d; returned include a witness: %s' % (len(wit), bool({s for _, s in k1} & wit)))
    r1b = Q.run(db, 'What water heater capacities are scheduled?', issue='ISS-90CD')
    k1b = ev_keys(r1b)
    check('R-F01b-explicit-90-positive-retained', 'F01', k1b and all(i == 'ISS-90CD' for i, _ in k1b) and ({s for _, s in k1b} & wit),
          'explicit issue: %d rows all 90%%=%s, witness retained=%s' % (len(r1b['evidence']), all(i == 'ISS-90CD' for i, _ in k1b), bool({s for _, s in k1b} & wit)))
    # R-F02 as-of
    r2 = Q.run(db, 'What water heater capacities are scheduled?', as_of='2026-06-01'); k2 = ev_keys(r2)
    E50 = {sk for sk, ms in exp.items() if any(m[0] == 'ISS-50CD' for m in ms)}
    check('R-F02a-asof-only-50', 'F02', all(i == 'ISS-50CD' and s in E50 for i, s in k2),
          '%s; %d rows; all within the %d independently expected 50%% sources: %s%s' % (r2['status'], len(r2['evidence']), len(E50), all(i == 'ISS-50CD' and s in E50 for i, s in k2), '' if k2 else ' (no 50% water-heater witness: UNAVAILABLE positive, safe abstention)'))
    w50 = {r[0] for r in con.execute("SELECT DISTINCT source_key FROM segment WHERE upper(text) LIKE '%WATER HEATER%'") if r[0] in E50}
    check('R-F02a-positive-availability', 'F02', (bool(k2) == bool(w50)) or (not w50), 'independent 50%% water-heater witnesses=%d; returned=%d (if 0 witnesses, positive control UNAVAILABLE and no credit)' % (len(w50), len(k2)))
    r2b = Q.run(db, U04, as_of='2026-06-01')
    check('R-F02b-90-asof-withheld', 'F02', r2b['status'] == 'ABSTAIN' and not r2b['evidence'] and not r2b['findings'], r2b['conclusion'][:180])
    # positive control text with a real 50% witness: the fire pump comparison scoped by as-of 2026-08-24 must use only 50/70
    r2c = Q.run(db, 'What changed in the fire pump criteria between the 50% and 70% packages?', as_of='2026-08-24')
    r2d = Q.run(db, 'What changed in the fire pump criteria between the 50% and 70% packages?', as_of='2026-08-23')
    check('R-F02c-inclusive-boundary-real', 'F02', {i for i, _ in ev_keys(r2c)} == {'ISS-50CD', 'ISS-70CD'} and r2d['status'] == 'ABSTAIN' and not any(i == 'ISS-70CD' for i, _ in ev_keys(r2d)),
          'as_of 2026-08-24 (70%% issue date) -> %s %s; 2026-08-23 -> %s %s' % (r2c['status'], sorted({i for i, _ in ev_keys(r2c)}), r2d['status'], r2d['conclusion'][:90]))
    # R-F03 / R-F04 model comparisons (real models exist for ISS-70CD and ISS-90CD)
    MQ = 'What changed between two model issues?'
    r3 = Q.run(db, MQ, as_of='2026-06-01')
    check('R-F03-model-asof-withheld', 'F03', r3['status'] == 'ABSTAIN' and not r3['evidence'] and 'pair' not in r3, r3['conclusion'][:160])
    r4 = Q.run(db, MQ, issue='ISS-70CD')
    check('R-F04a-model-70-withheld', 'F04', r4['status'] == 'ABSTAIN' and not r4['evidence'] and 'pair' not in r4, r4['conclusion'][:160])
    r4b = Q.run(db, MQ)
    bad, mism, subst, oos = Q.resolve_citations(db, r4b)
    check('R-F04b-valid-pair-control', 'F04', r4b.get('pair') == ['ISS-70CD', 'ISS-90CD'] and not bad and not mism and not subst and not oos,
          'pair=%s; unresolved=%d mismatch=%d uncited=%d out_of_scope=%d; %s' % (r4b.get('pair'), len(bad), len(mism), len(subst), len(oos), r4b['conclusion'][:120]))
    r4c = Q.run(db, MQ, as_of='2026-10-05'); r4d = Q.run(db, MQ, as_of='2026-10-04')
    check('R-F04c-boundary-real', 'F04', r4c.get('pair') == ['ISS-70CD', 'ISS-90CD'] and r4d['status'] == 'ABSTAIN' and not r4d['evidence'],
          'as_of 2026-10-05 pair=%s; 2026-10-04 -> %s' % (r4c.get('pair'), r4d['conclusion'][:100]))
    r4e = Q.run(db, 'What changed between the 90% and 70% model issues?')
    check('R-F04d-reversed-real', 'F04', r4e.get('pair') == ['ISS-70CD', 'ISS-90CD'] and 'reversed' in r4e['conclusion'], r4e['conclusion'][:150])
    r4f = Q.run(db, 'What changed between the 50% and 90% model issues?')
    check('R-F04e-ineligible-endpoint-real', 'F04', r4f['status'] == 'ABSTAIN' and not r4f['evidence'], r4f['conclusion'][:150])
    rec = {'checks': RES, 'counts': {'expected_90_plumb_sources': len(E90P), 'water_heater_witness_sources_90_plumb': len(wit), 'expected_50_sources': len(E50),
                                     'water_heater_witness_sources_50': len(w50), 'multi_membership_sources': len(multi)}}
    json.dump(rec, open(a.out, 'w'), indent=1)
    print('TOTAL %d pass %d fail %d' % (len(RES), sum(r['pass'] for r in RES), sum(not r['pass'] for r in RES)))


if __name__ == '__main__':
    main()
