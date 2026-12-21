"""R14 stage A: bind sources. Union of authorized pins (R08/R09/R10 SOURCE_PINS, R11_SOURCE_OBSERVATIONS),
apply PERMIT_EXCLUSION by digest, locate local Mac copies by exact SHA-256 + size. Read-only on sources."""
import csv, glob, hashlib, json, os, sys
RUN = sys.argv[1]; ROOTS = sys.argv[2:]
F = glob.glob(RUN + '/inputs/req/SDCR/30-Features/Project Document Intelligence/HANDOFFS/STEP_10')[0]
def one(p): return glob.glob(F + '/' + p)[0]
pins = {}
def add(sha, size, path, src):
    sha = sha.strip().lower()
    if len(sha) != 64: return
    e = pins.setdefault(sha, {'sha256': sha, 'size': int(size), 'paths': set(), 'pin_sources': set()})
    e['paths'].add(path); e['pin_sources'].add(src)
for x in csv.DictReader(open(one('PDI-S10-LOCALCODE-R08/RUNS/*/OUTPUTS/SOURCE_PINS.csv'))):
    if x['pin_class'] == 'source': add(x['sha256'], x['bytes'], x['path_or_locator'], 'R08')
for x in csv.DictReader(open(one('PDI-S10-LOCALCODE-R09/RUNS/*/OUTPUTS/SOURCE_PINS.csv'))):
    add(x['sha256_obs1_1319Z'], x['size_bytes'], x['nas_path'], 'R09')
for x in csv.DictReader(open(one('PDI-S10-LOCALCODE-R10/RUNS/*/OUTPUTS/SOURCE_PINS.csv'))):
    add(x['nas_sha_obsA'], x['nas_size'], x['rel'], 'R10')
for x in csv.DictReader(open(one('PDI-S10-LOCALCODE-R11/RUNS/*/OUTPUTS/SOURCES/R11_SOURCE_OBSERVATIONS.csv'))):
    add(x['sha256'], x['size'], x['path_rel'], 'R11')
excl = {x['sha256'].lower(): x['label'] for x in csv.DictReader(open(one('PDI-S10-LOCALCODE-R05/RUNS/*/OUTPUTS/PERMIT_EXCLUSION.csv')))}
sizes = {e['size'] for e in pins.values()}
found = {}
for root in ROOTS:
    for dp, dn, fn in os.walk(root):
        if '/s10/r14/' in dp + '/': continue
        for n in fn:
            p = os.path.join(dp, n)
            try: st = os.stat(p)
            except OSError: continue
            if st.st_size not in sizes or os.path.islink(p): continue
            h = hashlib.sha256()
            with open(p, 'rb') as f:
                for b in iter(lambda: f.read(1 << 20), b''): h.update(b)
            d = h.hexdigest()
            if d in excl: print('EXCLUDED-DIGEST-ON-DISK (not used)', p); continue
            if d in pins: found.setdefault(d, []).append(p)
rows = []
for sha, e in sorted(pins.items(), key=lambda kv: sorted(kv[1]['paths'])[0]):
    p0 = sorted(e['paths'])[0]
    rows.append({'sha256': sha, 'size': e['size'], 'pin_sources': '+'.join(sorted(e['pin_sources'])),
                 'path': p0, 'n_aliases': len(e['paths']), 'excluded': sha in excl,
                 'local_copies': len(found.get(sha, [])), 'local_path': sorted(found.get(sha, ['']))[0]})
w = csv.DictWriter(open(RUN + '/work/PINS_LOCAL.csv', 'w', newline=''), fieldnames=list(rows[0]))
w.writeheader(); w.writerows(rows)
print('pins', len(rows), 'with_local', sum(1 for r in rows if r['local_copies']), 'excluded', sum(r['excluded'] for r in rows))
