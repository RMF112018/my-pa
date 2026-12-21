"""pdi report: runs the frozen question suite through the generic interface and writes
  - local_private/report/R14_DEMO_PRIVATE.html  (crops via access-checked locator; Mac only)
  - <out>/R14_DEMO_SAFE.html, <out>/R14_ANSWERS.json, <out>/R14_ISSUE_REGISTER.csv  (privacy-safe: opaque keys, no crops,
    no paths/doc names, contact data redacted)"""
import argparse, base64, csv, html, json, os, re, sqlite3, sys, time
from . import common as C
from . import query as Q
from .tests import BUSINESS, UNSEEN, PARAPHRASE
from .show import crop

NEG = {
    'NC01': 'What changed in the fire pump criteria for project P999999?',
    'NC02': 'What changed in the fire pump criteria between the 30% and 70% packages?',
    'NC05': 'What is the HP of the fire pump controller?',
    'NC07': 'Place the fire pump model element on the FP-701 drawing.',
    'NC08': 'Which finish does WC-13 mean?',
}


import hashlib
FILE_RX = re.compile(r"[^\s/\\\"']*\.(?:dwg|dxf|pdf|rvt|rfa|ifc|xlsx?|docx?)\b", re.I)
LONGQ_RX = re.compile(r'"([^"]{61,})"')


def withhold(t):
    return '[source text withheld: %d chars, sha256:%s]' % (len(t), hashlib.sha256(t.encode()).hexdigest()[:12])


def safe_str(t):
    t = FILE_RX.sub('[file]', C.redact(t))
    return LONGQ_RX.sub(lambda m: '"%s..."' % m.group(1)[:40], t)


def safe(o, parent=None):
    """exchange view: opaque keys only; typed values kept short; passages, long quotes, file names, contact data withheld"""
    if isinstance(o, dict):
        out = {}
        for k, v in o.items():
            if k in ('doc_label', 'local_path', 'context', 'parsed'): continue
            if k in ('value_raw', 'subject') and isinstance(v, str) and (o.get('kind') in ('retrieved_segment', 'cad_entity', 'cad_summary', 'plotted_text') or len(v) > 60):
                out[k] = withhold(v); continue
            if k == 'statement' and o.get('type') == 'retrieved' and isinstance(v, str):
                out[k] = re.sub(r':\s*".*"$', ': ' + withhold(v), safe_str(v)); continue
            out[k] = safe(v, o)
        return out
    if isinstance(o, list): return [safe(v, parent) for v in o]
    if isinstance(o, str): return safe_str(o)
    return o


CSS = """body{font:14px/1.45 -apple-system,Segoe UI,Helvetica,Arial,sans-serif;margin:0;background:#f6f7f9;color:#1d2330}
header{padding:16px 24px;background:#1f2a44;color:#fff}header h1{margin:0;font-size:20px}header p{margin:4px 0 0;opacity:.85}
.bar{padding:10px 24px;background:#fff;border-bottom:1px solid #dde1e8;position:sticky;top:0;z-index:2}
.bar select,.bar input{margin-right:10px;padding:4px}
main{padding:16px 24px;display:grid;grid-template-columns:repeat(auto-fill,minmax(520px,1fr));gap:14px}
.card{background:#fff;border:1px solid #dde1e8;border-radius:8px;padding:14px 16px}
.card h2{font-size:15px;margin:0 0 6px}.qid{font-weight:700;color:#1f2a44;margin-right:6px}
.st{display:inline-block;font-size:11px;font-weight:700;padding:2px 7px;border-radius:10px;margin-left:6px}
.ANSWERED{background:#d9f2e3;color:#14532d}.ANSWERED_HOLD{background:#fff1cc;color:#7a4b00}.PARTIAL{background:#fde2cf;color:#7c2d12}
.ABSTAIN,.REFUSED_UNSUPPORTED{background:#e5e7eb;color:#374151}.RETRIEVED_EVIDENCE_ONLY{background:#e0e7ff;color:#312e81}
.concl{margin:6px 0 8px;font-weight:500}.k{font-weight:600;color:#4b5563}
details{margin-top:6px}summary{cursor:pointer;color:#1f2a44}
table{border-collapse:collapse;width:100%;font-size:12px;margin-top:6px}td,th{border-top:1px solid #eceef2;padding:3px 5px;text-align:left;vertical-align:top}
.crit{color:#b91c1c;font-weight:700}img.crop{max-width:100%;border:1px solid #ccd;margin-top:4px}
.note{font-size:12px;color:#6b7280}"""

JS = """function f(){const s=document.getElementById('fs').value,i=document.getElementById('fi').value,d=document.getElementById('fd').value,t=document.getElementById('ft').value.toLowerCase();
document.querySelectorAll('.card').forEach(c=>{const ok=(!s||c.dataset.status===s)&&(!i||c.dataset.issues.includes(i))&&(!d||c.dataset.disc.includes(d))&&(!t||c.innerText.toLowerCase().includes(t));c.style.display=ok?'':'none';});}"""


def card(qid, a, con, private, home):
    ev = a.get('evidence', [])
    issues = sorted({e['issue'] for e in ev}); disc = sorted({e['discipline'] for e in ev})
    h = ['<div class="card" data-status="%s" data-issues="%s" data-disc="%s">' % (a['status'], ' '.join(issues), ' '.join(disc))]
    h.append('<h2><span class="qid">%s</span>%s<span class="st %s">%s</span></h2>' % (qid, html.escape(a['question']), a['status'], a['status']))
    h.append('<div class="concl">%s</div>' % html.escape(C.redact(a['conclusion'])))
    for k, lab in (('what_disagrees', 'What disagrees'), ('why_it_matters', 'Why it matters'), ('unresolved_decision', 'Unresolved decision'), ('next_verification', 'Next verification')):
        v = a.get(k)
        if v: h.append('<div><span class="k">%s:</span> %s</div>' % (lab, html.escape(C.redact('; '.join(v) if isinstance(v, list) else v))))
    h.append('<div class="note">intent: %s · issues: %s · disciplines: %s</div>' % (a.get('intent', ''), ', '.join(issues) or '-', ', '.join(disc) or '-'))
    fs = a.get('findings', [])
    if fs:
        h.append('<details><summary>Findings (%d)</summary><table><tr><th>type</th><th>statement</th><th>citations</th></tr>' % len(fs))
        for f in fs[:40]:
            h.append('<tr><td>%s%s</td><td>%s</td><td>%s</td></tr>' % (html.escape(f['type']), ' <span class="crit">critical</span>' if f.get('critical') else '', html.escape(C.redact(f['statement'])), html.escape(', '.join(f['citations'][:4]))))
        h.append('</table></details>')
    if ev:
        h.append('<details><summary>Evidence drill-down (%d)</summary><table><tr><th>ref</th><th>issue / sheet / page</th><th>route</th><th>typed observation</th><th>rect (pt)</th></tr>' % len(ev))
        for e in ev[:30]:
            img = ''
            if private and e['physical_page'] > 0:
                out, msg = crop(con, e['obs_id'], os.path.join(home, 'local_private', 'report', 'crops'), verify=False)
                if out: img = '<br><img class="crop" src="data:image/png;base64,%s">' % base64.b64encode(open(out, 'rb').read()).decode()
            h.append('<tr><td>%s</td><td>%s / %s / p%s (%s)</td><td>%s</td><td>%s %s = %s %s%s</td><td>%s</td></tr>' % (
                html.escape(e['obs_id']), e['issue'], html.escape(e['sheet_id'] or '-'), e['physical_page'], e['source_key'], e['route'],
                html.escape(e['subject'] or ''), html.escape(e['attribute'] or ''), html.escape(C.redact(e['value_raw'] or '')[:120]), html.escape(e['unit_raw'] or ''), img, e['rect_pt']))
        h.append('</table></details>')
    if a.get('limitations'):
        h.append('<div class="note">Limitations: %s</div>' % html.escape(C.redact('; '.join(map(str, a['limitations'])))[:600]))
    h.append('</div>')
    return '\n'.join(h)


def page(title, sub, cards):
    opts = lambda vals: ''.join('<option>%s</option>' % v for v in vals)
    return ('<!DOCTYPE html><html><head><meta charset="utf-8"><title>%s</title><style>%s</style><script>%s</script></head><body>'
            '<header><h1>%s</h1><p>%s</p></header><div class="bar">status <select id="fs" onchange="f()"><option value="">all</option>%s</select>'
            'revision <select id="fi" onchange="f()"><option value="">all</option>%s</select> discipline <select id="fd" onchange="f()"><option value="">all</option>%s</select>'
            'search <input id="ft" oninput="f()"></div><main>%s</main></body></html>') % (
        html.escape(title), CSS, JS, html.escape(title), html.escape(sub),
        opts(['ANSWERED', 'ANSWERED_HOLD', 'PARTIAL', 'REFUSED_UNSUPPORTED', 'ABSTAIN', 'RETRIEVED_EVIDENCE_ONLY']),
        opts([i[0] for i in C.ISSUES]), opts(['FP', 'ARCH', 'CAD-FENCE', 'STRUCT', 'PLUMB', 'ELEC', 'VT', 'LIFE-SAFETY', 'GEO-ENV']), '\n'.join(cards))


def main(argv=None):
    ap = argparse.ArgumentParser(); ap.add_argument('--db'); ap.add_argument('--home'); ap.add_argument('--out', default=None); ap.add_argument('--no-private', action='store_true')
    a = ap.parse_args(argv)
    out = a.out or os.path.join(a.home, 'out', 'OUTPUTS', 'DEMO'); os.makedirs(out, exist_ok=True)
    con = sqlite3.connect(a.db); con.row_factory = sqlite3.Row
    suite = [(k, v) for k, v in BUSINESS.items()] + [(k, v) for k, v in UNSEEN.items()] + [(k, v) for k, v in NEG.items()]
    answers = {}
    for qid, q in suite:
        t0 = time.time(); r = Q.run(a.db, q); r['elapsed_s'] = round(time.time() - t0, 3); answers[qid] = r
    meta = con.execute("SELECT count(*), sum(withdrawn=0 AND authorized=1) FROM source").fetchone()
    sub = 'P250357 private Step 10 R14 demonstration · %d authorized sources · CP029 unchanged · all 17 gaps and holds remain · NOT deployed NAS functionality' % meta[1]
    safe_cards = [card(k, safe(v), con, False, a.home) for k, v in answers.items()]
    open(os.path.join(out, 'R14_DEMO_SAFE.html'), 'w').write(page('PDI R14 construction evidence demonstration (privacy-safe view)', sub + ' · opaque source keys, no crops', safe_cards))
    json.dump(safe(answers), open(os.path.join(out, 'R14_ANSWERS.json'), 'w'), indent=1, default=str)
    reg = answers['Q12'].get('register', [])
    with open(os.path.join(out, 'R14_ISSUE_REGISTER.csv'), 'w', newline='') as f:
        w = csv.writer(f); w.writerow(['rank', 'score', 'type', 'discipline', 'finding', 'missing_authority', 'responsible', 'citations', 'draft_clarification_NOT_SENT'])
        for r in reg: w.writerow([r['rank'], r['score'], r['type'], r['discipline'], safe_str(r['finding']), r['missing_authority'], r['responsible'], ' '.join(r['citations'][:6]), safe_str(r['draft_clarification'])])
    if not a.no_private:
        pdir = os.path.join(a.home, 'local_private', 'report'); os.makedirs(pdir, exist_ok=True)
        cards = [card(k, v, con, True, a.home) for k, v in answers.items()]
        open(os.path.join(pdir, 'R14_DEMO_PRIVATE.html'), 'w').write(page('PDI R14 construction evidence demonstration (PRIVATE, Mac only)', sub + ' · crops rendered from access-checked local originals', cards))
    print('report written', out, len(answers), 'answers')


if __name__ == '__main__':
    sys.exit(main())
