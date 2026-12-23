"""Ruled schedule tables from a PDF page's vector drawing (WP-PDI-26, Route C-v3 vector path).

A construction drawing's schedules (equipment, door, finish, fixture ...) are
ruled grids drawn as vector lines with the text layer inside them. The page
text alone flattens them; this module recovers each schedule as rows of
`header: value` facts, one `Unit` per schedule row, so a row's values stay
bound to its tag and its column headings.

Only pdfium is used (`pypdfium2`, already the PDF reader): the page's path
objects (form XObjects included, their matrices composed) give the stroked
axis-aligned line segments and the thin filled bars, and the text page gives
the visible characters (render modes that paint nothing are dropped) grouped
into words by their loose (font-height) boxes.

Every candidate frame is assessed against its own text before any cell is
allocated (the C-v2/C-v3 region separation, validated on invented sheets only):

* a frame is a run of at least `MIN_FULL_RULES` horizontal rules with aligned
  ends (`ALIGN_TOL`) whose two sides are ruled (`SIDE_COVERAGE`); a rule that
  overruns the family's ends still bounds its rows; interior rules are clipped
  to the frame;
* more than `MAX_CELLS` proposed cells, or fewer than two rows or columns,
  withholds the frame before allocation;
* the text must look like a schedule: rows not far taller than the words in
  them unless their text fills them (wrapped rows), regular rows (a taller row
  is explained by its number of text lines), occupied cells and rows, and at
  most `MULTILINE_CELL_FRAC_MAX` multi-line cells;
* of two overlapping accepted frames the container is withheld.

A plan's walls, grid lines and title block therefore never become a table, and
a withheld frame costs nothing: its text is still in the page unit. Spans are
cells whose separating rule is absent on `SPAN_ABSENT` of the shared edge.
The table title is the nearest text line ending within `TITLE_GAP` above it.

The first rows without a digit are the header rows; a column's header is the
path of its distinct header cells (`A / B`), its unit the last parenthesised
part. Each data row is one unit, located `schedule K row R page N`, method
`SCHEDULE_METHOD`. A page with more than `MAX_PAGE_CHARS` characters or
`MAX_PAGE_SEGMENTS` segments is not assessed (`schedule_page_too_dense`).

Scanned schedules (image regions) are not read here: the raster path (rule
masks, cell OCR with a second engine) needs engines this build does not carry.
"""

from __future__ import annotations

import bisect
import ctypes
import statistics
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from itertools import pairwise
from typing import Any, Final

import pypdfium2.raw as pdfium_c  # type: ignore[import-untyped]

__all__ = [
    "SCHEDULE_METHOD",
    "Schedule",
    "page_schedules",
    "schedule_units",
]

#: The modality of a schedule-row unit.
SCHEDULE_METHOD: Final = "pdf_vector_schedule"

SEG_MERGE_GAP: Final = 1.5
ALIGN_TOL: Final = 2.0
SIDE_COVERAGE: Final = 0.9
CONTAIN_TOL: Final = 2.0
MIN_FULL_RULES: Final = 3
MAX_CELLS: Final = 3000
PITCH_RATIO_MAX: Final = 3.5
UNIFORM_TOL: Final = 0.35
UNIFORM_FRAC: Final = 0.6
CELL_OCC_MIN: Final = 0.4
ROW_OCC_MIN: Final = 0.6
ROW_FILL_MIN: Final = 0.65
FIT_FRAC: Final = 0.8
MULTILINE_CELL_FRAC_MAX: Final = 0.5
WRAP_LINE_PITCH_MAX: Final = 2.0
SPAN_ABSENT: Final = 0.40
TITLE_GAP: Final = 30.0
MIN_RULE: Final = 8.0
AXIS_TOL: Final = 0.5
THIN_BAR: Final = 1.5
MAX_PAGE_CHARS: Final = 400_000
MAX_PAGE_SEGMENTS: Final = 400_000
MAX_FORM_DEPTH: Final = 8
_DIGITS: Final = frozenset("0123456789")
_DASHES: Final = frozenset("-\u2013\u2014 ")
#: Text render modes that paint nothing (`FPDF_TEXTRENDERMODE_INVISIBLE`, `_CLIP`).
_UNPAINTED: Final = frozenset({3, 7})

Box = tuple[float, float, float, float]
#: A rule: `(coordinate, start, end)` -- a horizontal rule's `y, x0, x1`.
Rule = tuple[float, float, float]
Matrix = tuple[float, float, float, float, float, float]
_IDENTITY: Final[Matrix] = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)


@dataclass(slots=True)
class Word:
    """A visible word in reading coordinates (points, y down)."""

    text: str
    box: Box

    @property
    def cx(self) -> float:
        return (self.box[0] + self.box[2]) / 2

    @property
    def cy(self) -> float:
        return (self.box[1] + self.box[3]) / 2

    @property
    def height(self) -> float:
        return self.box[3] - self.box[1]


@dataclass(slots=True)
class _Cell:
    box: Box
    span_from: int | None = None
    words: list[Word] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class Schedule:
    """One accepted schedule: its title, frame and cell texts (`None`: spanned from the left)."""

    title: str
    bbox: Box
    grid: tuple[tuple[str | None, ...], ...]


@dataclass(slots=True)
class _Candidate:
    bbox: Box
    reasons: list[str] = field(default_factory=list)
    grid: tuple[list[float], list[float], Callable[[float, float, float], float]] | None = None


# --- page geometry --------------------------------------------------------------------


def _compose(inner: Matrix, outer: Matrix) -> Matrix:
    a, b, c, d, e, f = inner
    oa, ob, oc, od, oe, of = outer
    return (
        a * oa + b * oc,
        a * ob + b * od,
        c * oa + d * oc,
        c * ob + d * od,
        e * oa + f * oc + oe,
        e * ob + f * od + of,
    )


def _matrix(obj: Any) -> Matrix:  # noqa: ANN401 - a pdfium page object
    m = pdfium_c.FS_MATRIX()
    if not pdfium_c.FPDFPageObj_GetMatrix(obj, m):
        return _IDENTITY
    return (float(m.a), float(m.b), float(m.c), float(m.d), float(m.e), float(m.f))


def _objects(page: Any) -> Iterator[tuple[Any, Matrix]]:  # noqa: ANN401 - a pdfium page
    """Every path object of the page with its full matrix (forms composed, depth bounded)."""
    stack: list[tuple[Any, Matrix, int]] = [
        (pdfium_c.FPDFPage_GetObject(page, i), _IDENTITY, 0)
        for i in reversed(range(pdfium_c.FPDFPage_CountObjects(page)))
    ]
    while stack:
        obj, parent, depth = stack.pop()
        kind = pdfium_c.FPDFPageObj_GetType(obj)
        if kind == pdfium_c.FPDF_PAGEOBJ_PATH:
            yield obj, parent
        elif kind == pdfium_c.FPDF_PAGEOBJ_FORM and depth < MAX_FORM_DEPTH:
            full = _compose(_matrix(obj), parent)
            count = pdfium_c.FPDFFormObj_CountObjects(obj)
            stack.extend(
                (pdfium_c.FPDFFormObj_GetObject(obj, i), full, depth + 1)
                for i in reversed(range(max(0, count)))
            )


class _Frame:
    """Page space to reading space: the dominant text angle undone, y pointing down, the
    page box's top-left corner at the origin (points)."""

    def __init__(self, quarter_turns: int, page_box: Box = (0.0, 0.0, 0.0, 0.0)) -> None:
        self.turns = quarter_turns % 4
        self.dx = self.dy = 0.0
        left, bottom, right, top = page_box
        corners = [self.point(x, y) for x in (left, right) for y in (bottom, top)]
        self.dx, self.dy = min(c[0] for c in corners), min(c[1] for c in corners)

    def point(self, x: float, y: float) -> tuple[float, float]:
        for _ in range(self.turns):  # rotate by -90 degrees per turn
            x, y = y, -x
        return x - self.dx, -y - self.dy

    def box(self, left: float, bottom: float, right: float, top: float) -> Box:
        p, q = self.point(left, bottom), self.point(right, top)
        return (min(p[0], q[0]), min(p[1], q[1]), max(p[0], q[0]), max(p[1], q[1]))


def _segments(page: Any, frame: _Frame, events: Counter[str]) -> tuple[list[Rule], list[Rule]]:  # noqa: ANN401
    """Horizontal `(y, x0, x1)` and vertical `(x, y0, y1)` rule segments in reading space."""
    hseg: list[Rule] = []
    vseg: list[Rule] = []
    fill, stroke = ctypes.c_int(), ctypes.c_int()
    px, py = ctypes.c_float(), ctypes.c_float()
    total = 0
    for obj, parent in _objects(page):
        if not pdfium_c.FPDFPath_GetDrawMode(obj, ctypes.byref(fill), ctypes.byref(stroke)):
            continue
        m = _compose(_matrix(obj), parent)
        count = pdfium_c.FPDFPath_CountSegments(obj)
        total += max(0, count)
        if total > MAX_PAGE_SEGMENTS:
            events["schedule_page_too_dense"] += 1
            return [], []
        points: list[tuple[float, float, int, bool]] = []
        for i in range(max(0, count)):
            seg = pdfium_c.FPDFPath_GetPathSegment(obj, i)
            if not pdfium_c.FPDFPathSegment_GetPoint(seg, ctypes.byref(px), ctypes.byref(py)):
                continue
            x, y = float(px.value), float(py.value)
            tx, ty = m[0] * x + m[2] * y + m[4], m[1] * x + m[3] * y + m[5]
            rx, ry = frame.point(tx, ty)
            points.append(
                (
                    rx,
                    ry,
                    int(pdfium_c.FPDFPathSegment_GetType(seg)),
                    bool(pdfium_c.FPDFPathSegment_GetClose(seg)),
                )
            )
        if stroke.value:
            _stroked(points, hseg, vseg)
        elif fill.value and points and all(p[2] != pdfium_c.FPDF_SEGMENT_BEZIERTO for p in points):
            xs, ys = [p[0] for p in points], [p[1] for p in points]
            w, h = max(xs) - min(xs), max(ys) - min(ys)
            if h < THIN_BAR and w > MIN_RULE:
                hseg.append(((min(ys) + max(ys)) / 2, min(xs), max(xs)))
            elif w < THIN_BAR and h > MIN_RULE:
                vseg.append(((min(xs) + max(xs)) / 2, min(ys), max(ys)))
    return hseg, vseg


def _stroked(
    points: list[tuple[float, float, int, bool]], hseg: list[Rule], vseg: list[Rule]
) -> None:
    """The axis-aligned straight pieces of a stroked path (closing pieces included)."""
    start: tuple[float, float] | None = None
    last: tuple[float, float] | None = None
    for x, y, kind, closes in points:
        if kind == pdfium_c.FPDF_SEGMENT_MOVETO:
            start = last = (x, y)
            continue
        if kind == pdfium_c.FPDF_SEGMENT_LINETO and last is not None:
            _line(last, (x, y), hseg, vseg)
        last = (x, y)
        if closes and start is not None:
            _line(last, start, hseg, vseg)
            last = start


def _line(
    p: tuple[float, float], q: tuple[float, float], hseg: list[Rule], vseg: list[Rule]
) -> None:
    if abs(p[1] - q[1]) < AXIS_TOL and abs(p[0] - q[0]) > MIN_RULE:
        hseg.append(((p[1] + q[1]) / 2, min(p[0], q[0]), max(p[0], q[0])))
    elif abs(p[0] - q[0]) < AXIS_TOL and abs(p[1] - q[1]) > MIN_RULE:
        vseg.append(((p[0] + q[0]) / 2, min(p[1], q[1]), max(p[1], q[1])))


def _quarter_turns(textpage: Any, count: int) -> int:  # noqa: ANN401 - a pdfium text page
    """The dominant writing direction, in clockwise quarter turns that make it left-to-right.

    Measured from successive characters' origins (`+x` 0, `+y` 1, `-x` 2, `-y` 3);
    a character angle alone does not say which way a turned page reads.
    """
    votes: Counter[int] = Counter()
    x, y = ctypes.c_double(), ctypes.c_double()
    last: tuple[float, float] | None = None
    for i in range(min(count, 20_000)):
        code = int(pdfium_c.FPDFText_GetUnicode(textpage, i))
        if code == 0 or chr(code).isspace() or pdfium_c.FPDFText_IsGenerated(textpage, i) == 1:
            last = None
            continue
        if not pdfium_c.FPDFText_GetCharOrigin(textpage, i, ctypes.byref(x), ctypes.byref(y)):
            last = None
            continue
        here = (float(x.value), float(y.value))
        if last is not None:
            dx, dy = here[0] - last[0], here[1] - last[1]
            if max(abs(dx), abs(dy)) > 0.1:
                if abs(dx) >= abs(dy):
                    votes[0 if dx > 0 else 2] += 1
                else:
                    votes[1 if dy > 0 else 3] += 1
        last = here
    return votes.most_common(1)[0][0] if votes else 0


def _words(textpage: Any, count: int, frame: _Frame) -> list[Word]:  # noqa: ANN401
    """Visible words: characters joined until a space, a generated break or a jump."""
    words: list[Word] = []
    text: list[str] = []
    box: list[float] = []
    left, right, bottom, top = (
        ctypes.c_double(),
        ctypes.c_double(),
        ctypes.c_double(),
        ctypes.c_double(),
    )
    rect = pdfium_c.FS_RECTF()

    def flush() -> None:
        if text:
            words.append(Word("".join(text), (box[0], box[1], box[2], box[3])))
            text.clear()

    for i in range(count):
        code = int(pdfium_c.FPDFText_GetUnicode(textpage, i))
        if code == 0 or pdfium_c.FPDFText_IsGenerated(textpage, i) == 1:
            flush()
            continue
        char = chr(code) if code < 0x110000 else ""
        if not char or char.isspace():
            flush()
            continue
        obj = pdfium_c.FPDFText_GetTextObject(textpage, i)
        if obj and int(pdfium_c.FPDFTextObj_GetTextRenderMode(obj)) in _UNPAINTED:
            flush()
            continue
        if pdfium_c.FPDFText_GetLooseCharBox(textpage, i, rect):
            cb = frame.box(float(rect.left), float(rect.bottom), float(rect.right), float(rect.top))
        elif pdfium_c.FPDFText_GetCharBox(
            textpage,
            i,
            ctypes.byref(left),
            ctypes.byref(right),
            ctypes.byref(bottom),
            ctypes.byref(top),
        ):
            cb = frame.box(left.value, bottom.value, right.value, top.value)
        else:
            flush()
            continue
        if text:
            h = max(box[3] - box[1], cb[3] - cb[1], 1e-6)
            same_line = abs((cb[1] + cb[3]) / 2 - (box[1] + box[3]) / 2) <= 0.5 * h
            near = -0.5 * h <= cb[0] - box[2] <= 0.25 * h
            if not (same_line and near):
                flush()
        if text:
            box[:] = [
                min(box[0], cb[0]),
                min(box[1], cb[1]),
                max(box[2], cb[2]),
                max(box[3], cb[3]),
            ]
        else:
            box[:] = list(cb)
        text.append(char)
    flush()
    return words


# --- frames, assessment and cells -------------------------------------------------------


def _merge(segs: list[Rule]) -> list[Rule]:
    """Collinear segments (within 0.5 pt) merged where they overlap or nearly touch."""
    groups: list[list[Rule]] = []
    for seg in sorted(segs):
        if groups and seg[0] - groups[-1][-1][0] <= 0.5:
            groups[-1].append(seg)
        else:
            groups.append([seg])
    out: list[Rule] = []
    for group in groups:
        coord = sum(g[0] for g in group) / len(group)
        current: list[float] | None = None
        for _, a, b in sorted(group, key=lambda g: (g[1], g[2])):
            if current is not None and a <= current[2] + SEG_MERGE_GAP:
                current[2] = max(current[2], b)
            else:
                if current is not None:
                    out.append((current[0], current[1], current[2]))
                current = [coord, a, b]
        if current is not None:
            out.append((current[0], current[1], current[2]))
    return out


def _coverage(rules: list[Rule], c: float, a: float, b: float, tol: float = 1.5) -> float:
    """The fraction of `[a, b]` covered by rules at coordinate `c` (within `tol`)."""
    spans = sorted(
        (max(a, s0), min(b, s1)) for cc, s0, s1 in rules if abs(cc - c) <= tol and s1 > a and s0 < b
    )
    total, cursor = 0.0, a
    for s0, s1 in spans:
        if s1 > cursor:
            total += s1 - max(s0, cursor)
            cursor = s1
    return total / max(1e-6, b - a)


def _cluster(values: list[float], tol: float = 1.0) -> list[float]:
    groups: list[list[float]] = []
    for v in sorted(values):
        if groups and v - groups[-1][-1] <= tol:
            groups[-1].append(v)
        else:
            groups.append([v])
    return [sum(g) / len(g) for g in groups]


def _frames(horizontal: list[Rule], vertical_rules: list[Rule]) -> list[Box]:
    families: list[tuple[float, float, list[float]]] = []
    for y, x0, x1 in sorted(horizontal, key=lambda r: (r[1], r[2], r[0])):
        for fx0, fx1, fys in families:
            if abs(fx0 - x0) <= ALIGN_TOL and abs(fx1 - x1) <= ALIGN_TOL:
                fys.append(y)
                break
        else:
            families.append((x0, x1, [y]))
    frames: list[Box] = []
    for xa, xb, fys in families:
        if len(fys) >= 2:
            fys = fys + [
                y
                for y, x0, x1 in horizontal
                if x0 < xa - ALIGN_TOL
                and x1 > xb + ALIGN_TOL
                and _coverage(horizontal, y, xa, xb, 0.5) >= 0.98
                and min(abs(y - q) for q in fys) > 1.0
            ]
        ys = _cluster(fys)
        if len(ys) < MIN_FULL_RULES:
            continue
        run = [ys[0]]
        for y0, y1 in pairwise(ys):
            if (
                _coverage(vertical_rules, xa, y0, y1) >= SIDE_COVERAGE
                and _coverage(vertical_rules, xb, y0, y1) >= SIDE_COVERAGE
            ):
                run.append(y1)
            else:
                if len(run) >= MIN_FULL_RULES:
                    frames.append((xa, run[0], xb, run[-1]))
                run = [y1]
        if len(run) >= MIN_FULL_RULES:
            frames.append((xa, run[0], xb, run[-1]))
    return sorted(frames, key=lambda r: (r[1], r[0]))


def _assess(
    frame: Box, horizontal: list[Rule], vertical_rules: list[Rule], words: list[Word]
) -> _Candidate:
    xa, ya, xb, yb = frame
    cand = _Candidate(frame)
    inner_h = [
        (r[0], max(r[1], xa), min(r[2], xb))
        for r in horizontal
        if ya - CONTAIN_TOL <= r[0] <= yb + CONTAIN_TOL
    ]
    inner_h = [r for r in inner_h if r[2] - r[1] > MIN_RULE]
    inner_v = [
        (r[0], max(r[1], ya), min(r[2], yb))
        for r in vertical_rules
        if xa + CONTAIN_TOL < r[0] < xb - CONTAIN_TOL
        and r[2] > ya + CONTAIN_TOL
        and r[1] < yb - CONTAIN_TOL
    ]
    inner_v = [r for r in inner_v if r[2] - r[1] >= 0.25 * (yb - ya)]
    rys = _cluster([ya, yb] + [r[0] for r in inner_h if ya + CONTAIN_TOL < r[0] < yb - CONTAIN_TOL])
    rxs = _cluster([xa, xb] + [r[0] for r in inner_v])
    nr, nc = len(rys) - 1, len(rxs) - 1
    if nr * nc > MAX_CELLS:
        cand.reasons.append("oversized_before_allocation")
        return cand
    if nr < 2 or nc < 2:
        cand.reasons.append("too_few_rows_or_cols")
        return cand
    inside = [w for w in words if xa < w.cx < xb and ya < w.cy < yb]
    if not inside:
        cand.reasons.append("no_text")
        return cand
    wh = statistics.median(w.height for w in inside)
    hs = [b - a for a, b in pairwise(rys)]
    pitch = statistics.median(hs)
    occ: dict[tuple[int, int], list[float]] = {}
    ext: dict[tuple[int, int], list[float]] = {}
    for w in inside:
        r = min(nr - 1, max(0, bisect.bisect_right(rys, w.cy) - 1))
        c = min(nc - 1, max(0, bisect.bisect_right(rxs, w.cx) - 1))
        occ.setdefault((r, c), []).append(w.cy)
        e = ext.setdefault((r, c), [w.box[1], w.box[3]])
        e[0], e[1] = min(e[0], w.box[1]), max(e[1], w.box[3])
    fill = [
        max((ext[(r, c)][1] - ext[(r, c)][0] for c in range(nc) if (r, c) in ext), default=0.0)
        / max(hs[r], 1e-6)
        for r in range(nr)
    ]
    fit = sum(1 for r in range(nr) if hs[r] <= PITCH_RATIO_MAX * wh or fill[r] >= ROW_FILL_MIN) / nr
    if fit < FIT_FRAC:
        cand.reasons.append("row_pitch_large_vs_text")
    lines_in = [
        max((len(_cluster(occ[(r, c)], 0.6 * wh)) for c in range(nc) if (r, c) in occ), default=1)
        for r in range(nr)
    ]
    single = [hs[r] for r in range(nr) if lines_in[r] == 1]
    base = statistics.median(single) if single else pitch
    regular = (
        sum(
            1
            for r in range(nr)
            if abs(hs[r] - base) <= UNIFORM_TOL * base
            or (
                hs[r] > base
                and lines_in[r] >= 2
                and hs[r] <= base + (lines_in[r] - 1) * WRAP_LINE_PITCH_MAX * wh
            )
        )
        / nr
    )
    if regular < UNIFORM_FRAC:
        cand.reasons.append("irregular_rows")
    if len(occ) / (nr * nc) < CELL_OCC_MIN:
        cand.reasons.append("low_cell_occupancy")
    if (
        sum(1 for r in range(nr) if sum(1 for c in range(nc) if (r, c) in occ) >= 2) / nr
        < ROW_OCC_MIN
    ):
        cand.reasons.append("low_row_occupancy")
    lines = [len(_cluster(v, 0.6 * wh)) for v in occ.values()]
    if sum(1 for n in lines if n > 1) / len(lines) > MULTILINE_CELL_FRAC_MAX:
        cand.reasons.append("multi_line_cells")
    if cand.reasons:
        return cand
    # Every run on a column line counts here, however short: a band or a spanned note cuts the rule,
    # and the short run beside it still separates its row's cells.
    sides = [
        r
        for r in vertical_rules
        if r[2] > ya and r[1] < yb and any(abs(r[0] - x) <= 1.5 for x in rxs)
    ]

    def vertical(x: float, y0: float, y1: float) -> float:
        return _coverage(sides, x, y0, y1, 1.0)

    cand.grid = (rys, rxs, vertical)
    return cand


def _overlap(a: Box, b: Box) -> bool:
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def _area(a: Box) -> float:
    return (a[2] - a[0]) * (a[3] - a[1])


def _cells(
    rys: list[float],
    rxs: list[float],
    vertical: Callable[[float, float, float], float],
    words: list[Word],
) -> list[list[_Cell]]:
    nr, nc = len(rys) - 1, len(rxs) - 1
    grid = [[_Cell((rxs[c], rys[r], rxs[c + 1], rys[r + 1])) for c in range(nc)] for r in range(nr)]
    for r in range(nr):
        for c in range(1, nc):
            if vertical(rxs[c], rys[r], rys[r + 1]) < 1 - SPAN_ABSENT:
                left = grid[r][c - 1]
                grid[r][c].span_from = left.span_from if left.span_from is not None else c - 1
    for w in words:
        r = bisect.bisect_right(rys, w.cy) - 1
        c = bisect.bisect_right(rxs, w.cx) - 1
        if 0 <= r < nr and 0 <= c < nc:
            cell = grid[r][c]
            owner = grid[r][cell.span_from] if cell.span_from is not None else cell
            owner.words.append(w)
    return grid


def _cell_text(words: list[Word]) -> str:
    """Lines by vertical-centre proximity, top-down; words left to right; a dash run kept whole."""
    lines: list[tuple[float, float, list[Word]]] = []
    for w in sorted(words, key=lambda w: w.cy):
        if lines and abs(w.cy - lines[-1][0]) <= 0.5 * min(max(w.height, 1e-6), lines[-1][1]):
            lines[-1][2].append(w)
        else:
            lines.append((w.cy, max(w.height, 1e-6), [w]))
    text = " ".join(" ".join(x.text for x in sorted(ln[2], key=lambda x: x.box[0])) for ln in lines)
    text = " ".join(text.split())
    if text and set(text) <= _DASHES:
        text = text.replace(" ", "")
    return text


def _lines(words: list[Word]) -> list[tuple[str, Box]]:
    if not words:
        return []
    ordered = sorted(words, key=lambda w: (w.cy, w.box[0]))
    tol = statistics.median(w.height for w in ordered) * 0.5
    groups: list[list[Word]] = []
    centre = 0.0
    for w in ordered:
        if groups and abs(w.cy - centre) <= tol:
            groups[-1].append(w)
            centre = (centre * (len(groups[-1]) - 1) + w.cy) / len(groups[-1])
        else:
            groups.append([w])
            centre = w.cy
    out = []
    for g in groups:
        g.sort(key=lambda w: w.box[0])
        box = (
            min(w.box[0] for w in g),
            min(w.box[1] for w in g),
            max(w.box[2] for w in g),
            max(w.box[3] for w in g),
        )
        out.append((" ".join(w.text for w in g), box))
    return out


def _title(frame: Box, words: list[Word]) -> str:
    above = [
        w
        for w in words
        if w.box[3] <= frame[1] + 1
        and frame[1] - w.box[3] <= TITLE_GAP
        and w.box[2] > frame[0]
        and w.box[0] < frame[2]
    ]
    lines = sorted(_lines(above), key=lambda ln: frame[1] - ln[1][3])
    return lines[0][0] if lines else ""


def page_schedules(page: Any, textpage: Any, events: Counter[str] | None = None) -> list[Schedule]:  # noqa: ANN401
    """The accepted schedules of one pdfium page (raw handles), top to bottom."""
    events = events if events is not None else Counter()
    count = int(pdfium_c.FPDFText_CountChars(textpage))
    if count <= 0:
        return []
    if count > MAX_PAGE_CHARS:
        events["schedule_page_too_dense"] += 1
        return []
    rect = pdfium_c.FS_RECTF()
    page_box: Box = (0.0, 0.0, 0.0, 0.0)
    if pdfium_c.FPDF_GetPageBoundingBox(page, rect):
        page_box = (float(rect.left), float(rect.bottom), float(rect.right), float(rect.top))
    frame = _Frame(_quarter_turns(textpage, count), page_box)
    hseg, vseg = _segments(page, frame, events)
    if len(hseg) < MIN_FULL_RULES or len(vseg) < 2:
        return []
    words = _words(textpage, count, frame)
    horizontal = _merge([(y, x0, x1) for y, x0, x1 in hseg])
    vertical_rules = _merge([(x, y0, y1) for x, y0, y1 in vseg])
    candidates = [
        _assess(f, horizontal, vertical_rules, words) for f in _frames(horizontal, vertical_rules)
    ]
    accepted = [c for c in candidates if c.grid is not None]
    for a in accepted:
        if any(
            b is not a
            and b.grid is not None
            and _overlap(a.bbox, b.bbox)
            and _area(a.bbox) > _area(b.bbox)
            for b in accepted
        ):
            a.reasons.append("contains_accepted_candidate")
    schedules: list[Schedule] = []
    in_grid: set[int] = set()
    for cand in candidates:
        if cand.grid is None or cand.reasons:
            if cand.reasons:
                events["schedule_candidates_withheld"] += 1
            continue
        rys, rxs, vertical = cand.grid
        xa, ya, xb, yb = cand.bbox
        inside = [w for w in words if xa <= w.cx <= xb and ya <= w.cy <= yb]
        in_grid |= {id(w) for w in inside}
        grid = _cells(rys, rxs, vertical, inside)
        schedules.append(
            Schedule(
                title="",
                bbox=cand.bbox,
                grid=tuple(
                    tuple(None if c.span_from is not None else _cell_text(c.words) for c in row)
                    for row in grid
                ),
            )
        )
    outside = [w for w in words if id(w) not in in_grid]
    schedules = [Schedule(_title(s.bbox, outside), s.bbox, s.grid) for s in schedules]
    events["schedule_tables"] += len(schedules)
    return schedules


# --- facts ------------------------------------------------------------------------------


def _is_data_row(row: tuple[str | None, ...]) -> bool:
    return bool(row and row[0]) and any(
        c is not None and any(ch in _DIGITS for ch in c) for c in row[1:]
    )


def _resolved(grid: tuple[tuple[str | None, ...], ...], header_rows: int) -> list[list[str]]:
    """Spanned cells take the value of the cell to the left that they extend, never one from above.

    `None` means only that the vertical rule on the left is missing. A data-row span that starts
    in the key column stays empty: it is the row's key, not a value of every column.
    """
    width = max(len(r) for r in grid)
    val = [[""] * width for _ in grid]
    for i, row in enumerate(grid):
        for j in range(width):
            cell = row[j] if j < len(row) else None
            if cell is None:
                if j > 1 or (j == 1 and i < header_rows):
                    val[i][j] = val[i][j - 1]
            else:
                val[i][j] = cell
    return val


def _rows(schedule: Schedule) -> list[tuple[str, list[tuple[str, str]]]]:
    """`(row key, [(header path with unit, value)])` for each data row."""
    grid = schedule.grid
    header_rows = next((i for i, r in enumerate(grid) if _is_data_row(r)), len(grid))
    if header_rows >= len(grid):
        return []
    val = _resolved(grid, header_rows)
    headers: list[str] = []
    for j in range(len(val[0])):
        parts: list[str] = []
        for i in range(header_rows):
            if val[i][j] and (not parts or parts[-1] != val[i][j]):
                parts.append(val[i][j])
        headers.append(" / ".join(parts) if parts else f"column {j + 1}")
    out = []
    for i in range(header_rows, len(val)):
        key = val[i][0]
        if not key:
            continue
        out.append((key, [(headers[j], val[i][j]) for j in range(1, len(val[i])) if val[i][j]]))
    return out


def schedule_units(page_number: int, schedules: list[Schedule]) -> list[tuple[str, str]]:
    """`(locator, text)` per schedule row: `schedule K row R page N` (`unit_page` reads N)."""
    units = []
    for k, schedule in enumerate(schedules, start=1):
        title = schedule.title or f"schedule {k}"
        for r, (key, facts) in enumerate(_rows(schedule), start=1):
            body = "; ".join(f"{h}: {v}" for h, v in facts)
            units.append((f"schedule {k} row {r} page {page_number}", f"{title} | {key} | {body}"))
    return units
