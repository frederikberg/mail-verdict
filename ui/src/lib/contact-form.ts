/**
 * The contact form's name and postal addresses: how a stored contact opens
 * in the form's fields, and what a save sends. A contact stored the old way
 * (its whole name in the family part, or no structured name at all) opens
 * split at its last space and is written in parts only when it is saved.
 */

import type { Contact, ContactAddressInput, ContactName } from "@/types/api";

export interface NameFields {
  given: string;
  family: string;
}

export interface AddressFields {
  label: string;
  street: string;
  postal_code: string;
  city: string;
  region: string;
  country: string;
}

export const EMPTY_ADDRESS: AddressFields = {
  label: "", street: "", postal_code: "", city: "", region: "", country: "",
};

/** A whole name as first and last name: split at the last space, so the
 * last word is the last name; one word is a first name. */
export function splitFullName(full: string): NameFields {
  const trimmed = full.trim();
  const at = trimmed.lastIndexOf(" ");
  if (at === -1) return { given: trimmed, family: "" };
  return { given: trimmed.slice(0, at).trim(), family: trimmed.slice(at + 1) };
}

/** Whether a contact's name is stored as one string: the server reads such
 * a card as everything in `family`, the same text as the name shown. A
 * card without any structured name counts too, unless what it shows is its
 * company. */
export function isOneStringName(contact: Pick<Contact, "summary" | "name" | "organization">): boolean {
  const n = contact.name;
  if (!n) return contact.summary !== "" && contact.summary !== (contact.organization ?? "");
  return n.given === "" && n.additional === "" && n.prefix === "" && n.suffix === "" &&
    n.family !== "" && n.family === contact.summary;
}

/** The first and last name the form opens with. */
export function nameFields(contact: Pick<Contact, "summary" | "name" | "organization"> | undefined): NameFields {
  if (!contact) return { given: "", family: "" };
  if (isOneStringName(contact)) return splitFullName(contact.summary);
  return { given: contact.name?.given ?? "", family: contact.name?.family ?? "" };
}

/** The name parts a save writes: first and last name from the form, and
 * whatever middle name, prefix or suffix the card already carries, which
 * the form does not show. */
export function nameForSave(fields: NameFields, stored: ContactName | null | undefined): ContactName {
  return {
    given: fields.given.trim(),
    family: fields.family.trim(),
    additional: stored?.additional ?? "",
    prefix: stored?.prefix ?? "",
    suffix: stored?.suffix ?? "",
  };
}

/** The name fields of an edit's request. An unchanged name keeps the name
 * shown as it is (`summary` sent back), while its parts are written --
 * which is what turns a one-string name into parts on save. A changed name
 * leaves the name shown to the server, which builds it from the parts;
 * with no name left at all, the name shown falls back to the company or
 * the first mail address. */
export function nameRequest(args: {
  fields: NameFields;
  opened: NameFields;
  contact: Pick<Contact, "summary" | "name">;
  fallback: string;
}): { name: ContactName; summary?: string } {
  const name = nameForSave(args.fields, args.contact.name);
  const changed =
    args.fields.given.trim() !== args.opened.given.trim() ||
    args.fields.family.trim() !== args.opened.family.trim();
  if (!changed) return { name, summary: args.contact.summary };
  const empty = !name.given && !name.family && !name.additional && !name.prefix && !name.suffix;
  return empty ? { name, summary: args.fallback } : { name };
}

export function addressFields(address: Contact["addresses"][number]): AddressFields {
  return {
    label: address.label ?? "",
    // A server without the parts sends `text` alone, which is the street
    // of a one-line address.
    street: address.street ?? address.text,
    postal_code: address.postal_code ?? "",
    city: address.city ?? "",
    region: address.region ?? "",
    country: address.country ?? "",
  };
}

/** The addresses a save writes, as parts: an address with every part
 * empty is dropped. A part sent back as it was read keeps its stored line. */
export function addressesForSave(rows: AddressFields[]): ContactAddressInput[] {
  return rows
    .map((a) => ({
      label: a.label.trim() || undefined,
      street: a.street.trim(),
      postal_code: a.postal_code.trim(),
      city: a.city.trim(),
      region: a.region.trim(),
      country: a.country.trim(),
    }))
    .filter((a) => a.street || a.postal_code || a.city || a.region || a.country);
}
