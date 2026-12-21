"""Private SQLite evidence store. Every observation links to a versioned source (SHA-256), physical page, printed
sheet, route, reader rectangle in unrotated PDF points and the build that produced it. Alternatives are never
overwritten; invalidation is a status change with a reason."""
import sqlite3

DDL = r"""
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS source(
  source_key TEXT PRIMARY KEY, sha256 TEXT NOT NULL, size INTEGER, project TEXT, issue TEXT, discipline TEXT,
  modality TEXT, doc_label TEXT, authorized INTEGER DEFAULT 1, withdrawn INTEGER DEFAULT 0, status_reason TEXT,
  pin_sources TEXT, built_seq INTEGER);
CREATE TABLE IF NOT EXISTS source_locator(source_key TEXT PRIMARY KEY, local_path TEXT, verified_utc TEXT);  -- private
CREATE TABLE IF NOT EXISTS page(
  source_key TEXT, page_index INTEGER, page_label TEXT, sheet_id TEXT, sheet_id_basis TEXT, sheet_title TEXT,
  rotation INTEGER, w_pt REAL, h_pt REAL, mb_x0 REAL, mb_y0 REAL, n_native_words INTEGER, img_frac REAL,
  derot TEXT, PRIMARY KEY(source_key, page_index));
CREATE TABLE IF NOT EXISTS segment(
  seg_id INTEGER PRIMARY KEY, source_key TEXT, page_index INTEGER, route TEXT, text TEXT, x0 REAL, y0 REAL, x1 REAL, y1 REAL,
  conf REAL, size REAL, raw_ref TEXT);
CREATE INDEX IF NOT EXISTS seg_page ON segment(source_key, page_index, route);
CREATE VIRTUAL TABLE IF NOT EXISTS segment_fts USING fts5(text, content='segment', content_rowid='seg_id', tokenize="unicode61 tokenchars '-./'");
CREATE TABLE IF NOT EXISTS observation(
  obs_id TEXT PRIMARY KEY, kind TEXT, source_key TEXT, page_index INTEGER, sheet_id TEXT, issue TEXT, discipline TEXT,
  route TEXT, heading TEXT, subject TEXT, attribute TEXT, value_raw TEXT, value_norm TEXT, unit_raw TEXT, unit_norm TEXT,
  x0 REAL, y0 REAL, x1 REAL, y1 REAL, seg_ids TEXT, context TEXT, confidence_basis TEXT, flags TEXT,
  status TEXT DEFAULT 'current', status_reason TEXT, built_seq INTEGER);
CREATE INDEX IF NOT EXISTS obs_sub ON observation(subject, attribute);
CREATE INDEX IF NOT EXISTS obs_src ON observation(source_key, page_index);
CREATE TABLE IF NOT EXISTS relation(rel_id INTEGER PRIMARY KEY, kind TEXT, a TEXT, b TEXT, basis TEXT, status TEXT DEFAULT 'current');
CREATE TABLE IF NOT EXISTS cad_entity(
  source_key TEXT, handle TEXT, etype TEXT, layer TEXT, layer_handle TEXT, text TEXT, closed INTEGER, n_points INTEGER,
  length REAL, bbox TEXT, owner TEXT, PRIMARY KEY(source_key, handle));
CREATE TABLE IF NOT EXISTS cad_layer(source_key TEXT, handle TEXT, name TEXT, frozen INTEGER, off INTEGER, locked INTEGER,
  plotflag INTEGER, xref_dep INTEGER, PRIMARY KEY(source_key, handle));
CREATE TABLE IF NOT EXISTS cad_block(source_key TEXT, handle TEXT, name TEXT, xref_path TEXT, is_xref INTEGER, PRIMARY KEY(source_key, handle));
CREATE TABLE IF NOT EXISTS model_element(
  source_key TEXT, issue TEXT, element_id TEXT, ifc_type TEXT, name TEXT, level TEXT, x REAL, y REAL, z REAL,
  host TEXT, body_source TEXT, PRIMARY KEY(source_key, element_id));
CREATE TABLE IF NOT EXISTS build_log(seq INTEGER PRIMARY KEY, utc TEXT, mode TEXT, unit TEXT, action TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS coverage(unit TEXT PRIMARY KEY, source_key TEXT, page_index INTEGER, modality TEXT, state TEXT, reason TEXT);
-- R15: memberships (one byte-identical source may legitimately belong to more than one issue) with private history,
-- and per-source effective-input fingerprints so incremental builds skip only complete, current jobs.
CREATE TABLE IF NOT EXISTS membership(source_key TEXT, issue TEXT, discipline TEXT, doc_label TEXT, active INTEGER,
  since_seq INTEGER, until_seq INTEGER, PRIMARY KEY(source_key, issue, discipline, since_seq));
CREATE TABLE IF NOT EXISTS source_state(source_key TEXT PRIMARY KEY, fingerprint TEXT, fp_parts TEXT, complete INTEGER, seq INTEGER);
"""


def connect(path):
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    con.executescript(DDL)
    return con
