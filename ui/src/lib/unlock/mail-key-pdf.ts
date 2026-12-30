/**
 * The page a person keeps: their Mail Key in large type and as a QR code.
 * Written by hand as a PDF, in the browser, so that the key is sent nowhere:
 * one A4 page, the standard fonts every reader has, the code as rectangles.
 */

import { encode } from "uqr";
import { compactMailKey } from "@/lib/unlock/mail-key";

const LEFT = 60;
const CODE_SIZE = 180;

/** A string in a PDF is Latin-1 here; what does not fit is left out rather
 * than printed as something else. */
function text(value: string): string {
  return value.replace(/[^\x20-\x7e\xa0-\xff]/g, "?").replace(/[\\()]/g, "\\$&");
}

function line(value: string, font: string, size: number, y: number): string {
  return `BT /${font} ${size} Tf ${LEFT} ${y} Td (${text(value)}) Tj ET`;
}

/** Breaks a paragraph at spaces; `width` is in characters. */
function wrap(paragraph: string, width: number): string[] {
  const lines: string[] = [];
  let current = "";
  for (const word of paragraph.split(" ")) {
    if (current && current.length + 1 + word.length > width) {
      lines.push(current);
      current = word;
    } else current = current ? `${current} ${word}` : word;
  }
  return [...lines, current];
}

function code(content: string, top: number): string {
  const { data, size } = encode(content, { ecc: "Q", border: 0 });
  const cell = CODE_SIZE / size;
  const cells: string[] = [];
  data.forEach((row, y) =>
    row.forEach((dark, x) => {
      if (!dark) return;
      const at = [LEFT + x * cell, top - (y + 1) * cell].map((n) => n.toFixed(3)).join(" ");
      cells.push(`${at} ${cell.toFixed(3)} ${cell.toFixed(3)} re`);
    }),
  );
  return `${cells.join("\n")}\nf`;
}

export function mailKeyPdf(key: string, account: string, server: string, madeAt: string): Uint8Array {
  const paragraphs = [
    `Your mail on ${server} is encrypted.`,
    "You need this one only to set up a new device when no other device of yours is at hand. " +
      `Sign in as ${account}, choose "Use your Mail Key", and type it or scan the code.`,
    "Keep this page where you keep important papers. If it is lost, make a new Mail Key in " +
      "Settings, Security; this one stops working then.",
  ];
  const content = [
    line("Your Mail Key", "F1", 28, 760),
    line(key, "F2", 20, 712),
    line(`Made ${madeAt}. A key made later replaces it.`, "F3", 11, 692),
    code(compactMailKey(key), 675),
  ];
  let y = 455;
  for (const paragraph of paragraphs) {
    for (const part of wrap(paragraph, 72)) {
      content.push(line(part, "F3", 13, y));
      y -= 19;
    }
    y -= 10;
  }
  const page = content.join("\n");
  const font = (name: string) =>
    `<< /Type /Font /Subtype /Type1 /BaseFont /${name} /Encoding /WinAnsiEncoding >>`;
  const objects = [
    "<< /Type /Catalog /Pages 2 0 R >>",
    "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
    "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R /Resources " +
      "<< /Font << /F1 5 0 R /F2 6 0 R /F3 7 0 R >> >> >>",
    `<< /Length ${page.length} >>\nstream\n${page}\nendstream`,
    font("Helvetica-Bold"),
    font("Courier-Bold"),
    font("Helvetica"),
  ];
  let file = "%PDF-1.4\n";
  const offsets = objects.map((object, i) => {
    const at = file.length;
    file += `${i + 1} 0 obj\n${object}\nendobj\n`;
    return at;
  });
  const table = file.length;
  file += `xref\n0 ${objects.length + 1}\n0000000000 65535 f \n`;
  file += offsets.map((at) => `${String(at).padStart(10, "0")} 00000 n \n`).join("");
  file += `trailer\n<< /Size ${objects.length + 1} /Root 1 0 R >>\nstartxref\n${table}\n%%EOF\n`;
  // Every character is one byte: `text` keeps to Latin-1.
  return Uint8Array.from(file, (character) => character.charCodeAt(0));
}
