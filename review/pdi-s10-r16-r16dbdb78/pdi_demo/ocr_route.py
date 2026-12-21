"""R14 OCR route runner. Renders one PDF page with stock mutool (displayed orientation), tiles it with overlap,
runs one engine per process (adapter = R10 ocr_engines.py, unchanged), reprojects every detection to unrotated PDF
user-space points through the inverse render matrix, and keeps raw tile boxes. Usage (engine env python):
  ocr_route.py <engine> <variant> <dpi> <tile_px> <overlap_pct> <pdf> <page_index> <out.json>"""
import json, os, subprocess, sys, tempfile, time, resource
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ocr_engines as E
from PIL import Image
Image.MAX_IMAGE_PIXELS = 600_000_000
eng, var, dpi, tile, ov, pdf, pno, out = sys.argv[1:9]
dpi, tile, ov, pno = int(dpi), int(tile), int(ov), int(pno)
t0 = time.time()
with tempfile.TemporaryDirectory() as td:
    fp = os.path.join(td, 'p.png')
    subprocess.run(['mutool', 'draw', '-q', '-r', str(dpi), '-c', 'gray', '-o', fp, pdf, str(pno + 1)], check=True)
    img = Image.open(fp); img.load()
    W, H = img.size
    stride = max(1, int(tile * (1 - ov / 100)))
    xs = list(range(0, max(W - tile, 0) + 1, stride)) or [0]; ys = list(range(0, max(H - tile, 0) + 1, stride)) or [0]
    if xs[-1] + tile < W: xs.append(W - tile)
    if ys[-1] + tile < H: ys.append(H - tile)
    raw = []; errs = []; meta = {}
    for ty in ys:
        for tx in xs:
            tp = os.path.join(td, 't.png'); img.crop((tx, ty, min(tx + tile, W), min(ty + tile, H))).save(tp)
            try:
                dets, meta = E.ENGINES[eng](var, tp)
            except Exception as e:
                errs.append([tx, ty, repr(e)[:300]]); continue
            for d in dets:
                x0, y0, x1, y1 = d['box']
                raw.append({'text': d['text'], 'conf': d['conf'], 'tile': [tx, ty], 'box_px': [x0 + tx, y0 + ty, x1 + tx, y1 + ty]})
render_s = time.time() - t0
# merge duplicates from overlaps: same normalized text and IoU>=0.3 -> keep higher conf
def iou(a, b):
    ix = max(0, min(a[2], b[2]) - max(a[0], b[0])); iy = max(0, min(a[3], b[3]) - max(a[1], b[1])); i = ix * iy
    u = (a[2]-a[0])*(a[3]-a[1]) + (b[2]-b[0])*(b[3]-b[1]) - i
    return i / u if u > 0 else 0.0
def nt(t): return ''.join(t.split()).lower()
raw.sort(key=lambda d: -(d['conf'] if d['conf'] is not None else 0))
kept = []
for d in raw:
    if any(nt(k['text']) == nt(d['text']) and iou(k['box_px'], d['box_px']) >= 0.3 for k in kept): continue
    # partial: contained text in an overlapping kept box -> keep longer only
    dup = False
    for k in kept:
        if iou(k['box_px'], d['box_px']) > 0 and (nt(d['text']) in nt(k['text'])) and len(nt(d['text'])) < len(nt(k['text'])):
            dup = True; break
    if not dup: kept.append(d)
json.dump({'engine': eng, 'variant': var, 'dpi': dpi, 'tile_px': tile, 'overlap_pct': ov, 'pdf_page_index': pno,
           'render': {'tool': 'mutool draw -c gray', 'W_px': W, 'H_px': H, 'scale_px_per_pt': dpi / 72.0, 'frame': 'displayed page (rotation applied), origin top-left'},
           'elapsed_s': round(time.time() - t0, 2), 'peak_rss_mb': round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1e6, 1),
           'tile_errors': errs, 'meta': meta, 'n_raw': len(raw), 'n_merged': len(kept), 'detections': kept}, open(out, 'w'))
print(eng, var, dpi, os.path.basename(out), 'n', len(kept), 'errs', len(errs), 't', round(time.time() - t0, 1))
