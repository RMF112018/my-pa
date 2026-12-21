"""Shared vocabulary, normalisation and source classification for the R14 private demonstration.
Nothing here encodes an answer: only construction vocabulary, unit tables and path-to-issue rules."""
import hashlib, os, re

PROJECT = 'P250357'
PROJECT_ALIASES = {'p250357', 'tbrr', 'tbr residences', 'tbr', 'boca raton residences', 'the boca raton residences', 'tbr residential'}

# issue lineage (ordered); assigned from the authorized path only
ISSUES = [
    ('ISS-50CD', '50% CD permit set', '2026-05-01', 50),
    ('ISS-70CD', '70% CD', '2026-08-24', 70),
    ('ISS-FENCE-0820', 'Construction fence drafts 2026-08-20', '2026-08-20', 69),
    ('ISS-90CD', '90% CD', '2026-10-05', 90),
    ('ISS-90CD-CONSUMED', '90% CD consumed model 2026-12-01', '2026-12-01', 91),
    ('ISS-OTHER', 'other authorized document (issue not stated in path)', None, 0),
    ('ISS-UNRESOLVED', 'authorized path states conflicting CD issues (R15: fail closed)', None, 0),
]
ISSUE_DATE = {i[0]: i[2] for i in ISSUES}
ISSUE_ORDER = {i[0]: i[3] for i in ISSUES}
ISSUE_LABEL = {i[0]: i[1] for i in ISSUES}


def issue_of(path):
    p = path.replace('\\', '/')
    if 'Consumed_selected' in p: return 'ISS-90CD-CONSUMED'
    if 'Construction Fence_Draft' in p: return 'ISS-FENCE-0820'
    if '50% CD' in p or '50%CD' in p or 'Permit Set' in p and '/50' in p: return 'ISS-50CD'
    if '70% CD' in p or '70%CD' in p or '70CD' in p or '2026.08.24_70% CD Set' in p: return 'ISS-70CD'
    if '90% CD' in p or '90CD' in p: return 'ISS-90CD'
    return 'ISS-OTHER'


DISCIPLINES = [
    ('FP', r'FIRE PROTECTION|FIRE_PROTECTION|/FP'), ('FA', r'FIRE ALARM'), ('ARCH', r'Architecture|_GS 90% CDs|ARC/'),
    ('CAD-FENCE', r'CON FENCE|Construction Fence'), ('ELEC', r'ELECTRICAL|LIGHTING|Temp Riser|Temporary Power'),
    ('MECH', r'MECHANICAL|AHU|Mechanical'), ('PLUMB', r'PLUMBING|FUEL'), ('STRUCT', r'Structur|STRICTURAL'),
    ('CIVIL', r'CIVIL'), ('LANDSCAPE', r'Landscape'), ('GEO-ENV', r'Langan|Groundwater|Soil'),
    ('TECH', r'Technology|TELECOM|SECURITY|Security|Telecom|AV\.pdf'), ('LIFE-SAFETY', r'Life safety|FPLS'),
    ('VT', r'Elevator'), ('KITCHEN', r'Kitchen|FOOD SERVICE'), ('AQUATICS', r'Aquatics|Spa Design'),
    ('ACOUSTIC', r'Acoustic'), ('ENVELOPE', r'glazing|Waterproofing|WP Narrative'), ('GENERAL', r'GENERAL|RENDERINGS'),
]


def discipline_of(path):
    for d, rx in DISCIPLINES:
        if re.search(rx, path, re.I): return d
    return 'OTHER'


def modality_of(path):
    e = path.lower().rsplit('.', 1)[-1]
    return {'pdf': 'PDF', 'dwg': 'DWG', 'rvt': 'RVT', 'ifc': 'IFC'}.get(e, e.upper())


def sha256_file(p):
    h = hashlib.sha256()
    with open(p, 'rb') as f:
        for b in iter(lambda: f.read(1 << 20), b''): h.update(b)
    return h.hexdigest()


# ---- units (raw preserved separately; normalisation is a lookup, never a conversion of design values) ----
UNIT_ALIASES = {
    'GPM': 'gpm', 'GMP': 'gpm?', 'PSI': 'psi', 'PSIG': 'psi', 'LBS': 'lb', 'RPM': 'rpm', 'HP': 'hp', 'BHP': 'bhp',
    'V': 'V', 'VOLT': 'V', 'VOLTS': 'V', 'VOLTZ': 'V?', 'PH': 'phase', 'PHASE': 'phase', 'HZ': 'Hz', 'KW': 'kW', 'KVA': 'kVA',
    'GAL': 'gal', 'GALLONS': 'gal', 'MBH': 'MBH', 'CFM': 'cfm', 'FPM': 'fpm', 'PSF': 'psf', 'KSI': 'ksi', 'FT': 'ft',
    'BAR': 'bar', 'LB': 'lb', 'TON': 'ton', 'TONS': 'ton', 'A': 'A', 'AMP': 'A', 'AMPS': 'A', 'NAVD': 'ft NAVD88',
}
HEADER_WORDS = set(UNIT_ALIASES) | {
    'MARK', 'TAG', 'MANUFACTURER', 'MANUFACTURE', 'MODEL', 'DESCRIPTION', 'FINISH', 'COLOR', 'LOCATION', 'ROOM', 'NAME',
    'FLOOR', 'BASE', 'WALL', 'WALLS', 'CEILING', 'TYPE', 'REMARKS', 'NOTES', 'SIZE', 'QTY', 'MATERIAL', 'PRODUCT', 'CODE',
    'UNIT', 'UNITS', 'SERIES', 'CAPACITY', 'SPEED', 'VOLTAGE', 'NUMBER', 'NO.', 'LEVEL', 'AREA', 'COMMENTS', 'SUPPLIER',
    'STYLE', 'DIMENSIONS', 'MOUNTING', 'HEIGHT', 'WIDTH', 'DEPTH', 'APPLIANCE', 'APPLIANCES', 'ITEM', 'LABEL',
    'SPECIFICATION', 'FINISH/COLOR', 'CONTACT', 'DESCRIPTION'}
LABEL_WORDS = {'MODEL', 'MANUFACTURE', 'MANUFACTURER', 'ENGINE', 'MOTOR', 'DRIVER', 'CONTROLLER', 'TYPE', 'SERIES',
               'COLOR', 'FINISH', 'PRODUCT', 'SIZE', 'LOCATION', 'NOTE', 'REMARKS', 'MATERIAL', 'SUPPLIER', 'STYLE'}
HEADING_RX = re.compile(r'\b(INFORMATION|SCHEDULE|LEGEND|NOTES|DETAILS?|PLAN|ELEVATIONS?|KEY|TYPES?|FINISH(ES)?|SCHEMATIC|DIAGRAM|SECTIONS?)\b')
QTY_RX = re.compile(r'(?<![\w.])(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)\s*(' + '|'.join(sorted((re.escape(u) for u in UNIT_ALIASES if len(u) > 1), key=len, reverse=True)) + r')\b', re.I)
CODE_RX = re.compile(r'(?<![\w.-])([A-Z]{1,3}-\d{1,3}[A-Z]?)(?![\w.])')
SHEET_RX = re.compile(r'^(?:[A-Z]{1,3}-?\d{1,3}\.\d{1,3}[A-Z]?|[A-Z]{1,3}-\d{3}[A-Z]?|[A-Z]{1,2}\d{3}|[A-Z]{1,3}-\d\.\d{2}[A-Z]?)$')
PLACEHOLDER_RX = re.compile(r'^X{3,}$|\bX{3,}\b|\bTBD\b|\bT\.B\.D\.?\b', re.I)


def norm_text(t):
    t = t.replace('\u00bd', ' 1/2').replace('\u2019', "'").replace('\u2018', "'").replace('\u201c', '"').replace('\u201d', '"')
    return re.sub(r'\s+', ' ', t).strip()


def norm_key(t):
    return re.sub(r'[^a-z0-9]+', ' ', norm_text(t).lower()).strip()


def norm_number(s):
    s = s.replace(',', '')
    try:
        v = float(s)
        return str(int(v)) if v.is_integer() else repr(v)
    except ValueError:
        return None


def norm_unit(u):
    return UNIT_ALIASES.get(u.upper().rstrip('.'), u.lower())


# exclusive classes: an attribute group whose members cannot all be true for a single item
EXCLUSIVE = {
    'driver': {'electric': re.compile(r'\bELECTRIC(AL)?\b|\bMOTOR\b|\b\d+\s*V\b|VOLT', re.I),
               'diesel': re.compile(r'\bDIESEL\b|\bENGINE\b|\bBHP\b', re.I)},
}

# construction vocabulary expansion used to turn a question into retrieval terms (not answers)
LEXICON = {
    'fire pump': ['FIRE PUMP', 'GPM', 'PSI', 'RPM', 'HP', 'VOLTZ', 'PHASE', 'MODEL', 'MANUFACTURE', 'ENGINE', 'CONTROLLER', 'ELECTRIC'],
    'pump': ['PUMP', 'GPM', 'PSI'], 'driver': ['ELECTRIC', 'ELECTRICAL', 'DIESEL', 'ENGINE', 'HP', 'BHP', 'VOLTZ', 'PHASE', 'MOTOR'],
    'procurement': ['MODEL', 'MANUFACTURE', 'MANUFACTURER'], 'jockey': ['JOCKEY PUMP', 'GPM', 'PSI', 'MODEL'],
    'standpipe': ['STANDPIPE', 'GPM', 'MANIFOLD', 'GMP'], 'demand': ['GPM', 'GMP', 'TOTAL'],
    'criteria': ['GPM', 'PSI', 'RPM', 'HP'], 'duty': ['GPM', 'PSI'],
    'finish': ['FINISH', 'PT', 'PAINT', 'COLOR', 'MANUFACTURER'], 'floor': ['FLOOR', 'FLOORING', 'TILE', 'T-'],
    'material': ['MATERIAL', 'TILE', 'FINISH', 'PRODUCT'], 'unit type': ['UNIT', 'TYPE', 'UNITS'], 'unit': ['UNIT', 'TYPE'],
    'screening': ['SCREENING', 'LANDSCAPE', 'TEMPORARY'], 'fence': ['FENCE', 'FENCING', 'CONSTRUCTION FENCE'],
    'quantity': ['SCALE', 'LENGTH'], 'concrete': ['CONCRETE', 'PSI', "F'C", 'FC', 'STRENGTH'],
    'construction type': ['CONSTRUCTION TYPE', 'TYPE I', 'TYPE II', 'NFPA', '13', 'SPRINKLER'], 'sprinkler': ['SPRINKLER', 'NFPA', 'SPRINKLERED'],
    'elevator': ['ELEVATOR', 'CAPACITY', 'SPEED', 'FPM', 'LBS'], 'water heater': ['WATER HEATER', 'GAL', 'GALLONS', 'MBH', 'WH-'],
    'groundwater': ['GROUNDWATER', 'ELEVATION', 'NAVD', 'FT'], 'voltage': ['VOLT', 'V', 'PHASE', '480', '208'],
    'model element': ['ELEMENT'], 'room': ['ROOM'],
}


HOMOGLYPHS = str.maketrans({'\u0417': '3', '\u0420': 'P', '\u0410': 'A', '\u0412': 'B', '\u0415': 'E', '\u041a': 'K', '\u041c': 'M', '\u041d': 'H',
                            '\u041e': 'O', '\u0421': 'C', '\u0422': 'T', '\u0425': 'X', '\u0430': 'a', '\u0435': 'e', '\u043e': 'o', '\u0440': 'p',
                            '\u0441': 'c', '\u0445': 'x', '\u0142': 'l', '\u0406': 'I', '\u0456': 'i'})


def deconfuse(t):
    """normalized reading only (raw is always kept separately): map Cyrillic/Latin-extended look-alikes to ASCII"""
    return t.translate(HOMOGLYPHS)


PII_RX = re.compile(r'[\w.+-]+@[\w-]+\.[\w.]+|\(?\b\d{3}\)?[ .-]\d{3}[ .-]\d{4}\b')


def has_pii(t):
    return bool(PII_RX.search(t or ''))


def redact(t):
    return PII_RX.sub('[redacted-contact]', t or '')


SHEETREF_RX = re.compile(r'^(FP|FA|A|M|E|P|S|C|L|LS|DI|ID|T|EL|PL|ME|MP)-\d{3}[A-Z]?$')


# ---- R15: memberships, scope vocabulary, parser identity ----
SPECIFIC_ISSUES = [i[0] for i in ISSUES if i[0] != 'ISS-OTHER']


def resolve_memberships(paths):
    """Membership of one byte-identical source = the set of (issue, discipline, label) stated by its authorized pin paths.
    An alias whose path states no issue (ISS-OTHER) adds no issue claim when another alias states one; it is kept as a
    location only. Two aliases stating different specific issues are two simultaneous legitimate memberships."""
    out = set()
    for p in paths:
        out.add((issue_claim(p), discipline_of(p), os.path.basename(p.replace('\\', '/'))))
    stated = {m for m in out if m[0] != 'ISS-OTHER'}
    if stated:
        out = stated
    # one membership per (issue, discipline); label = first sorted
    best = {}
    for m in sorted(out):
        best.setdefault((m[0], m[1]), m)
    return sorted(best.values())


# R16 (D01): also '70 CD' / '90 CDs' with a space and no percent sign (R15 missed '70 CD Permit Set' filed in a 90% folder)
CD_TOKEN_RX = re.compile(r'(?<![0-9])(50|70|90)\s*%\s*CDs?(?![A-Za-z])|(?<![0-9])(50|70|90)\s*CDs?(?![A-Za-z])')


def issue_claim(path):
    """issue stated by one authorized path; a path whose folder and file name state DIFFERENT CD issues (e.g. a 70% CD
    review filed in the 90% CD folder) is contradictory metadata -> ISS-UNRESOLVED (never silently resolved). Named
    dated drafts and the consumed model keep their established precedence."""
    i = issue_of(path)
    if i in ('ISS-FENCE-0820', 'ISS-90CD-CONSUMED'): return i
    toks = {(m.group(1) or m.group(2)) for m in CD_TOKEN_RX.finditer(path.replace('\\', '/'))}
    if len(toks) > 1: return 'ISS-UNRESOLVED'
    return i


# a discipline word constrains scope only when it qualifies a document noun ("90% plumbing set", "electrical sheets");
# "landscape screening" or "fire pump" do not.
SCOPE_DISCIPLINES = [
    ('FP', r'fire[ -]protection'), ('FA', r'fire[ -]alarm'), ('PLUMB', r'plumbing'), ('ELEC', r'electrical'),
    ('STRUCT', r'structural'), ('MECH', r'mechanical'), ('ARCH', r'architectur(?:e|al)'), ('CIVIL', r'civil'),
    ('LANDSCAPE', r'landscape'), ('LIFE-SAFETY', r'life[ -]safety'), ('TECH', r'technology|telecom|security'),
]
DOC_NOUNS = r'(?:set|sets|sheets?|drawings?|plans?|package|packages|narrative|documents?|model|models|schedules?|specifications?|discipline)'
MONTH_YEAR_RX = re.compile(r'\b(January|February|March|April|May|June|July|August|September|October|November|December)\s+(\d{4})\b', re.I)


_ANY_DISC = '(?:' + '|'.join(rx for _, rx in SCOPE_DISCIPLINES) + ')'
_DISC_LIST_RX = re.compile(r'\b(' + _ANY_DISC + r'(?:\s*(?:,|and|&|or|/)\s*' + _ANY_DISC + r')*)\s+(?:\w+\s+)?' + DOC_NOUNS + r'\b')


def parse_scope_disciplines(q):
    """R16 (D01): a coordinated list of disciplines qualifying one document noun ("plumbing and electrical sets") scopes to
    every listed discipline; a single discipline word still needs a document noun."""
    ql = q.lower(); out = []
    for m in _DISC_LIST_RX.finditer(ql):
        for d, rx in SCOPE_DISCIPLINES:
            if re.search(r'\b(?:' + rx + r')\b', m.group(1)) and d not in out:
                out.append(d)
    return out


# ---- R16 (D01): issue cutoffs ("as of DATE") vs document dates ("dated DATE", "December 2025 figures") ----
MONTHS = {m: i + 1 for i, m in enumerate(['january', 'february', 'march', 'april', 'may', 'june', 'july', 'august', 'september', 'october', 'november', 'december'])}
ASOF_RX = re.compile(r'\bas\s+of\b\s*', re.I)
_DATE_FORMS = [
    ('iso', re.compile(r'(\d{4})-(\d{1,2})-(\d{1,2})\b')),
    ('us', re.compile(r'(\d{1,2})/(\d{1,2})/(\d{4})\b')),
    ('long', re.compile(r'(' + '|'.join(MONTHS) + r')\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})\b', re.I)),
    ('month_year', re.compile(r'(' + '|'.join(MONTHS) + r')\.?,?\s+(\d{4})\b', re.I)),
]


def parse_date_at(text):
    """(iso_date | None, error | None, consumed_chars) for a date at the start of text; never guesses a missing day"""
    import datetime as _dt
    for kind, rx in _DATE_FORMS:
        m = rx.match(text)
        if not m:
            continue
        if kind == 'month_year':
            return None, 'partial date "%s" (no day): the cutoff cannot be established' % m.group(0), m.end()
        if kind == 'iso': y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        elif kind == 'us': mo, d, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        else: mo, d, y = MONTHS[m.group(1).lower()], int(m.group(2)), int(m.group(3))
        try:
            return _dt.date(y, mo, d).isoformat(), None, m.end()
        except ValueError:
            return None, 'invalid date "%s"' % m.group(0), m.end()
    return None, 'no date follows "as of"', 0


def validate_iso_date(s):
    import datetime as _dt
    if s is None: return None, None
    m = re.fullmatch(r'(\d{4})-(\d{2})-(\d{2})', str(s).strip())
    if not m: return None, 'structured as-of "%s" is not an ISO date (YYYY-MM-DD)' % s
    try:
        return _dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat(), None
    except ValueError:
        return None, 'structured as-of "%s" is not a valid calendar date' % s


QUARANTINED_ISSUES = {'ISS-UNRESOLVED'}


def code_identity(files):
    h = hashlib.sha256()
    for f in sorted(files):
        h.update(os.path.basename(f).encode()); h.update(open(f, 'rb').read())
    return h.hexdigest()[:16]


PARSER_FILES = [os.path.join(os.path.dirname(__file__), n) for n in ('build.py', 'extract.py', 'native_cad_model.py', 'common.py', 'store.py')]
