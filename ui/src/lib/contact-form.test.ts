import { test } from "node:test";
import assert from "node:assert/strict";

const { addressFields, addressesForSave, nameFields, nameRequest } = await import("./contact-form.ts");

const parts = (given: string, family: string, more: Partial<Record<"additional" | "prefix" | "suffix", string>> = {}) => ({
  given, family, additional: "", prefix: "", suffix: "", ...more,
});

test("a name stored as one string opens split at its last space", () => {
  const legacy = { summary: "Anna Maria Berg", name: parts("", "Anna Maria Berg"), organization: null };
  assert.deepEqual(nameFields(legacy), { given: "Anna Maria", family: "Berg" });
  assert.deepEqual(nameFields({ summary: "Cher", name: parts("", "Cher"), organization: null }), {
    given: "Cher", family: "",
  });
});

test("a card without a structured name opens split, unless what it shows is its company", () => {
  assert.deepEqual(nameFields({ summary: "Ben Fischer", name: null, organization: null }), {
    given: "Ben", family: "Fischer",
  });
  assert.deepEqual(nameFields({ summary: "Acme GmbH", name: null, organization: "Acme GmbH" }), {
    given: "", family: "",
  });
});

test("a structured name opens as stored, even when its family part has a space", () => {
  const contact = { summary: "Lena van der Berg", name: parts("Lena", "van der Berg"), organization: null };
  assert.deepEqual(nameFields(contact), { given: "Lena", family: "van der Berg" });
});

test("saving an untouched one-string name writes it in parts and keeps the name shown", () => {
  const contact = { summary: "Anna Maria Berg", name: parts("", "Anna Maria Berg") };
  const opened = { given: "Anna Maria", family: "Berg" };
  assert.deepEqual(nameRequest({ fields: opened, opened, contact, fallback: "" }), {
    name: parts("Anna Maria", "Berg"),
    summary: "Anna Maria Berg",
  });
});

test("a changed name lets the server build the name shown, keeping parts the form does not show", () => {
  const contact = { summary: "Dr. Lena Berg", name: parts("Lena", "Berg", { prefix: "Dr." }) };
  const opened = { given: "Lena", family: "Berg" };
  const sent = nameRequest({ fields: { given: "Lena", family: "Hofmann" }, opened, contact, fallback: "" });
  assert.deepEqual(sent, { name: parts("Lena", "Hofmann", { prefix: "Dr." }) });
});

test("a name cleared entirely shows the company or the address instead", () => {
  const contact = { summary: "Ben Fischer", name: parts("Ben", "Fischer") };
  const opened = { given: "Ben", family: "Fischer" };
  const sent = nameRequest({ fields: { given: "", family: "" }, opened, contact, fallback: "Acme GmbH" });
  assert.equal(sent.summary, "Acme GmbH");
});

test("an address opens in its parts and goes back the same when untouched", () => {
  const read = {
    label: "home", text: "Hauptstr. 1, Aachen, NRW, 52062, Germany",
    street: "Hauptstr. 1", postal_code: "52062", city: "Aachen", region: "NRW", country: "Germany",
  };
  const [sent] = addressesForSave([addressFields(read)]);
  assert.deepEqual(sent, {
    label: "home", street: "Hauptstr. 1", postal_code: "52062", city: "Aachen", region: "NRW", country: "Germany",
  });
  // Parts are always sent, so the server writes the address structured.
  assert.ok(!("text" in sent));
});

test("an address read as text alone opens with the text as its street", () => {
  assert.equal(addressFields({ label: null, text: "Hauptstr. 1, 52062 Aachen" }).street, "Hauptstr. 1, 52062 Aachen");
});

test("an address with every part empty is not saved", () => {
  const blank = { label: "work", street: " ", postal_code: "", city: "", region: "", country: "" };
  assert.deepEqual(addressesForSave([blank]), []);
});
