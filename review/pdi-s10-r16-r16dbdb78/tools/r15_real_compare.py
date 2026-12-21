"""R15 real-corpus clean vs incremental comparison after each tested transition (private stores on the Mac).
Writes content-free JSON: per-table record counts and full-diff counts, answer-payload diffs, affected/unaffected counts,
before/after membership sets for affected sources (opaque keys), build_log processed/skipped and stale-exposure checks."""
import argparse, collections, json, sqlite3, sys
from pdi_demo import tests_r15 as T, tests as OT, query as Q

RES = []


def check(tid, ok, detail):
    RES.append({'test': tid, 'group': 'real_rebuild', 'kind': 'REAL', 'pass': bool(ok), 'detail': str(detail)[:900]})
    print(('PASS ' if ok else 'FAIL ') + tid + ' :: ' + str(detail)[:200])


def mem(db):
    c = sqlite3.connect(db); out = collections.defaultdict(set)
    for sk, i in c.execute('SELECT source_key, issue FROM membership WHERE active=1'): out[sk].add(i)
    return out


def ends(db):
    c = sqlite3.connect(db)
    return [r[0] for r in c.execute("SELECT detail FROM build_log WHERE action IN ('end','INTERRUPTED') ORDER BY seq")]


def per_source(e):
    """index effective records by source key for unaffected-source identity checks"""
    by = collections.defaultdict(list)
    for t, rows in e.items():
        for r in rows:
            sk = r[2] if t == 'observation' else (r[1] if t == 'coverage' else r[0])
            if t == 'relation': continue
            by[sk].append((t, repr(r)))
    return {k: sorted(v) for k, v in by.items()}


def compare(name, inc, clean, qs, rec):
    ea, eb = T.eff(inc), T.eff(clean)
    d = T.diff(ea, eb)
    aa, ab = T.answers(inc, qs), T.answers(clean, qs)
    da = T.diff(aa, ab)
    rec[name] = {'tables': {t: len(v) for t, v in ea.items()}, 'record_diff': d, 'answer_diffs': len(da), 'answers_compared': len(aa)}
    check(name, not d and not da, 'effective records=%d across %d tables; record diffs=%d; answers compared=%d, diffs=%d' % (sum(len(v) for v in ea.values()), len(ea), len(d), len(aa), len(da)))
    return ea


def main(argv=None):
    ap = argparse.ArgumentParser(); ap.add_argument('--dbdir', required=True); ap.add_argument('--out', required=True); ap.add_argument('--cf', required=True)
    a = ap.parse_args(argv); D = a.dbdir; rec = {}
    qs = [{'q': q} for q in list(OT.BUSINESS.values()) + list(OT.UNSEEN.values())] + [
        {'q': 'What water heater capacities are scheduled?', 'as_of': '2026-06-01'}, {'q': 'What water heater capacities are scheduled?', 'issue': 'ISS-90CD'},
        {'q': 'What changed between two model issues?', 'as_of': '2026-10-05'}, {'q': 'What changed in the fire pump criteria between the 50% and 70% packages?', 'as_of': '2026-08-24'},
        {'q': 'What changed in the fire pump criteria between the 50% and 70% packages?', 'issue': 'ISS-70CD'}]
    cf = open(a.cf).read().strip()
    C1 = D + '/C1_clean.sqlite'
    # 1 real parser/config identity change
    e = ends(D + '/I0_parser.sqlite')
    check('REAL-parser-change-reprocesses-all', e[-1].startswith('processed=110 '), 'pre-fix candidate store brought current: %s' % e[-1])
    compare('REAL-parser-change-equals-clean', D + '/I0_parser.sqlite', C1, qs, rec)
    # 2 membership transition from the R14-shaped seed (first alias only) to all aliases, with interruption
    seed, mid, after = mem(D + '/I1_seed_snapshot.sqlite'), mem(D + '/I1_mid_snapshot.sqlite'), mem(D + '/I1_after_membership.sqlite')
    aff = sorted(sk for sk in set(seed) | set(after) if seed.get(sk) != after.get(sk))
    e = ends(D + '/I1_after_membership.sqlite')
    rec['membership_transition'] = {'affected_sources': len(aff), 'unaffected_sources': len(set(seed) | set(after)) - len(aff),
                                    'before': {sk: sorted(seed.get(sk, [])) for sk in aff}, 'after': {sk: sorted(after.get(sk, [])) for sk in aff}, 'build_log_ends': e}
    check('REAL-membership-transition-scope', len(aff) >= 1, 'affected=%d unaffected=%d; before/after=%s' % (len(aff), rec['membership_transition']['unaffected_sources'], {k: (sorted(seed.get(k, [])), sorted(after.get(k, []))) for k in aff}))
    check('REAL-interrupted-then-resumed', any('stop-after 1' in x for x in e) and e[-1].startswith('processed=%d ' % (len(aff) - 1)), 'build_log: %s' % e[-3:])
    # stale exposure mid-build: a pending (incomplete) source must be invisible, the processed one visible
    con = sqlite3.connect(D + '/I1_mid_snapshot.sqlite')
    pend = [r[0] for r in con.execute('SELECT source_key FROM source_state WHERE complete=0')]
    from pdi_demo import eligibility as E
    con.row_factory = sqlite3.Row; E.apply(con, E.Scope())
    vis = {r[0] for r in con.execute('SELECT DISTINCT source_key FROM source')}
    check('REAL-mid-build-no-stale-exposure', pend and not (set(pend) & vis), 'pending jobs=%d, visible among them=%d (eligible sources=%d)' % (len(pend), len(set(pend) & vis), len(vis)))
    ea = compare('REAL-membership-incremental-equals-clean', D + '/I1_after_membership.sqlite', C1, qs, rec)
    # unaffected sources identical before vs after (seed vs after) except affected ones
    ps, pa = per_source(T.eff(D + '/I1_seed_snapshot.sqlite')), per_source(ea)
    changed_unaff = [sk for sk in set(ps) | set(pa) if sk not in aff and ps.get(sk) != pa.get(sk)]
    check('REAL-unaffected-sources-unchanged', not changed_unaff, 'unaffected sources with any record change=%d of %d' % (len(changed_unaff), len(set(ps) | set(pa)) - len(aff)))
    # 3 repeated no-op
    e = ends(D + '/I1_after_cf70.sqlite')
    noop = [x for x in e if x.startswith('processed=0 ')]
    check('REAL-repeated-noop', len(noop) >= 1, 'no-op incremental end lines: %s' % noop)
    # 4 counterfactual F05 on real bytes
    m = mem(D + '/I1_after_cf70.sqlite'); c2 = sqlite3.connect(D + '/I1_after_cf70.sqlite')
    hist = c2.execute('SELECT issue FROM membership WHERE source_key=? AND active=0', (cf,)).fetchall()
    check('REAL-F05-counterfactual-active-70', m.get(cf) == {'ISS-70CD'} and ('ISS-50CD',) in hist, 'COUNTERFACTUAL overlay: active=%s; superseded history=%s; build=%s' % (sorted(m.get(cf, [])), hist, e[-1]))
    r50 = Q.run(D + '/I1_after_cf70.sqlite', 'What changed in the fire pump criteria between the 50% and 70% packages?', issue='ISS-50CD')
    check('REAL-F05-no-stale-50', cf not in {x['source_key'] for x in r50['evidence']}, 'overlay source absent from 50%%-scoped evidence')
    compare('REAL-F05-incremental-equals-clean-overlay', D + '/I1_after_cf70.sqlite', D + '/C2_clean_cf70.sqlite', qs, rec)
    compare('REAL-F05-revert-equals-clean', D + '/I1_inc.sqlite', C1, qs, rec)
    json.dump({'checks': RES, 'records': rec}, open(a.out, 'w'), indent=1, default=str)
    print('TOTAL %d pass %d fail %d' % (len(RES), sum(r['pass'] for r in RES), sum(not r['pass'] for r in RES)))


if __name__ == '__main__':
    main()
