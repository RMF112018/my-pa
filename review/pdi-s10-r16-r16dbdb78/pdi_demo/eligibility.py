"""R15 single eligibility rule. Applied once per query connection BEFORE any handler reads the store.

A row is eligible iff its source is in project P250357, authorized, not withdrawn, its build job is complete for its
current effective inputs, and it has an ACTIVE membership whose issue is in ALLOWED_ISSUES and whose discipline is in
ALLOWED_DISCIPLINES, where

  ALLOWED_ISSUES      = known issues  ∩ explicit --issue (if given) ∩ issues named in the question (if any)
                        ∩ {i : date(i) <= as_of} (if --as-of given; inclusive; an issue with no known date is excluded)
  ALLOWED_DISCIPLINES = all ∩ explicit --discipline (if given) ∩ disciplines named as a document scope in the question

Enforcement: TEMP views named like the base tables (source, observation, segment, page, model_element, cad_entity,
cad_layer, cad_block, coverage) shadow them for this connection, so every handler - retrieval, ranking, typed lookup,
joins, comparisons, aggregation, display and citation resolution - sees only eligible rows, labelled with the matching
membership issue/discipline. Nothing widens the scope: contradictory or empty constraints withhold the answer."""
from . import common as C

SHADOW = ('source', 'observation', 'segment', 'page', 'model_element', 'cad_entity', 'cad_layer', 'cad_block', 'coverage')


class Scope:
    def __init__(self, explicit_issues=None, parsed_issues=None, as_of=None, explicit_discipline=None, parsed_disciplines=None, doc_dates=None, errors=None):
        self.explicit_issues = list(explicit_issues or []); self.parsed_issues = list(parsed_issues or [])
        self.as_of = as_of; self.explicit_discipline = explicit_discipline; self.parsed_disciplines = list(parsed_disciplines or [])
        self.doc_dates = list(doc_dates or [])
        self.errors = list(errors or [])
        # R16 (D01): quarantined issues (ISS-UNRESOLVED) are never eligible, with or without filters
        known = [i[0] for i in C.ISSUES if i[0] not in C.QUARANTINED_ISSUES]
        allowed = set(known); self.excluded = {}
        if self.explicit_issues:
            for i in allowed - set(self.explicit_issues): self.excluded.setdefault(i, 'not the explicit issue')
            allowed &= set(self.explicit_issues)
        if self.parsed_issues:
            for i in allowed - set(self.parsed_issues): self.excluded.setdefault(i, 'not named in the question')
            allowed &= set(self.parsed_issues)
        named = set(self.explicit_issues) | set(self.parsed_issues)
        if as_of:
            for i in sorted(named):
                d = C.ISSUE_DATE.get(i)
                if d is None or d > as_of:
                    self.errors.append('requested issue %s is not issued on or before the as-of cutoff %s (conflicting endpoints)' % (i, as_of))
            for i in list(allowed):
                d = C.ISSUE_DATE.get(i)
                if d is None:
                    allowed.discard(i); self.excluded.setdefault(i, 'issue date unknown (fail closed under --as-of)')
                elif d > as_of:
                    allowed.discard(i); self.excluded.setdefault(i, 'issued %s, after as-of %s' % (d, as_of))
        self.issues = sorted(allowed, key=lambda i: C.ISSUE_ORDER.get(i, 0))
        disc = None
        if explicit_discipline: disc = {explicit_discipline}
        if self.parsed_disciplines: disc = (disc & set(self.parsed_disciplines)) if disc is not None else set(self.parsed_disciplines)
        self.disciplines = None if disc is None else sorted(disc)
        self.contradiction = list(self.errors)
        if self.explicit_issues and self.parsed_issues and not set(self.explicit_issues) & set(self.parsed_issues):
            self.contradiction.append('explicit issue %s contradicts the issue named in the question %s' % (self.explicit_issues, self.parsed_issues))
        if explicit_discipline and self.parsed_disciplines and explicit_discipline not in self.parsed_disciplines:
            self.contradiction.append('explicit discipline %s contradicts the discipline named in the question %s' % (explicit_discipline, self.parsed_disciplines))
        if not self.issues:
            self.contradiction.append('no issue satisfies all constraints (%s)' % '; '.join('%s: %s' % kv for kv in sorted(self.excluded.items())))
        if self.disciplines is not None and not self.disciplines:
            self.contradiction.append('no discipline satisfies all constraints')
        if self.doc_dates:
            self.contradiction.append('the question requires document date(s) %s; document dates are not recorded metadata for any authorized source, so the constraint cannot be verified (fail closed)' % ', '.join(self.doc_dates))

    def describe(self):
        return {'issues': self.issues, 'disciplines': self.disciplines or 'all', 'as_of': self.as_of, 'excluded_issues': self.excluded,
                'doc_dates': self.doc_dates, 'errors': self.errors,
                'explicit_issues': self.explicit_issues, 'parsed_issues': self.parsed_issues, 'explicit_discipline': self.explicit_discipline,
                'parsed_disciplines': self.parsed_disciplines, 'contradiction': self.contradiction}


def _cols(con, t):
    return [r[1] for r in con.execute('PRAGMA main.table_info(%s)' % t)]


def apply(con, scope):
    """create the temp shadow views on this connection; returns the number of eligible (source, membership) pairs"""
    for t in SHADOW + ('elig',):
        con.execute('DROP VIEW IF EXISTS temp.%s' % t)
    con.execute('DROP TABLE IF EXISTS temp.elig_m')
    con.execute('CREATE TEMP TABLE elig_m(source_key TEXT, issue TEXT, discipline TEXT, doc_label TEXT)')
    legacy = con.execute('SELECT count(*) FROM main.membership').fetchone()[0] == 0
    scope.legacy_store = legacy
    if legacy:
        # store written without R15 membership/job-state records (e.g. the R14 schema or QA probe stores): the recorded
        # source.issue/discipline is the single membership; the same issue/discipline/date/access rule still applies
        col = 's'
        q = ("INSERT INTO temp.elig_m SELECT s.source_key, s.issue, s.discipline, s.doc_label FROM main.source s "
             "WHERE s.project=? AND s.authorized=1 AND s.withdrawn=0")
    else:
        col = 'm'
        q = ("INSERT INTO temp.elig_m SELECT m.source_key, m.issue, m.discipline, m.doc_label FROM main.membership m "
             "JOIN main.source s ON s.source_key=m.source_key JOIN main.source_state st ON st.source_key=m.source_key "
             "WHERE m.active=1 AND s.project=? AND s.authorized=1 AND s.withdrawn=0 AND st.complete=1")
    ps = [C.PROJECT]
    q += (' AND %s.issue IN (%s)' % (col, ','.join('?' * len(scope.issues)))) if scope.issues else ' AND 0'
    ps += scope.issues
    if scope.disciplines is not None:
        q += (' AND %s.discipline IN (%s)' % (col, ','.join('?' * len(scope.disciplines)))) if scope.disciplines else ' AND 0'
        ps += scope.disciplines
    if scope.contradiction:
        q += ' AND 0'
    con.execute(q, ps)
    over = {'issue': 'e.issue', 'discipline': 'e.discipline', 'doc_label': 'e.doc_label'}
    for t in SHADOW:
        cols = _cols(con, t)
        sel = ', '.join('%s AS %s' % (over[c], c) if c in over and t in ('source', 'observation', 'model_element') else 'x.%s' % c for c in cols)
        where = " WHERE x.status='current'" if t == 'observation' else ''
        if t in ('source', 'observation', 'model_element'):
            con.execute('CREATE TEMP VIEW %s AS SELECT %s FROM main.%s x JOIN temp.elig_m e ON e.source_key=x.source_key%s' % (t, sel, t, where))
        else:
            con.execute('CREATE TEMP VIEW %s AS SELECT %s FROM main.%s x WHERE x.source_key IN (SELECT source_key FROM temp.elig_m)' % (t, sel, t))
    return con.execute('SELECT count(*) FROM temp.elig_m').fetchone()[0]


def visible_sources(con):
    """R16 (D02): source keys eligible under the unconstrained rule, computed without creating views on con"""
    if con.execute('SELECT count(*) FROM main.membership').fetchone()[0] == 0:
        q = "SELECT source_key FROM main.source WHERE project=? AND authorized=1 AND withdrawn=0"
    else:
        q = ("SELECT DISTINCT m.source_key FROM main.membership m JOIN main.source s ON s.source_key=m.source_key "
             "JOIN main.source_state st ON st.source_key=m.source_key WHERE m.active=1 AND s.project=? AND s.authorized=1 "
             "AND s.withdrawn=0 AND st.complete=1 AND m.issue NOT IN (%s)" % ','.join("'%s'" % i for i in sorted(C.QUARANTINED_ISSUES)))
    return {r[0] for r in con.execute(q, (C.PROJECT,))}


def generation(con):
    r = con.execute("SELECT v FROM main.meta WHERE k='generation'").fetchone()
    return int(r[0]) if r else 0
