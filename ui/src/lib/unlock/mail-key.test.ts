import { test } from "node:test";
import assert from "node:assert/strict";
import { deviceLabel } from "./device-label.ts";
import { mailKeyPdf } from "./mail-key-pdf.ts";
import { compactMailKey, mailKeyProblem } from "./mail-key.ts";

test("a Mail Key is read however it was typed", () => {
  assert.equal(compactMailKey(" m6sc7 n75yr-3hga9-t9de6-tzmf3 "), "M6SC7N75YR3HGA9T9DE6TZMF3");
  assert.equal(compactMailKey("oOiIlL"), "001111");
  assert.equal(mailKeyProblem("000G4-0R40M-30E20-9185G-R38EG"), null);
});

test("what cannot be one is said before anything is asked", () => {
  assert.match(mailKeyProblem("M6SC7-N75YR") ?? "", /25 characters; this has 10/);
  assert.match(mailKeyProblem("UUUUU-N75YR-3HGA9-T9DE6-TZMF3") ?? "", /never the letter U/);
});

test("the PDF opens and carries the key and whose it is", async () => {
  const key = "M6SC7-N75YR-3HGA9-T9DE6-TZMF3";
  const file = mailKeyPdf(key, "jörg(x)@example.com", "mail.example.com", "30 Dec 2026, 01:40");
  const { getDocument } = await import("pdfjs-dist/legacy/build/pdf.mjs");
  const pdf = await getDocument({ data: file }).promise;
  const page = await pdf.getPage(1);
  const { items } = await page.getTextContent();
  const text = items.map((item) => ("str" in item ? item.str : "")).join(" ");
  assert.equal(pdf.numPages, 1);
  assert.ok(text.includes(key));
  assert.ok(text.includes("jörg(x)@example.com"));
});

test("a browser is named by what it is and where it runs", () => {
  const chrome = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36";
  assert.equal(deviceLabel(chrome), "Chrome on Windows");
  assert.equal(deviceLabel(`${chrome} Edg/140.0.0.0`), "Edge on Windows");
  assert.equal(deviceLabel("Mozilla/5.0 (iPhone; CPU iPhone OS 26_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/26.0 Mobile/15E148 Safari/604.1"), "Safari on iPhone");
  assert.equal(deviceLabel("Mozilla/5.0 (X11; Linux x86_64; rv:140.0) Gecko/20100101 Firefox/140.0"), "Firefox on Linux");
});
