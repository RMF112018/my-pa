/**
 * A stored text names its sources with tags, `[<record id> | <words>]`: the id is for My PA, the
 * words are for a person. A page shows the words alone. The rules are those of
 * `src/my_pa/domain/common/citation.py`; the stored text itself is never changed.
 */

/** Every kind of record that has an id (`IdKind`); a test in Python compares the two lists. */
const KINDS =
  "abcred|aff|alias|asn|asrt|audit|bulk|cap|capver|ccat|cchst|ccls|cclt|cdec|cevd|chst|clbl|" +
  "clev|clink|clrcpt|cmitm|cmsg|cmt|cmthst|cobs|conv|corr|cov|cpart|cpref|cpty|cqrn|crel|" +
  "crev|csg|csov|cst|csyc|csyr|csyrh|csyt|ctxm|cxr|dups|eadr|eals|easev|east|ecmm|efev|eiam|" +
  "eief|eiop|eipv|emrg|emut|enam|enr|ent|eobs|eppt|eprp|erdc|erel|frm|fwdnl|fwpnd|fwrcp|" +
  "fwtrs|fwupl|fwver|grasc|grcnt|grhld|grlev|grprv|grpt|grrc|grrtn|grver|grxfr|ian|icov|ihcr|" +
  "ihnd|iobs|ipme|ires|irl|irs|irun|irv|isnp|isrc|kadec|kaevd|kamut|kaprp|kasr|kasub|kdcp|" +
  "kdcpr|kdsp|kn|lbfr|lce|matc|matt|mctx|mdlce|mdoc|mdrcpt|mdsub|mdver|mem|memsub|memver|men|" +
  "mevd|mhst|micr|mnote|mpbnd|mpev|mprep|mprop|msbnd|mser|msevt|mshst|mtg|mtr|nacct|nauth|" +
  "nbkt|nbrd|nbrg|nbrun|nbtx|ncfg|ncp|ndisc|njob|nlg|nrun|nsim|nsimr|obj|op|org|pdadm|per|" +
  "pgfl|pgrd|pgrp|pgsr|phst|pitm|plev|plse|plsn|poaf|pplan|prbnd|prdrv|prj|prn|prop|prrec|" +
  "prul|prun|psit|ptext|puls|pxtr|rcev|rcpt|rdec|revt|rpt|rrc|rrun|rvw|sact|sbev|sbl|scdp|" +
  "scir|scpm|scrv|sevd|sgov|siss|sit|smem|sobs|sp6e|sp6n|span|sprun|spub|src|srow|sscn|ssco|" +
  "sscv|sser|ssmd|stage|stls|stsg|stsr|sub|tcm|thst|tli|trc|trec|tsk|umen|ver|xid";
const ID = `(?:${KINDS})_[0-9a-f]{24,64}`;
const TAG = new RegExp(
  `\\[\\s*${ID}(?:\\s*[,;]\\s*${ID})*(?![A-Za-z0-9_])\\s*(?:\\\\?\\||[,;:\\u2013\\u2014-])?\\s*((?:\\\\.|[^\\\\\\]\\n])*)\\]`,
  "g",
);
/** `[file: address | words]` and `[drive/path | File name | place]`. */
const ADDRESS_TAG = /\[file:\s*([^\s|\]]+?)\s*(?:\\?\|\s*((?:\\.|[^\\\]\n])*))?\]/g;
const PATH_TAG = /\[(?!file:)((?:\\.|[^\\[\]|/\n]){1,1000}\/(?:\\.|[^\\[\]|\n]){1,1000}?) \\?\| ((?:file_|File )(?:\\.|[^\\\]\n])*)\]/g;
const LINK_WITH_ID = new RegExp(
  `\\[((?:\\\\.|[^\\[\\]\\\\\\n])+)\\]\\([^)\\n]*(?<![A-Za-z0-9_])${ID}(?![A-Za-z0-9_])[^)\\n]*\\)`,
  "g",
);
const ADDRESS_WITH_ID = new RegExp(`\\b[A-Za-z][A-Za-z0-9+.-]*://[^\\s<>()\\[\\]"']*(?<![A-Za-z0-9_])${ID}(?![A-Za-z0-9_])[^\\s<>()\\[\\]"']*`, "g");
const BARE_ID = new RegExp(`(?<![A-Za-z0-9_])${ID}(?![A-Za-z0-9_])`, "g");
/** The words of before 2026-12-31: `email_<subject>_<sender>_<date>` and its like. */
const OLD_WORDS =
  /^(email|notes|transcript|task|pul|entity|project|constraint|commitment|knowledge|report|mtg_series|prep|sch_act|sch_pub|sig_constraint|sig_standup|capture|conversation|timeline|notebook|document|situation|memory|standup_list|file)_/;
const OLD_KINDS: Readonly<Record<string, string>> = {
  notes: "Meeting notes", transcript: "Meeting transcript", pul: "Report", entity: "Contact",
  knowledge: "Recorded fact", mtg_series: "Meeting series", prep: "Meeting prep",
  sch_act: "Schedule activity", sch_pub: "Schedule", sig_constraint: "Signal on a constraint",
  sig_standup: "Standup signal", capture: "Captured note", timeline: "Timeline entry",
  notebook: "Handwritten notes", memory: "Relationship note", standup_list: "Standup list",
};

const OF_MEETINGS: Readonly<Record<string, string>> = {
  notes: "Notes from", transcript: "Transcript of", prep: "Prep for",
};

/** `at 9:14 AM on 12/30/2026` for the old `12/30/26` and `09:14`; `null` when it is no date. */
function moment(day: string | undefined, time: string | undefined): string | null {
  const date = /^(\d\d)\/(\d\d)\/(\d\d)$/.exec(day ?? "");
  if (date === null) return null;
  const on = `on ${date[1]}/${date[2]}/20${date[3]}`;
  const clock = /^([01]\d|2[0-3]):([0-5]\d)$/.exec(time ?? "");
  if (clock === null) return on;
  const hour = Number(clock[1]);
  return `at ${hour % 12 || 12}:${clock[2]} ${hour < 12 ? "AM" : "PM"} ${on}`;
}

/** Old words in the new form, or `null` when a name with a "_" leaves a doubt. */
function sentence(kind: string, parts: readonly string[]): string | null {
  const [first = "", second = "", third, fourth] = parts;
  if (kind === "email" && (parts.length === 3 || parts.length === 4)) {
    const when = moment(third, fourth);
    return when && first && second ? `Email from ${second} ${when} with subject ${first}` : null;
  }
  const of = OF_MEETINGS[kind];
  if (of === undefined || first === "" || (parts.length !== 2 && parts.length !== 3)) return null;
  const when = moment(second, third);
  return when && `${of} the meeting ${first} ${when}`;
}

/** `page 4` for `page:4`, as extraction names a place in a file. */
function place(said: string): string {
  if (!/^[a-z]+:\S/.test(said)) return /^[a-z]+(?:_[a-z]+)+$/.test(said) ? said.replace(/_/g, " ") : said;
  return said
    .split("#")
    .map((one) => one.replace(/^([a-z]+):(\d+):/, "$1 $2 ").replace(/^([a-z]+):(?=\S)/, "$1 "))
    .join(", ");
}

/** What a person reads of a file tag: its name and the place in it, never its address. */
function fileWords(address: string, said: string): string {
  if (said.startsWith("File ")) return said;
  const parts = said.split(/(?<!\\)\|/).map((one) => one.trim());
  let last = address.replace(/[?#].*$/, "").replace(/\/+$/, "").split("/").pop() ?? "";
  try {
    last = decodeURIComponent(last);
  } catch {
    // An address that is not well formed: its name as it stands.
  }
  let name = last.replace(/^\.+/, "").includes(".") ? last : "";
  const label = parts[0] ?? "";
  if (label.startsWith("file_")) name = (parts.shift() ?? "").slice("file_".length);
  else if (label !== "" && (name === "" || /\w\.[A-Za-z][A-Za-z0-9]{1,4}$/.test(label))) name = parts.shift() ?? "";
  return ["File " + (name || "without a name"), ...parts.filter((one) => one !== "").map(place)].join(", ");
}

function words(said: string): string {
  const text = said.replace(BARE_ID, "").trim();
  const old = OLD_WORDS.exec(text)?.[1];
  if (old === undefined) return text;
  const told = sentence(old, text.slice(old.length + 1).split("_"));
  if (told !== null) return told;
  const kind = OLD_KINDS[old] ?? `${old.charAt(0).toUpperCase()}${old.slice(1)}`;
  return `${kind} ${text.slice(old.length + 1).replace(/_/g, " ")}`;
}

/** `text` as a person reads it: each tag is its words, and no record id is left. */
export function withoutRecordIds(text: string): string {
  const show = (_: string, said: string): string => (words(said) === "" ? "" : `[${words(said)}]`);
  const file = (_: string, address: string, said?: string): string => `[${fileWords(address, said ?? "")}]`;
  return text
    .replace(TAG, show)
    .replace(ADDRESS_TAG, file)
    .replace(PATH_TAG, file)
    .replace(LINK_WITH_ID, "$1")
    .replace(ADDRESS_WITH_ID, "")
    .replace(BARE_ID, "a record");
}
