"""Table tool comparison on vector units: for each native typed cell (row label, column header, value) produced by the
positional extractor, test whether a third-party table tool returns a table row containing the row label AND the value
in the column whose header matches. Agreement diagnostic only (no independent labels). Usage:
  python table_tools.py ENGINE store.sqlite out.json   (ENGINE in pdfplumber|camelot_lattice|camelot_stream)"""
import json, re, sqlite3, sys, time, resource
eng, db, out = sys.argv[1], sys.argv[2], sys.argv[3]
UNITS = [('U-A630', 'S3a484856ea', 0), ('U-FP701', 'S31f25bf77b', 117), ('U-FP501', 'S41f8f0cc4f', 113)]
con = sqlite3.connect(db); con.row_factory = sqlite3.Row
N = lambda t: re.sub(r'\s+', ' ', str(t or '')).strip().upper()
res = {}
for uid, sk, pi in UNITS:
    path = con.execute('SELECT local_path FROM source_locator WHERE source_key=?', (sk,)).fetchone()[0]
    cells = list(con.execute("SELECT subject, attribute, value_raw FROM observation WHERE source_key=? AND page_index=? AND route='native' AND kind='table_cell'", (sk, pi)))
    t0 = time.time(); tables = []; err = ''
    try:
        if eng == 'pdfplumber':
            import pdfplumber
            with pdfplumber.open(path) as pdf:
                p = pdf.pages[pi]
                for st in ({}, {'vertical_strategy': 'text', 'horizontal_strategy': 'text'}):
                    tables += p.extract_tables(st)
        else:
            import camelot
            fl = 'lattice' if eng.endswith('lattice') else 'stream'
            tl = camelot.read_pdf(path, pages=str(pi + 1), flavor=fl)
            tables = [t.df.values.tolist() for t in tl]
    except Exception as e:
        err = repr(e)[:200]
    el = time.time() - t0
    hit = 0
    for c in cells:
        ok = False
        for t in tables:
            hdr_cols = {}
            for row in t:
                for j, v in enumerate(row):
                    if N(v) == N(c['attribute']) or N(c['attribute']) in N(v).split(): hdr_cols.setdefault(j, True)
            for row in t:
                rt = ' '.join(N(v) for v in row)
                if N(c['subject']) and N(c['subject']) in rt:
                    for j in hdr_cols:
                        if j < len(row) and N(row[j]) == N(c['value_raw']): ok = True
            if ok: break
        hit += ok
    res[uid] = {'engine': eng, 'tables': len(tables), 'native_typed_cells': len(cells), 'cells_reproduced_with_row_and_header': hit,
                'rate': round(hit / len(cells), 4) if cells else None, 'elapsed_s': round(el, 2), 'error': err}
res['peak_rss_mb'] = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1048576, 1)
json.dump(res, open(out, 'w'), indent=1); print(json.dumps(res))
