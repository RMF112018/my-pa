"""pdi build: clean or incremental build of the private evidence store from an authorized pin list.
  python -m pdi_demo.build --pins PINS.csv --db store.sqlite [--clean|--incremental] [--ocr-dir DIR] [--cad-dir DIR]
     [--model-dir DIR] [--only-pdf-keys k1,k2] [--max-pages-per-source N]
Pins CSV columns: sha256,size,pin_sources,path,local_path[,authorized,withdrawn]. Every source is re-hashed before
use; a hash mismatch is recorded and the source is NOT used (no silent substitution)."""
import argparse, csv, datetime, glob, hashlib, json, os, re, sys, time
from . import common as C
from .store import connect
from .extract import page_observations, sheet_identity
from .native_cad_model import load_dwg, load_model


def utc(): return datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def native_segments(page):
    ws = page.get_text('words')
    lines = {}
    for w in ws:
        lines.setdefault((w[5], w[6]), []).append(w)
    segs = []
    for (b, l), ww in lines.items():
        ww.sort(key=lambda w: w[0])
        cur = [ww[0]]
        hgt = max(1.0, ww[0][3] - ww[0][1])
        for w in ww[1:]:
            if w[0] - cur[-1][2] > 2.5 * hgt:
                segs.append(cur); cur = [w]
            else:
                cur.append(w)
        segs.append(cur)
    out = []
    for s in segs:
        out.append({'text': ' '.join(w[4] for w in s), 'x0': min(w[0] for w in s), 'y0': min(w[1] for w in s),
                    'x1': max(w[2] for w in s), 'y1': max(w[3] for w in s), 'conf': None, 'size': s[0][3] - s[0][1],
                    'raw_ref': 'b%d.l%d.w%d-%d' % (s[0][5], s[0][6], s[0][7], s[-1][7])})
    return out


def ocr_segments(js, page):
    """OCR detections are in displayed-page pixels at js['dpi']; convert to PyMuPDF page space (displayed, pt)"""
    k = 72.0 / js['dpi']
    out = []
    for d in js['detections']:
        x0, y0, x1, y1 = d['box_px']
        out.append({'text': d['text'], 'x0': x0 * k, 'y0': y0 * k, 'x1': x1 * k, 'y1': y1 * k, 'conf': d.get('conf'),
                    'size': (y1 - y0) * k, 'raw_ref': 'tile%d,%d' % tuple(d['tile'])})
    return out


def insert_segments(con, sk, pi, route, segs):
    for s in segs:
        cur = con.execute('INSERT INTO segment(source_key,page_index,route,text,x0,y0,x1,y1,conf,size,raw_ref) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                          (sk, pi, route, s['text'], s['x0'], s['y0'], s['x1'], s['y1'], s['conf'], s['size'], s['raw_ref']))
        s['seg_id'] = cur.lastrowid
        con.execute('INSERT INTO segment_fts(rowid,text) VALUES(?,?)', (cur.lastrowid, s['text']))


def insert_obs(con, obs, seq):
    for i, o in enumerate(obs):
        oid = 'O-%s-p%d-%s-%s-%d' % (o['source_key'], o['page_index'], o['route'], o['kind'][:4], i)
        con.execute('INSERT OR REPLACE INTO observation(obs_id,kind,source_key,page_index,sheet_id,issue,discipline,route,heading,subject,attribute,'
                    'value_raw,value_norm,unit_raw,unit_norm,x0,y0,x1,y1,seg_ids,context,confidence_basis,flags,status,status_reason,built_seq) '
                    'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                    (oid, o['kind'], o['source_key'], o['page_index'], o['sheet_id'], o['issue'], o['discipline'], o['route'], o['heading'],
                     o['subject'], o['attribute'], o['value_raw'], o['value_norm'], o['unit_raw'], o['unit_norm'], o['x0'], o['y0'], o['x1'], o['y1'],
                     o['seg_ids'], o['context'], o['confidence_basis'], o['flags'], 'current', '', seq))


def drop_source(con, sk, reason):
    con.execute("UPDATE observation SET status='invalidated', status_reason=? WHERE source_key=? AND status='current'", (reason, sk))
    con.execute("UPDATE relation SET status='invalidated' WHERE a LIKE ? OR b LIKE ?", ('%' + sk + '%', '%' + sk + '%'))


def purge_source(con, sk):
    ids = [r[0] for r in con.execute('SELECT seg_id FROM segment WHERE source_key=?', (sk,))]
    for i in ids: con.execute("INSERT INTO segment_fts(segment_fts,rowid,text) SELECT 'delete',seg_id,text FROM segment WHERE seg_id=?", (i,))
    for t in ('segment', 'observation', 'page', 'cad_entity', 'cad_layer', 'cad_block', 'model_element', 'coverage'):
        con.execute('DELETE FROM %s WHERE source_key=?' % t, (sk,))


_OCRIDX = {}


def ocr_files(ocr_dir, sk, pi):
    """ocr_dir/index.csv: file,source_key,page_index (sidecar; raw OCR JSON is never edited)"""
    if not ocr_dir: return []
    if ocr_dir not in _OCRIDX:
        idx = {}
        f = os.path.join(ocr_dir, 'index.csv')
        if os.path.exists(f):
            for r in csv.DictReader(open(f)):
                idx.setdefault((r['source_key'], int(r['page_index'])), []).append(os.path.join(ocr_dir, r['file']))
        _OCRIDX[ocr_dir] = idx
    return sorted(x for x in _OCRIDX[ocr_dir].get((sk, pi), []) if os.path.exists(x))


def process_pdf(con, sk, path, issue, disc, seq, ocr_dir, max_pages, low_words=50):
    import pymupdf
    doc = pymupdf.open(path)
    n = 0
    for pi, page in enumerate(doc):
        if max_pages and pi >= max_pages:
            con.execute('INSERT OR REPLACE INTO coverage VALUES(?,?,?,?,?,?)', ('%s:p%d' % (sk, pi), sk, pi, 'PDF', 'DEFERRED', 'max-pages cap'))
            continue
        segs = native_segments(page)
        W, H = page.rect.width, page.rect.height
        sid, basis, title = sheet_identity(segs, W, H, page.get_label())
        img = 0.0
        try:
            for im in page.get_image_info():
                r = pymupdf.Rect(im['bbox']) & page.rect; img += r.width * r.height
        except Exception:
            pass
        img = min(1.0, img / (W * H or 1))
        con.execute('INSERT OR REPLACE INTO page VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                    (sk, pi, page.get_label(), sid, basis, title, page.rotation, W, H, page.mediabox.x0, page.mediabox.y0, len(segs), img,
                     json.dumps(list(page.transformation_matrix))))
        insert_segments(con, sk, pi, 'native', segs)
        ctx = dict(source_key=sk, page_index=pi, sheet_id=sid, issue=issue, discipline=disc, route='native')
        insert_obs(con, page_observations(segs, ctx), seq)
        routes = ['native']
        for f in ocr_files(ocr_dir, sk, pi):
            js = json.load(open(f))
            if js.get('pdf_page_index') != pi: continue
            route = '%s_%s%s' % (js['engine'], js['dpi'], '_full' if js['tile_px'] > 20000 else '')
            osegs = ocr_segments(js, page)
            insert_segments(con, sk, pi, route, osegs)
            insert_obs(con, page_observations(osegs, dict(ctx, route=route)), seq)
            routes.append(route)
        state = 'NATIVE_TEXT' if len(segs) >= low_words else ('NATIVE_LOW+OCR' if len(routes) > 1 else 'NATIVE_LOW_NO_OCR_BUDGET')
        if len(segs) == 0 and len(routes) == 1: state = 'NO_TEXT_LAYER_NO_OCR_BUDGET'
        con.execute('INSERT OR REPLACE INTO coverage VALUES(?,?,?,?,?,?)', ('%s:p%d' % (sk, pi), sk, pi, 'PDF', state, 'routes=' + '+'.join(routes)))
        n += 1
    doc.close()
    return n


def process_unit(con, a, p, sk, path, issue, disc, mod, seq):
    if mod == 'PDF':
        return process_pdf(con, sk, path, issue, disc, seq, a.ocr_dir, a.max_pages_per_source)
    if mod == 'DWG':
        n = load_dwg(con, sk, path, os.path.join(a.cad_dir, sk + '.json'))
        rep = con.execute("SELECT v FROM meta WHERE k=?", ('cad_json_repaired:' + sk,)).fetchone()
        con.execute('INSERT OR REPLACE INTO coverage VALUES(?,?,?,?,?,?)', (sk + ':dwg', sk, 0, 'DWG', 'NATIVE_ENTITIES', '%d entities via dwgread%s' % (n, ' (JSON trailing-comma repair applied)' if rep and rep[0] == 'True' else '')))
        return n
    if mod == 'RVT':
        f = os.path.join(a.model_dir or '/nonexistent', p['sha256'][:8] + '.elements.csv')
        if os.path.exists(f):
            n = load_model(con, sk, issue, f)
            con.execute('INSERT OR REPLACE INTO coverage VALUES(?,?,?,?,?,?)', (sk + ':rvt', sk, 0, 'RVT', 'STOCK_SCHEDULE', '%d elements via rvt-schedule' % n))
            return n
        con.execute('INSERT OR REPLACE INTO coverage VALUES(?,?,?,?,?,?)', (sk + ':rvt', sk, 0, 'RVT', 'NOT_PROCESSED', 'no stock schedule output in this run (one RVT at a time; consumed model not scheduled)'))
        return 0
    return 0


def file_sha(p):
    return C.sha256_file(p) if p and os.path.exists(p) else ''


def dependency_parts(a, sk, sha, mod, memberships, authorized, withdrawn):
    """Effective input identity of one source job: content, memberships/metadata, access state, parser/config/schema
    identity and every derivative it reads (OCR JSON, DWG JSON, model export)."""
    parts = {'sha256': sha, 'project': C.PROJECT, 'memberships': [list(m) for m in memberships], 'authorized': authorized,
             'withdrawn': withdrawn, 'parser': C.code_identity(C.PARSER_FILES) + os.environ.get('PDI_PARSER_SALT', ''),
             'config': {'max_pages': a.max_pages_per_source, 'low_words': 50}}
    if mod == 'PDF':
        idx = {}
        if a.ocr_dir and os.path.exists(os.path.join(a.ocr_dir, 'index.csv')):
            for r in csv.DictReader(open(os.path.join(a.ocr_dir, 'index.csv'))):
                if r['source_key'] == sk:
                    f = os.path.join(a.ocr_dir, r['file'])
                    idx[r['file']] = file_sha(f)
        parts['ocr'] = sorted(idx.items())
    elif mod == 'DWG':
        parts['cad_json'] = file_sha(os.path.join(a.cad_dir or '/nonexistent', sk + '.json'))
    elif mod == 'RVT':
        parts['model_export'] = file_sha(os.path.join(a.model_dir or '/nonexistent', sha[:8] + '.elements.csv'))
    blob = json.dumps(parts, sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest(), blob


def set_memberships(con, sk, memberships, seq, active):
    """activate the current membership set; superseded memberships stay as private history (active=0, until_seq)"""
    cur = {(r['issue'], r['discipline']): r for r in con.execute('SELECT * FROM membership WHERE source_key=? AND active=1', (sk,))}
    want = {(m[0], m[1]): m for m in memberships} if active else {}
    for k, r in cur.items():
        if k not in want:
            con.execute('UPDATE membership SET active=0, until_seq=? WHERE source_key=? AND issue=? AND discipline=? AND active=1', (seq, sk, k[0], k[1]))
    for k, m in want.items():
        if k not in cur:
            con.execute('INSERT OR REPLACE INTO membership VALUES(?,?,?,?,?,?,?)', (sk, m[0], m[1], m[2], 1, seq, None))


def cancel_point(name):
    """R16 (D02) test hook: PDI_TEST_CANCEL_AT=<transition> raises KeyboardInterrupt (a cancellation) at that point"""
    if os.environ.get('PDI_TEST_CANCEL_AT') == name:
        raise KeyboardInterrupt('PDI_TEST_CANCEL_AT=' + name)


STAGED = 2  # R16: job outputs written and verified but not yet published (never eligible: eligibility needs complete=1)


def main(argv=None):
    """R16 (D02) generation protocol. A build moves the store from the published generation G to G+1 in three phases:
      1. intake (ONE transaction): verify bytes, fingerprint every job, mark changed jobs unpublished (complete=0) AND
         apply every removal (sources and aliases no longer pinned). After this commit no removed source, removed alias,
         changed source or reclassified source is visible; unchanged sources stay visible.
      2. staging: each changed job purges and rewrites its own records in its own transaction and is recorded STAGED
         (complete=2, invisible). A failed job stays complete=0 (invisible) with nothing stale left behind.
      3. publish (ONE transaction): every STAGED job of this pin list becomes complete=1 and meta.generation advances.
    A cancellation, crash or --stop-after at any point leaves a state that is a subset of the target generation; the
    next run re-fingerprints, reuses STAGED jobs whose inputs still match, redoes the rest and publishes."""
    try:
        return _main(argv)
    except BaseException:
        c = _OPEN.get('con')
        if c is not None:
            try:
                c.rollback(); c.close()
            except Exception:
                pass
        raise
    finally:
        _OPEN.pop('con', None)


_OPEN = {}


def _main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument('--pins', required=True); ap.add_argument('--db', required=True)
    ap.add_argument('--clean', action='store_true'); ap.add_argument('--incremental', action='store_true')
    ap.add_argument('--ocr-dir'); ap.add_argument('--cad-dir'); ap.add_argument('--model-dir')
    ap.add_argument('--only-keys', default=''); ap.add_argument('--max-pages-per-source', type=int, default=0)
    ap.add_argument('--stop-after', type=int, default=0, help='simulate interruption after N sources (fixture tests)')
    ap.add_argument('--fail-keys', default='', help='simulate a processing failure for these source keys (fixture tests)')
    a = ap.parse_args(argv)
    if a.clean and os.path.exists(a.db):
        for x in (a.db, a.db + '-wal', a.db + '-shm'):
            if os.path.exists(x): os.remove(x)
    con = connect(a.db); _OPEN['con'] = con
    seq = (con.execute('SELECT max(seq) FROM build_log').fetchone()[0] or 0) + 1
    con.execute('INSERT INTO build_log VALUES(?,?,?,?,?,?)', (seq, utc(), 'clean' if a.clean else 'incremental', '*', 'start', os.path.basename(a.pins)))
    only = set(k for k in a.only_keys.split(',') if k)
    fail = set(k for k in a.fail_keys.split(',') if k)
    # group pin rows by content: several rows with the same SHA-256 are aliases (memberships) of one source
    groups = {}
    for p in csv.DictReader(open(a.pins)):
        groups.setdefault(p['sha256'], []).append(p)
    seen = set(); done = 0; skipped = 0; jobs = []; staged_ready = []
    # pass 1: verify bytes, compute effective-input fingerprints; mark every changed job incomplete BEFORE any work so an
    # interruption can never leave stale or partial outputs eligible (eligibility requires source_state.complete=1)
    for sha, rows in groups.items():
        p = rows[0]
        sk = 'S' + sha[:10]
        if only and sk not in only: continue
        seen.add(sk)
        path = next((r['local_path'] for r in rows if r.get('local_path') and os.path.exists(r['local_path'])), p['local_path'])
        memberships = C.resolve_memberships([r['path'] for r in rows])
        mod = C.modality_of(p['path'])
        authorized = int(min(int(r.get('authorized', 1) or 1) for r in rows)); withdrawn = int(max(int(r.get('withdrawn', 0) or 0) for r in rows))
        if not os.path.exists(path):
            con.execute('INSERT INTO build_log VALUES(NULL,?,?,?,?,?)', (utc(), 'build', sk, 'missing_local', path[-60:]))
            drop_source(con, sk, 'local copy missing'); con.execute('DELETE FROM source_state WHERE source_key=?', (sk,)); continue
        actual = C.sha256_file(path)
        if actual != sha:
            con.execute('INSERT INTO build_log VALUES(NULL,?,?,?,?,?)', (utc(), 'build', sk, 'HASH_MISMATCH_NOT_USED', actual))
            drop_source(con, sk, 'hash mismatch: same-name replacement or drift'); con.execute('DELETE FROM source_state WHERE source_key=?', (sk,)); continue
        fp, fp_parts = dependency_parts(a, sk, actual, mod, memberships, authorized, withdrawn)
        st = con.execute('SELECT fingerprint, complete FROM source_state WHERE source_key=?', (sk,)).fetchone()
        if a.incremental and st and st['fingerprint'] == fp and st['complete'] == 1:
            skipped += 1
            continue  # complete, current job: incremental skip
        if a.incremental and st and st['fingerprint'] == fp and st['complete'] == STAGED:
            staged_ready.append(sk); skipped += 1
            continue  # staged by an interrupted run with identical inputs: publish without reprocessing
        if st:
            con.execute('UPDATE source_state SET complete=0 WHERE source_key=?', (sk,))
        jobs.append((sk, p, rows, path, actual, memberships, mod, authorized, withdrawn, fp, fp_parts))
    # removals belong to the intake transaction (R15 applied them only after every job: an interruption left removed
    # sources visible and served)
    if not only:
        for r in con.execute("SELECT source_key FROM source WHERE coalesce(status_reason,'')!='removed from pins'").fetchall():
            if r[0] not in seen:
                drop_source(con, r[0], 'source no longer in authorized pin list (withdrawn)')
                con.execute("UPDATE source SET withdrawn=1, status_reason='removed from pins' WHERE source_key=?", (r[0],))
                set_memberships(con, r[0], [], seq, False)
                con.execute('DELETE FROM source_state WHERE source_key=?', (r[0],))
    con.commit()
    cancel_point('after_pass1')
    # pass 2: process changed jobs; each commits atomically with its fingerprint
    for sk, p, rows, path, actual, memberships, mod, authorized, withdrawn, fp, fp_parts in jobs:
        issue, disc, label = memberships[0]
        def write_source():
            purge_source(con, sk)
            con.execute('INSERT OR REPLACE INTO source VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                        (sk, actual, int(p['size']), C.PROJECT, issue, disc, mod, label, authorized, withdrawn,
                         '' if authorized and not withdrawn else ('withdrawn' if withdrawn else 'permission removed'), '+'.join(sorted({r.get('pin_sources', '') for r in rows})), seq))
            con.execute('INSERT OR REPLACE INTO source_locator VALUES(?,?,?)', (sk, path, utc()))
            set_memberships(con, sk, memberships, seq, True)
        write_source()
        cancel_point('mid_job')
        t0 = time.time()
        try:
            if sk in fail: raise RuntimeError('simulated processing failure (fixture)')
            n = process_unit(con, a, p, sk, path, issue, disc, mod, seq)
        except Exception as e:
            con.rollback()
            write_source()  # previous outputs are purged: a failed job never leaves stale evidence eligible
            con.execute('INSERT INTO build_log VALUES(NULL,?,?,?,?,?)', (utc(), 'build', sk, 'FAILED', repr(e)[:300]))
            con.execute('INSERT OR REPLACE INTO coverage VALUES(?,?,?,?,?,?)', (sk + ':' + mod.lower(), sk, -1, mod, 'FAILED', repr(e)[:200]))
            con.execute('INSERT OR REPLACE INTO source_state VALUES(?,?,?,?,?)', (sk, fp, fp_parts, 0, seq))
            con.commit(); done += 1
            continue
        if not authorized or withdrawn:
            drop_source(con, sk, 'withdrawn' if withdrawn else 'permission removed')
        con.execute('INSERT OR REPLACE INTO source_state VALUES(?,?,?,?,?)', (sk, fp, fp_parts, STAGED, seq))
        con.execute('INSERT INTO build_log VALUES(NULL,?,?,?,?,?)', (utc(), 'build', sk, 'staged', '%d units %.1fs' % (n, time.time() - t0)))
        con.commit(); done += 1; staged_ready.append(sk)
        if a.stop_after and done >= a.stop_after:
            con.execute('INSERT INTO build_log VALUES(NULL,?,?,?,?,?)', (utc(), 'build', '*', 'INTERRUPTED', 'stop-after %d' % done)); con.commit()
            print('interrupted after', done); return 3
    cancel_point('after_stage')
    # publish: one transaction
    if con.in_transaction: con.commit()
    for k in staged_ready:
        con.execute('UPDATE source_state SET complete=1 WHERE source_key=? AND complete=?', (k, STAGED))
    gen = int((con.execute("SELECT v FROM meta WHERE k='generation'").fetchone() or [0])[0]) + 1
    con.execute("INSERT OR REPLACE INTO meta VALUES('generation', ?)", (str(gen),))
    cancel_point('in_publish')
    con.execute('INSERT INTO build_log VALUES(NULL,?,?,?,?,?)', (utc(), 'build', '*', 'publish', 'generation=%d published=%d' % (gen, len(staged_ready))))
    con.execute('INSERT INTO build_log VALUES(NULL,?,?,?,?,?)', (utc(), 'build', '*', 'end', 'processed=%d skipped=%d' % (done, skipped)))
    con.commit()
    print('build seq', seq, 'processed', done, 'skipped', skipped)
    return 0


if __name__ == '__main__':
    sys.exit(main())
