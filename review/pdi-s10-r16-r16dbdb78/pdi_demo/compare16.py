"""R16 (D04) comparison integrity: canonical effective records of a store, compared as MULTISETS.

- observation.seg_ids is parsed as JSON (a list of integers). Anything else is MALFORMED.
- every link is resolved to the linked segment's identity (source, page, route, text, rounded box, conf, raw_ref), so a
  valid renumbering (different seg_id integers, same segments) compares equal while a changed first/middle/last link,
  a link to another source or page, a missing/duplicated/reordered link all change the record.
- link order and multiplicity are preserved (tuples, not sets); every table is compared as a Counter, so a duplicated
  record (multiplicity-only change) is a difference.
- a link that does not resolve (DANGLING), resolves to a segment of a different source (CROSS_SOURCE) or is MALFORMED
  is an integrity error. Errors are reported by diff() even when both builds contain the same error: identical broken
  data is never reported as equal.
"""
import json, sqlite3
from collections import Counter

from . import eligibility as E

R = 3


def _r(v):
    return round(v, R) if isinstance(v, float) else v


def parse_links(s):
    """(list_of_int | None, error | None)"""
    if s is None or s == '':
        return [], None
    try:
        v = json.loads(s)
    except (ValueError, TypeError):
        return None, 'MALFORMED'
    if not isinstance(v, list) or not all(isinstance(x, int) and not isinstance(x, bool) for x in v):
        return None, 'MALFORMED'
    return v, None


def effective(db):
    con = sqlite3.connect(db); con.row_factory = sqlite3.Row
    try:
        E.apply(con, E.Scope())
        seg = {}
        for r in con.execute('SELECT * FROM main.segment'):
            seg[r['seg_id']] = (r['source_key'], r['page_index'], r['route'], r['text'], _r(r['x0']), _r(r['y0']), _r(r['x1']), _r(r['y1']), _r(r['conf']), r['raw_ref'])
        out = {}; errors = []
        out['source'] = [tuple(r) for r in con.execute('SELECT source_key, sha256, size, project, issue, discipline, modality, doc_label, authorized, withdrawn FROM source')]
        out['membership'] = [tuple(r) for r in con.execute('SELECT * FROM temp.elig_m')]
        oc = [c for c in E._cols(con, 'observation') if c not in ('built_seq', 'seg_ids')]
        obs = []
        for r in con.execute('SELECT * FROM observation'):
            L, err = parse_links(r['seg_ids'])
            if err:
                errors.append((err, r['obs_id'])); links = ('MALFORMED', r['seg_ids'])
            else:
                links = []
                for x in L:
                    s = seg.get(x)
                    if s is None:
                        errors.append(('DANGLING', r['obs_id'], x)); links.append(('DANGLING', x))
                    else:
                        if s[0] != r['source_key']:
                            errors.append(('CROSS_SOURCE', r['obs_id'], x))
                        links.append(s)
                links = tuple(links)
            obs.append(tuple(_r(r[c]) for c in oc) + (links,))
        out['observation'] = obs
        out['segment'] = [v for v in (seg[k] for k in seg) if True]
        # only segments of visible sources count as effective records
        vis = {r[0] for r in con.execute('SELECT DISTINCT source_key FROM temp.elig_m')}
        out['segment'] = [v for v in out['segment'] if v[0] in vis]
        out['page'] = [tuple(_r(v) for v in r) for r in con.execute('SELECT * FROM page')]
        for t in ('model_element', 'cad_entity', 'cad_layer', 'cad_block'):
            out[t] = [tuple(_r(v) for v in r) for r in con.execute('SELECT * FROM %s' % t)]
        out['coverage'] = [tuple(r) for r in con.execute("SELECT c.* FROM main.coverage c JOIN main.source s USING(source_key) WHERE coalesce(s.status_reason,'')!='removed from pins'")]
        out['relation'] = [tuple(r)[1:] for r in con.execute("SELECT * FROM main.relation WHERE status='current'")]
        # integrity covers EVERY stored observation, visible or not: a dangling or malformed link anywhere is a defect
        vis_obs = {e[1] for e in errors}
        for r in con.execute('SELECT obs_id, source_key, seg_ids FROM main.observation'):
            if r['obs_id'] in vis_obs:
                continue
            L, err = parse_links(r['seg_ids'])
            if err:
                errors.append((err + '_STORED', r['obs_id']))
                continue
            for x in L:
                s_ = seg.get(x)
                if s_ is None:
                    errors.append(('DANGLING_STORED', r['obs_id'], x))
                elif s_[0] != r['source_key']:
                    errors.append(('CROSS_SOURCE_STORED', r['obs_id'], x))
        out['_integrity_errors'] = sorted(set(errors), key=repr)
        return out
    finally:
        con.close()


def diff(a, b):
    d = {}
    ea, eb = a.get('_integrity_errors') or [], b.get('_integrity_errors') or []
    if ea or eb:
        d['_integrity'] = {'first': len(ea), 'second': len(eb), 'sample_first': [repr(x) for x in ea[:3]], 'sample_second': [repr(x) for x in eb[:3]],
                           'note': 'malformed, dangling or cross-source links are rejected even when both builds share them'}
    for t in sorted((set(a) | set(b)) - {'_integrity_errors'}):
        x, y = a.get(t), b.get(t)
        if isinstance(x, list) or isinstance(y, list):
            cx, cy = Counter(map(repr, x or [])), Counter(map(repr, y or []))
            if cx != cy:
                ox, oy = cx - cy, cy - cx
                d[t] = {'only_first': sum(ox.values()), 'only_second': sum(oy.values()), 'sample_first': sorted(ox)[:2], 'sample_second': sorted(oy)[:2]}
        elif x != y:
            d[t] = {'first': x, 'second': y}
    return d
