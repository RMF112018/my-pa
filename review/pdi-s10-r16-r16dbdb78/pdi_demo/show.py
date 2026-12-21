"""pdi show OBS_ID|SEG-n: access-checked local evidence locator. Verifies the source is authorized, not withdrawn,
and that the local file still hashes to the pinned SHA-256 before rendering a crop (private, local only)."""
import argparse, os, sqlite3, subprocess, sys
from . import common as C


def locate(con, ref):
    if ref.startswith('SEG-'):
        r = con.execute('SELECT source_key, page_index, x0, y0, x1, y1, route, text FROM segment WHERE seg_id=?', (int(ref[4:]),)).fetchone()
    else:
        r = con.execute('SELECT source_key, page_index, x0, y0, x1, y1, route, value_raw FROM observation WHERE obs_id=?', (ref,)).fetchone()
    return r


def crop(con, ref, outdir, verify=True, dpi=200, margin=40):
    r = locate(con, ref)
    if not r: return None, 'unknown reference'
    sk, pi, x0, y0, x1, y1 = r[0], r[1], r[2], r[3], r[4], r[5]
    s = con.execute('SELECT sha256, authorized, withdrawn FROM source WHERE source_key=?', (sk,)).fetchone()
    if not s or not s[1] or s[2]: return None, 'ACCESS DENIED: source not authorized or withdrawn'
    # R16 (D02): a cached or previously shown citation is displayed only while its source is eligible in the CURRENT
    # published generation (removed, reclassified-in-progress, failed, staged or quarantined sources are denied)
    from . import eligibility as E
    if sk not in E.visible_sources(con): return None, 'DENIED: source not visible in the current published generation (stale citation)'
    if not ref.startswith('SEG-') and not con.execute("SELECT 1 FROM main.observation WHERE obs_id=? AND status='current'", (ref,)).fetchone():
        return None, 'DENIED: observation no longer current'
    lp = con.execute('SELECT local_path FROM source_locator WHERE source_key=?', (sk,)).fetchone()
    if not lp or not os.path.exists(lp[0]): return None, 'local evidence unavailable'
    if verify and C.sha256_file(lp[0]) != s[0]: return None, 'HASH MISMATCH: local file no longer matches the pinned version'
    if pi < 0: return None, 'non-page evidence (CAD/model): use the native id shown in the card'
    os.makedirs(outdir, exist_ok=True)
    out = os.path.join(outdir, ref.replace('/', '_') + '.png')
    if not os.path.exists(out):
        import pymupdf
        doc = pymupdf.open(lp[0]); page = doc[pi]
        clip = pymupdf.Rect(x0 - margin, y0 - margin, x1 + margin, y1 + margin) & page.rect
        pix = page.get_pixmap(dpi=dpi, clip=clip)
        # draw the reader rectangle in the crop frame (red), so the claim location is visible
        img = pix.pil_image() if hasattr(pix, 'pil_image') else None
        if img is not None:
            from PIL import ImageDraw
            d = ImageDraw.Draw(img); k = dpi / 72.0
            d.rectangle([(x0 - clip.x0) * k, (y0 - clip.y0) * k, (x1 - clip.x0) * k, (y1 - clip.y0) * k], outline=(220, 30, 30), width=2)
            img.save(out)
        else:
            pix.save(out)
    return out, 'ok: %s p%d rect [%.1f, %.1f, %.1f, %.1f] pt route %s' % (sk, pi + 1, x0, y0, x1, y1, r[6])


def main(argv=None):
    ap = argparse.ArgumentParser(); ap.add_argument('--db'); ap.add_argument('--home'); ap.add_argument('ref')
    a = ap.parse_args(argv)
    con = sqlite3.connect(a.db)
    out, msg = crop(con, a.ref, os.path.join(a.home, 'local_private', 'show'))
    print(msg); print(out or '')
    return 0 if out else 2


if __name__ == '__main__':
    sys.exit(main())
