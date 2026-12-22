// An independent client of the files.publication.* contract: TypeScript, no
// dependency, no shared code with the Python reference. It validates an
// inventory, writes the canonical bytes itself (no JSON.stringify of objects),
// decides the request-key window, aggregates a settlement and answers stage calls.
//
//   node --experimental-strip-types client.ts vectors.json   -> results as JSON
//
// It answers what a client can know. The server stays authoritative.
import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";

type Json = null | boolean | number | string | Json[] | { [name: string]: Json };
type Obj = { [name: string]: Json };
type Refusal = { field: string; code: string; index: number | null };

class Refused extends Error {
  refusal: Refusal;
  constructor(field: string, code: string, index: number | null = null) {
    super(code);
    this.refusal = { field, code, index };
  }
}

const utf8 = new TextEncoder();
const bytes = (text: string): number => utf8.encode(text).length;
const isObject = (value: Json | undefined): value is Obj =>
  typeof value === "object" && value !== null && !Array.isArray(value);

const GIB = 1024 ** 3;
const ITEM_ID = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/;
const RESERVED = new Set([".my-pa", "@eadir", "#recycle", "#snapshot"]);

function members(value: Json | undefined, need: string[], may: string[], index: number | null): Obj {
  if (!isObject(value)) throw new Refused(index === null ? "request" : "entries", "type", index);
  const names = Object.keys(value);
  if (names.some((name) => !need.includes(name) && !may.includes(name)))
    throw new Refused("request", "unknown_field", index);
  if (need.some((name) => !names.includes(name))) throw new Refused("request", "missing_field", index);
  return value;
}

function checkPath(value: Json | undefined, field: string, index: number | null, root: boolean): string {
  const bad = (): never => {
    throw new Refused(field, "invalid_path", index);
  };
  if (typeof value !== "string") return bad();
  if (value === "") return root ? "" : bad();
  // One trailing slash is a tolerated alias elsewhere; it is not canonical here.
  const alias = value.length > 1 && value.endsWith("/") && !value.endsWith("//");
  const path = alias ? value.slice(0, -1) : value;
  if (/[\ud800-\udfff]/u.test(path) || bytes(path) > 4096) bad();
  for (const name of path.split("/")) {
    if (name === "" || name === "." || name === "..") bad();
    if (/[\u0000-\u001f\u007f\\]/.test(name) || bytes(name) > 255) bad();
    if (RESERVED.has(name.replace(/[A-Z]/g, (letter) => letter.toLowerCase()))) bad();
  }
  if (alias || path.normalize("NFC") !== path || /\p{Cn}/u.test(path))
    throw new Refused(field, "noncanonical_name", index);
  return path;
}

type Entry = {
  id: string; path: string; length: number; sha256: string; replaces: string | null;
};

function checkEntry(value: Json, index: number, root: string): Entry {
  const entry = members(
    value, ["item_id", "relative_path", "byte_length", "sha256", "intent"], ["expected_version"], index,
  );
  const { item_id: id, byte_length: length, sha256, intent } = entry;
  if (typeof id !== "string" || !ITEM_ID.test(id)) throw new Refused("item_id", "invalid_value", index);
  const path = checkPath(entry.relative_path, "relative_path", index, false);
  if (bytes(root === "" ? path : `${root}/${path}`) > 4096)
    throw new Refused("relative_path", "invalid_path", index);
  if (typeof length !== "number" || !Number.isInteger(length) || length < 0)
    throw new Refused("byte_length", "invalid_value", index);
  if (length > 10 * GIB) throw new Refused("byte_length", "too_large", index);
  if (typeof sha256 !== "string" || !/^[0-9a-f]{64}$/.test(sha256))
    throw new Refused("sha256", "invalid_value", index);
  if (intent !== "create" && intent !== "replace") throw new Refused("intent", "invalid_value", index);
  const version = entry.expected_version;
  if (intent === "create") {
    if (version !== undefined) throw new Refused("expected_version", "unexpected_field", index);
    return { id, path, length, sha256, replaces: null };
  }
  if (version === undefined) throw new Refused("expected_version", "missing_field", index);
  if (typeof version !== "string" || !/^fv1_[0-9a-f]{64}$/.test(version))
    throw new Refused("expected_version", "invalid_value", index);
  return { id, path, length, sha256, replaces: version };
}

// RFC 8785 string form, spelled out rather than borrowed from JSON.stringify.
function quoted(text: string): string {
  const short: Record<string, string> = {
    '"': '\\"', "\\": "\\\\", "\b": "\\b", "\f": "\\f", "\n": "\\n", "\r": "\\r", "\t": "\\t",
  };
  let out = '"';
  for (const unit of text) {
    const code = unit.codePointAt(0)!;
    out += short[unit] ?? (code < 0x20 ? `\\u${code.toString(16).padStart(4, "0")}` : unit);
  }
  return `${out}"`;
}

function canonical(workspace: string, root: string, entries: Entry[]): string {
  const rows = [...entries]
    .sort((a, b) => (a.id < b.id ? -1 : a.id > b.id ? 1 : 0))
    .map((entry) => {
      const version = entry.replaces === null ? "" : `"expected_version":${quoted(entry.replaces)},`;
      const intent = entry.replaces === null ? "create" : "replace";
      return (
        `{"byte_length":${entry.length === 0 ? "0" : String(entry.length)},${version}"intent":"${intent}",` +
        `"item_id":${quoted(entry.id)},"relative_path":${quoted(entry.path)},"sha256":${quoted(entry.sha256)}}`
      );
    });
  return (
    `{"destination_root":${quoted(root)},"entries":[${rows.join(",")}],` +
    `"schema_version":1,"workspace_id":${quoted(workspace)}}`
  );
}

export function inventory(request: Json) {
  const begin = members(
    request, ["workspace_id", "destination_root", "schema_version", "request_key", "entries"], [], null,
  );
  if (begin.schema_version !== 1) throw new Refused("schema_version", "unsupported_schema_version");
  const workspace = begin.workspace_id;
  if (typeof workspace !== "string" || !/^[a-z][a-z0-9_]{0,63}$/.test(workspace))
    throw new Refused("workspace_id", "invalid_value");
  const root = checkPath(begin.destination_root, "destination_root", null, true);
  if (typeof begin.request_key !== "string" || !/^fpk1_[0-9]{10}_[0-9a-f]{32}$/.test(begin.request_key))
    throw new Refused("request_key", "invalid_value");
  if (!Array.isArray(begin.entries)) throw new Refused("entries", "type");
  if (begin.entries.length === 0) throw new Refused("entries", "empty_manifest");
  if (begin.entries.length > 256) throw new Refused("entries", "too_large");
  const entries = begin.entries.map((entry, index) => checkEntry(entry, index, root));
  const ids = new Set<string>();
  entries.forEach((entry, index) => {
    if (ids.has(entry.id)) throw new Refused("item_id", "duplicate_item_id", index);
    ids.add(entry.id);
  });
  const files = new Set<string>();
  const parents = new Set<string>();
  entries.forEach((entry, index) => {
    if (files.has(entry.path)) throw new Refused("relative_path", "duplicate_path", index);
    files.add(entry.path);
  });
  for (const path of files)
    for (let at = path.indexOf("/"); at !== -1; at = path.indexOf("/", at + 1)) parents.add(path.slice(0, at));
  entries.forEach((entry, index) => {
    if (parents.has(entry.path)) throw new Refused("relative_path", "path_collision", index);
  });
  if (parents.size > 256) throw new Refused("entries", "too_many_parents");
  const total = entries.reduce((sum, entry) => sum + entry.length, 0);
  if (total > 10 * GIB) throw new Refused("entries", "total_too_large");
  const text = canonical(workspace, root, entries);
  if (bytes(text) > 252 * 1024) throw new Refused("entries", "manifest_too_large");
  return {
    canonical: text,
    canonical_bytes: bytes(text),
    manifest_sha256: createHash("sha256").update(text, "utf8").digest("hex"),
    files: entries.length,
    parents: parents.size,
    total_bytes: total,
  };
}

type KeyCase = { key: string; manifest: string; now: number; retained: string | null; settled_at: number | null };

export function keyDecision(input: KeyCase): string {
  if (input.retained !== null) {
    if (input.settled_at !== null && input.now > input.settled_at + 30 * 86400) return "expired_intent";
    return input.retained === input.manifest ? "replay" : "intent_conflict";
  }
  const stamped = Number(input.key.split("_")[1]);
  if (stamped > input.now + 300) return "request_key_in_future";
  return stamped < input.now - 86400 ? "expired_intent" : "admit";
}

type SettleCase = { items: [string, string | null][]; parents: string[]; fence: string | null };

export function settlement(input: SettleCase): { state: string; terminal: boolean } {
  const lost = "INSTALLED_VERSION_UNVERIFIED";
  const done = new Set(["verified", "conflict", "denied", "cancelled", "expired", "refused", "indeterminate"]);
  const open =
    input.items.some(([state, why]) => !done.has(state) && !(state === "applied_unverified" && why === lost)) ||
    input.parents.some((parent) => parent === "pending" || parent === "waiting_parent");
  if (open) {
    const asked = input.items.some(([state]) => state === "pending_approval") || input.parents.includes("pending");
    return { state: asked ? "AWAITING_APPROVAL" : "APPLYING", terminal: false };
  }
  const unsure =
    input.parents.includes("indeterminate") || input.items.some(([, why]) => why === lost) ||
    input.items.some(([state]) => state === "indeterminate");
  const good = input.items.filter(([state]) => state === "verified").length;
  // Installed over another writer's change, which is kept: visible, never credited.
  const displaced = input.items.some(([state, why]) => state === "conflict" && why === "EXTERNAL_CHANGE_DISPLACED");
  let state = "FAILED";
  if (unsure) state = "PARTIAL";
  else if (good === input.items.length) state = "VERIFIED";
  else if (good > 0 || displaced || input.parents.includes("created")) state = "PARTIAL";
  else if (input.fence !== null) state = input.fence.toUpperCase();
  return { state, terminal: true };
}

// The compact form of the large boundary cases; see README.md.
type Expand = { count: number; prefix: string; pad: number; last_pad: number; byte_length: number; nested?: boolean };

export function expand(spec: Expand): Json[] {
  return Array.from({ length: spec.count }, (_, at) => {
    const name = String(at).padStart(4, "0");
    const pad = "p".repeat(at === spec.count - 1 ? spec.last_pad : spec.pad);
    return {
      item_id: `i${name}`,
      relative_path: `${spec.prefix}${name}${spec.nested ? "/f" : ""}${pad}`,
      byte_length: spec.byte_length,
      sha256: "a".repeat(64),
      intent: "create",
    };
  });
}

// The staging ledger, for traces of begin, stage, write and complete only.
type Step = { op: string; at: number; args: any };
type Slot = {
  state: "declared" | "receiving" | "staged";
  prior: string | null;
  issued: { [issuance: string]: { asked: string; generation: number } };
  generation: number;
  until: number;
  offset: number;
};
type Ledger = { digest: string; slots: Map<string, Slot>; touched: number; expired: boolean };

const stable = (value: Json): string =>
  isObject(value)
    ? `{${Object.keys(value).sort().map((name) => `${name}:${stable(value[name])}`).join()}}`
    : JSON.stringify(value);

export function trace(steps: Step[], start: number): Obj[] {
  const ledgers = new Map<string, Ledger>();
  let open: Ledger;
  const lapse = (now: number): void => {
    if (open.expired || now <= open.touched + 86400) return;
    open.expired = true;
    for (const slot of open.slots.values()) slot.prior = slot.state.toUpperCase();
  };
  const bytesRoute = (slot: Slot, generation: number, now: number): Obj | null => {
    if (open.expired) return { disposition: "EXPIRED", prior_stage: slot.prior };
    if (slot.state === "staged") return { disposition: "STAGED" };
    if (generation !== slot.generation) return { disposition: "SUPERSEDED", generation: slot.generation };
    return now < slot.until ? null : { disposition: "TICKET_EXPIRED", generation: slot.generation };
  };
  const one = (ask: any, now: number): Obj => {
    const slot = open.slots.get(ask.item_id);
    if (slot === undefined) return { disposition: "UNKNOWN_ITEM" };
    if (open.expired) return { disposition: "EXPIRED", prior_stage: slot.prior };
    const asked = stable(ask);
    const before = Object.hasOwn(slot.issued, ask.issuance_id) ? slot.issued[ask.issuance_id] : undefined;
    if (before !== undefined && before.asked !== asked) return { disposition: "INTENT_CONFLICT" };
    const agrees = ask.matches !== false;
    if (slot.state === "staged") return { disposition: agrees ? "STAGED" : "INTENT_CONFLICT" };
    const live = { generation: slot.generation, offset: slot.offset };
    if (before !== undefined) {
      if (before.generation < slot.generation)
        return { disposition: "SUPERSEDED", issued_generation: before.generation, ...live };
      return { disposition: now < slot.until ? "ALREADY_ISSUED" : "TICKET_EXPIRED", ...live };
    }
    if (ask.expected_generation !== slot.generation) return { disposition: "GENERATION_CONFLICT", ...live };
    const inline = typeof ask.text === "string";
    if (inline && !agrees) return { disposition: "DIGEST_MISMATCH" };
    if (!inline && slot.generation === 64) return { disposition: "ROTATION_LIMIT", ...live };
    if (!inline) {
      slot.generation += 1;
      slot.until = now + (ask.ttl ?? 3600);
    }
    slot.state = inline ? "staged" : "receiving";
    slot.issued[ask.issuance_id] = { asked, generation: slot.generation };
    open.touched = now;
    return inline
      ? { disposition: "STAGED" }
      : { disposition: "ISSUED", generation: slot.generation, offset: slot.offset, token: true };
  };
  return steps.map(({ op, at, args }): Obj => {
    const now = start + at;
    if (op === "begin") {
      const scope = `${args.creator ?? "client-a"} ${args.key}`;
      const held = ledgers.get(scope);
      if (held !== undefined && held.digest !== args.manifest) return { error: "intent_conflict" };
      const fresh = (): Slot =>
        ({ state: "declared", prior: null, issued: {}, generation: 0, until: 0, offset: 0 });
      open = held ?? {
        digest: args.manifest,
        slots: new Map(args.items.map((id: string) => [id, fresh()])),
        touched: now,
        expired: false,
      };
      ledgers.set(scope, open);
      return { replayed: held !== undefined, state: open.expired ? "EXPIRED" : "OPEN" };
    }
    lapse(now);
    if (op === "stage") {
      if (args.items.some((ask: any) => !ask.issuance_id)) return { error: "missing_field" };
      if (new Set(args.items.map((ask: any) => ask.item_id)).size < args.items.length)
        return { error: "duplicate_item_id" };
      if (args.manifest !== open.digest) return { error: "intent_conflict" };
      return {
        results: args.items.map((ask: any, index: number) => ({ index, item_id: ask.item_id, ...one(ask, now) })),
      };
    }
    const slot = open.slots.get(args.item)!;
    const stopped = bytesRoute(slot, args.generation, now);
    if (stopped !== null) return stopped;
    if (op === "complete" && args.matches === false) return { disposition: "DIGEST_MISMATCH" };
    open.touched = now;
    if (op === "complete") {
      slot.state = "staged";
      return { disposition: "STAGED" };
    }
    slot.offset = args.offset;
    return { disposition: "RECEIVING", offset: args.offset };
  });
}

const STAGING = new Set(["begin", "stage", "write", "complete"]);

function main(path: string): void {
  const vectors = JSON.parse(readFileSync(path, "utf8"));
  const results: { [id: string]: unknown } = {};
  for (const vector of vectors.inventory) {
    if (vector.python_only) continue;
    const request =
      vector.request_text !== undefined ? JSON.parse(vector.request_text) : structuredClone(vector.request);
    if (vector.expand !== undefined) request.entries = expand(vector.expand);
    try {
      results[vector.id] = { ok: inventory(request) };
    } catch (error) {
      if (!(error instanceof Refused)) throw error;
      results[vector.id] = { error: error.refusal };
    }
  }
  for (const vector of vectors.request_keys) results[vector.id] = keyDecision(vector.input);
  for (const vector of vectors.settlement) results[vector.id] = settlement(vector.input);
  for (const vector of vectors.transitions)
    if (vector.steps.every((step: Step) => STAGING.has(step.op)))
      results[vector.id] = trace(vector.steps, vectors.t0);
  process.stdout.write(JSON.stringify(results));
}

if (process.argv[2] !== undefined) main(process.argv[2]);
