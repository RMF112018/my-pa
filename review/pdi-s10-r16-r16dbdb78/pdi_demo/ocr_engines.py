"""R10 thin adapters over documented local OCR library interfaces (PDF exception: integration only).

Each adapter takes a lossless PNG path and returns a list of detections
{"text": str, "conf": float|None, "box": [x0, y0, x1, y1]} in input-pixel coordinates,
plus a meta dict (engine, version, model ids, effective settings, backend).
No recognition logic lives here; every result comes from the maintained library.
Usage: <env python> ocr_engines.py <engine> <variant> <png> <out.json>
"""
import json, os, sys, time, resource


_CACHE = {}  # one model instance per (engine, variant) within a batch process


def _bbox(pts):
    xs = [float(p[0]) for p in pts]; ys = [float(p[1]) for p in pts]
    return [min(xs), min(ys), max(xs), max(ys)]


def run_tesseract(variant, png):
    import subprocess, csv, io
    psm = {"psm3": "3", "psm11": "11", "psm6": "6", "psm4": "4", "psm11nodict": "11"}[variant]
    extra = ["-c", "load_system_dawg=0", "-c", "load_freq_dawg=0"] if variant.endswith("nodict") else []  # frozen variant: dictionary off
    cmd = ["tesseract", png, "stdout", "--psm", psm, "-l", "eng"] + extra + ["tsv"]
    p = subprocess.run(cmd, capture_output=True, text=True, env={**os.environ, "OMP_THREAD_LIMIT": "1"})
    if p.returncode != 0:
        raise RuntimeError(p.stderr[-500:])
    dets = []
    for r in csv.DictReader(io.StringIO(p.stdout), delimiter="\t", quoting=csv.QUOTE_NONE):
        t = (r.get("text") or "").strip()
        if r.get("level") == "5" and t:
            x, y, w, h = (int(r[k]) for k in ("left", "top", "width", "height"))
            dets.append({"text": t, "conf": float(r["conf"]), "box": [x, y, x + w, y + h]})
    v = subprocess.run(["tesseract", "--version"], capture_output=True, text=True).stdout.splitlines()[0]
    return dets, {"engine": "tesseract", "version": v, "cmd": " ".join(cmd), "model": "eng.traineddata (Homebrew tessdata)", "backend": "CPU, OMP_THREAD_LIMIT=1"}


def run_ocrmac(variant, png):
    from ocrmac import ocrmac
    from PIL import Image
    W, H = Image.open(png).size
    fw = "livetext" if variant == "livetext" else "vision"
    kw = {"framework": fw}
    if fw == "vision":
        kw.update(recognition_level="accurate", language_preference=["en-US"])
    else:
        kw.update(language_preference=["en-US"])
    res = ocrmac.OCR(png, **kw).recognize()
    dets = []
    for text, conf, (x, y, w, h) in res:  # normalized, origin bottom-left
        dets.append({"text": text, "conf": float(conf), "box": [x * W, (1 - y - h) * H, (x + w) * W, (1 - y) * H]})
    import ocrmac as om
    return dets, {"engine": "apple-" + fw, "version": "ocrmac " + getattr(om, "__version__", "1.0.1"), "settings": kw, "backend": "Apple Vision framework (OS-provided)"}


def run_rapidocr(variant, png):
    from rapidocr import RapidOCR
    from importlib.metadata import version as _v; rv = _v("rapidocr")
    params = {"Global.log_level": "error"}
    if variant.startswith("v5"):
        from rapidocr import OCRVersion, ModelType
        params.update({"Det.ocr_version": OCRVersion.PPOCRV5, "Rec.ocr_version": OCRVersion.PPOCRV5,
                       "Det.model_type": ModelType.SERVER if "server" in variant else ModelType.MOBILE,
                       "Rec.model_type": ModelType.SERVER if "server" in variant else ModelType.MOBILE})
    eng = _CACHE.get(("rapid", variant)) or _CACHE.setdefault(("rapid", variant), RapidOCR(params=params))
    out = eng(png)
    dets = []
    if out.boxes is not None:
        for b, t, s in zip(out.boxes, out.txts, out.scores):
            dets.append({"text": t, "conf": float(s), "box": _bbox(b)})
    return dets, {"engine": "rapidocr", "version": rv, "settings": {k: str(v) for k, v in params.items()}, "backend": "onnxruntime CPUExecutionProvider"}


def run_easyocr(variant, png):
    import easyocr, torch
    torch.set_num_threads(1)
    r = _CACHE.get(("easy", variant)) or _CACHE.setdefault(("easy", variant), easyocr.Reader(["en"], gpu=False, model_storage_directory=os.environ["EASYOCR_MODULE_PATH"],
                       download_enabled=os.environ.get("R10_OFFLINE", "0") != "1", verbose=False))
    res = r.readtext(png, paragraph=False)
    dets = [{"text": t, "conf": float(c), "box": _bbox(b)} for b, t, c in res]
    return dets, {"engine": "easyocr", "version": __import__("importlib.metadata").metadata.version("easyocr"), "model": "craft_mlt_25k + english_g2", "backend": "torch CPU, 1 thread"}


def run_paddle(variant, png):
    os.environ.setdefault("PADDLE_PDX_MODEL_SOURCE", "huggingface")
    import paddle
    paddle.set_device("cpu")
    from paddleocr import PaddleOCR
    from importlib.metadata import version as _v; pv = _v("paddleocr")
    names = {"v5server": ("PP-OCRv5_server_det", "PP-OCRv5_server_rec"),
             "v5mobile": ("PP-OCRv5_mobile_det", "PP-OCRv5_mobile_rec"),
             "v6medium": ("PP-OCRv6_medium_det", "PP-OCRv6_medium_rec"),
             "v6small": ("PP-OCRv6_small_det", "PP-OCRv6_small_rec"),
             "v6tiny": ("PP-OCRv6_tiny_det", "PP-OCRv6_tiny_rec")}[variant]
    kw = dict(text_detection_model_name=names[0], text_recognition_model_name=names[1],
              use_doc_orientation_classify=False, use_doc_unwarping=False, use_textline_orientation=False,
              device="cpu", cpu_threads=1, enable_mkldnn=False)
    ocr = _CACHE.get(("paddle", variant)) or _CACHE.setdefault(("paddle", variant), PaddleOCR(**kw))
    res = ocr.predict(png)
    dets = []
    for r in res:
        j = r.json["res"] if hasattr(r, "json") else r["res"]
        for t, s, b in zip(j["rec_texts"], j["rec_scores"], j["rec_polys"]):
            dets.append({"text": t, "conf": float(s), "box": _bbox(b)})
    return dets, {"engine": "paddleocr", "version": pv, "paddle": paddle.__version__, "models": names, "settings": {k: str(v) for k, v in kw.items()}, "backend": "paddle CPU (no MKLDNN on arm64), 1 thread"}


ENGINES = {"tesseract": run_tesseract, "ocrmac": run_ocrmac, "rapidocr": run_rapidocr, "easyocr": run_easyocr, "paddle": run_paddle}

def batch(eng, variant, listfile, outdir):
    """Process every PNG in listfile sequentially in one process; one JSON per input; failures recorded, never dropped."""
    os.makedirs(outdir, exist_ok=True)
    pngs = [l.strip() for l in open(listfile) if l.strip()]
    nerr = 0
    for png in pngs:
        rid = os.path.basename(png).rsplit("_", 1)[0]
        t0 = time.time(); err = None; dets = []; meta = {}
        try:
            dets, meta = ENGINES[eng](variant, png)
        except Exception:
            import traceback; err = traceback.format_exc()[-2000:]; nerr += 1
        el = time.time() - t0
        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1e6
        json.dump({"engine": eng, "variant": variant, "input": png, "region_id": rid, "elapsed_s": round(el, 3),
                   "peak_rss_mb_process": round(rss, 1), "error": err, "n": len(dets), "meta": meta, "detections": dets},
                  open(os.path.join(outdir, rid + ".json"), "w"), indent=0)
    print(f"{eng}/{variant} batch n_inputs={len(pngs)} errors={nerr} peak_rss={resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1e6:.0f}MB")


if __name__ == "__main__":
    if sys.argv[1] == "--batch":
        batch(*sys.argv[2:6]); sys.exit(0)
    eng, variant, png, out = sys.argv[1:5]
    t0 = time.time(); err = None; dets = []; meta = {}
    try:
        dets, meta = ENGINES[eng](variant, png)
    except Exception as e:  # preserved as a failure record, never dropped
        import traceback; err = traceback.format_exc()[-2000:]
    el = time.time() - t0
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1e6  # macOS: bytes -> MB
    json.dump({"engine": eng, "variant": variant, "input": png, "elapsed_s": round(el, 3), "peak_rss_mb": round(rss, 1),
               "error": err, "n": len(dets), "meta": meta, "detections": dets}, open(out, "w"), indent=0)
    print(f"{eng}/{variant} n={len(dets)} t={el:.1f}s rss={rss:.0f}MB err={'yes' if err else 'no'}")
    sys.exit(1 if err else 0)
