"""R15: rebuild the full alias (membership) set per authorized hash from the R08-R11 pin files (R14 kept only the first-sorted
path). Writes a private memberships CSV (paths stay on the Mac) and prints a content-free summary."""
import csv, glob, sys, collections
sys.path.insert(0, sys.argv[3])
from pdi_demo import common as C
REQ, OUT = sys.argv[1], sys.argv[2]
F = glob.glob(REQ + '/SDCR/30-Features/Project Document Intelligence/HANDOFFS/STEP_10')[0]
def one(p): return glob.glob(F + '/' + p)[0]
m = collections.defaultdict(set)
for x in csv.DictReader(open(one('PDI-S10-LOCALCODE-R08/RUNS/*/OUTPUTS/SOURCE_PINS.csv'))):
    if x['pin_class'] == 'source': m[x['sha256'].lower()].add((x['path_or_locator'], 'R08'))
for x in csv.DictReader(open(one('PDI-S10-LOCALCODE-R09/RUNS/*/OUTPUTS/SOURCE_PINS.csv'))): m[x['sha256_obs1_1319Z'].lower()].add((x['nas_path'], 'R09'))
for x in csv.DictReader(open(one('PDI-S10-LOCALCODE-R10/RUNS/*/OUTPUTS/SOURCE_PINS.csv'))): m[x['nas_sha_obsA'].lower()].add((x['rel'], 'R10'))
for x in csv.DictReader(open(one('PDI-S10-LOCALCODE-R11/RUNS/*/OUTPUTS/SOURCES/R11_SOURCE_OBSERVATIONS.csv'))): m[x['sha256'].lower()].add((x['path_rel'], 'R11'))
excl = {x['sha256'].lower() for x in csv.DictReader(open(one('PDI-S10-LOCALCODE-R05/RUNS/*/OUTPUTS/PERMIT_EXCLUSION.csv')))}
rows = []
for sha, ps in sorted(m.items()):
    if len(sha) != 64 or sha in excl: continue
    # normalise path spellings (R09 nas paths carry a prefix) by comparing the tail used by issue_of/discipline_of
    for p, src in sorted(ps):
        rows.append(dict(sha256=sha, path=p, pin_source=src, issue=C.issue_of(p), discipline=C.discipline_of(p)))
with open(OUT, 'w', newline='') as f:
    w = csv.DictWriter(f, fieldnames=list(rows[0])); w.writeheader(); w.writerows(rows)
by = collections.defaultdict(set)
for r in rows: by[r['sha256']].add(r['issue'])
print('hashes', len(by), 'alias rows', len(rows), 'multi-issue hashes', sum(len(v) > 1 for v in by.values()),
      collections.Counter('+'.join(sorted(v)) for v in by.values() if len(v) > 1))
