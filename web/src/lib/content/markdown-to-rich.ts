/**
 * Bounded markdown → RichContent. No markdown library.
 *
 * Allowlist: ATX headings, paragraphs, unordered/ordered lists, pipe tables
 * (a header row and a rule of the same width), and a sole-line `[text](href)` when `safeHref` admits the href.
 *
 * Fail-closed: raw HTML, scripts, images, fences, and unknown constructs
 * are omitted. Headings are visual structure of secondary body, not
 * canonical Brief section identifiers and not item IDs.
 */
import type { RichContentNode } from "@/components/ui/rich-content";
import { safeHref } from "@/lib/http/safe-href";

const ATX = /^(#{1,6})[ \t]+(.*)$/;
const UNORDERED = /^[-*][ \t]+(.*)$/;
const ORDERED = /^\d+\.[ \t]+(.*)$/;
const SOLE_LINK = /^\[([^\]]+)\]\((.*)\)$/;
const IMAGE_LINE = /^!\[/;
const FENCE = /^```/;
const TABLE_RULE = /^\|?[ \t]*:?-+:?[ \t]*(\|[ \t]*:?-+:?[ \t]*)*\|?$/;
/**
 * A backslash escape is its character as text. Each is held as a private-use character from
 * before HTML, links and cells are read until the node's text is final, so an escaped `<` or
 * `[` is never taken for markup.
 */
const ESCAPABLE = "|<>*_`[]#";
const HELD = 0xe100;
const ESCAPED = /\\([|<>*_`[\]#])/g;
const HELD_ESCAPE = /[\ue100-\ue108]/g;

function holdEscapes(input: string): string {
  return input
    .replace(HELD_ESCAPE, "")
    .replace(ESCAPED, (_, char: string) => String.fromCharCode(HELD + ESCAPABLE.indexOf(char)));
}

function releaseEscapes(input: string): string {
  return input.replace(HELD_ESCAPE, (char) => ESCAPABLE[char.charCodeAt(0) - HELD] ?? "");
}

function stripHtml(input: string): string {
  let text = input.replace(/<script\b[^>]*>[\s\S]*?<\/script>/gi, "");
  text = text.replace(/<style\b[^>]*>[\s\S]*?<\/style>/gi, "");
  text = text.replace(/<!--[\s\S]*?-->/g, "");
  text = text.replace(/<\/?[a-zA-Z][^>]*>/g, "");
  return text;
}

/** The cells of a pipe-table line; an escaped pipe is held, so it is not a border. */
function tableCells(line: string): string[] {
  const inner = line.trim().replace(/^\|/, "").replace(/\|$/, "");
  return inner.split("|").map((cell) => inlineText(cell).trim());
}

function startsTable(lines: readonly string[], at: number): boolean {
  const rule = lines[at + 1]?.trim() ?? "";
  const header = lines[at] ?? "";
  return (
    header.includes("|") &&
    rule.includes("|") &&
    TABLE_RULE.test(rule) &&
    tableCells(header).length === tableCells(rule).length
  );
}

function headingLevel(hashes: string): 2 | 3 | 4 {
  if (hashes.length >= 4) return 4;
  if (hashes.length === 3) return 3;
  return 2;
}

function inlineText(raw: string): string {
  const withoutHtml = stripHtml(raw);
  return releaseEscapes(withoutHtml.replace(/\[([^\]]+)\]\((.*)\)/g, "$1"));
}

function soleLink(text: string): { text: string; href: string } | null {
  const match = SOLE_LINK.exec(text.trim());
  if (!match) return null;
  const href = safeHref(releaseEscapes(match[2] ?? ""));
  if (!href) return null;
  const label = releaseEscapes(stripHtml(match[1] ?? "")).trim();
  if (label.length === 0) return null;
  return { text: label, href };
}

function flushParagraph(buffer: string[], nodes: RichContentNode[]): void {
  const joined = stripHtml(buffer.join("\n")).trim();
  buffer.length = 0;
  if (joined.length === 0) return;
  const link = soleLink(joined);
  if (link) {
    nodes.push({ type: "link", text: link.text, href: link.href });
    return;
  }
  const text = inlineText(joined).trim();
  if (text.length === 0) return;
  nodes.push({ type: "paragraph", text });
}

function flushList(
  items: string[],
  ordered: boolean,
  nodes: RichContentNode[],
): void {
  if (items.length === 0) return;
  nodes.push({ type: "list", ordered, items: [...items] });
  items.length = 0;
}

/**
 * Convert allowlisted markdown into RichContent nodes. Never throws.
 * Unknown or unsafe constructs are dropped rather than interpreted.
 */
export function markdownToRich(markdown: string): RichContentNode[] {
  const source = stripHtml(holdEscapes(markdown.replace(/\r\n/g, "\n")));
  const lines = source.split("\n");
  const nodes: RichContentNode[] = [];
  const paragraph: string[] = [];
  const listItems: string[] = [];
  let listOrdered = false;
  let inFence = false;

  const endBlocks = (): void => {
    flushParagraph(paragraph, nodes);
    flushList(listItems, listOrdered, nodes);
  };

  for (let at = 0; at < lines.length; at += 1) {
    const trimmed = (lines[at] ?? "").trim();
    if (FENCE.test(trimmed)) {
      endBlocks();
      inFence = !inFence;
      continue;
    }
    if (inFence) continue;

    if (trimmed.length === 0) {
      endBlocks();
      continue;
    }
    if (IMAGE_LINE.test(trimmed)) continue;

    if (startsTable(lines, at)) {
      endBlocks();
      const headers = tableCells(trimmed);
      const rows: string[][] = [];
      at += 2;
      while (at < lines.length && (lines[at] ?? "").trim().includes("|")) {
        const cells = tableCells(lines[at] ?? "");
        // No cell is dropped: what is past the last column stays in it.
        const last = cells.slice(headers.length - 1).join(" | ");
        rows.push(headers.map((_, column) => (column === headers.length - 1 ? last : (cells[column] ?? ""))));
        at += 1;
      }
      at -= 1;
      nodes.push({ type: "table", headers, rows });
      continue;
    }

    const heading = ATX.exec(trimmed);
    if (heading) {
      endBlocks();
      const text = inlineText(heading[2] ?? "").trim();
      if (text.length > 0) {
        nodes.push({ type: "heading", text, level: headingLevel(heading[1] ?? "#") });
      }
      continue;
    }

    const unordered = UNORDERED.exec(trimmed);
    if (unordered) {
      flushParagraph(paragraph, nodes);
      if (listItems.length > 0 && listOrdered) flushList(listItems, true, nodes);
      listOrdered = false;
      const item = inlineText(unordered[1] ?? "").trim();
      if (item.length > 0) listItems.push(item);
      continue;
    }

    const ordered = ORDERED.exec(trimmed);
    if (ordered) {
      flushParagraph(paragraph, nodes);
      if (listItems.length > 0 && !listOrdered) flushList(listItems, false, nodes);
      listOrdered = true;
      const item = inlineText(ordered[1] ?? "").trim();
      if (item.length > 0) listItems.push(item);
      continue;
    }

    flushList(listItems, listOrdered, nodes);
    paragraph.push(trimmed);
  }

  endBlocks();
  return nodes;
}
