"""Native page inventory over every pinned PDF: page count, page label, words, vector drawing count,
image coverage, rotation, boxes. Output CSV (private paths kept local; opaque source keys exported)."""
import csv, sys, time, pymupdf
RUN = sys.argv[1]
rows = []
pins = [r for r in csv.DictReader(open(RUN + '/work/PINS_LOCAL.csv')) if r['path'].lower().endswith('.pdf')]
out = csv.writer(open(RUN + '/work/PAGE_INVENTORY.csv', 'w', newline=''))
out.writerow(['source_key','sha256','page_index','page_label','rotation','w_pt','h_pt','mediabox_x0','mediabox_y0','n_words','n_drawings','img_area_frac','status','secs'])
for p in pins:
    key = 'S' + p['sha256'][:10]
    try: doc = pymupdf.open(p['local_path'])
    except Exception as e:
        out.writerow([key,p['sha256'],-1,'','','','','','','','','', 'OPEN_FAIL:'+type(e).__name__,'']); continue
    if doc.needs_pass: out.writerow([key,p['sha256'],-1,'','','','','','','','','','ENCRYPTED','']); continue
    for i, pg in enumerate(doc):
        t = time.time()
        try:
            nw = len(pg.get_text('words')); nd = len(pg.get_cdrawings()) if hasattr(pg,'get_cdrawings') else len(pg.get_drawings())
            area = pg.rect.width * pg.rect.height or 1; ia = 0.0
            for im in pg.get_image_info():
                b = pymupdf.Rect(im['bbox']) & pg.rect; ia += b.width * b.height
            st = 'OK'
        except Exception as e:
            nw = nd = ''; ia = 0; st = 'PAGE_FAIL:' + type(e).__name__
        mb = pg.mediabox
        out.writerow([key,p['sha256'],i,pg.get_label(),pg.rotation,round(pg.rect.width,3),round(pg.rect.height,3),mb.x0,mb.y0,nw,nd,round(min(ia/area,1),4),st,round(time.time()-t,3)])
    doc.close()
