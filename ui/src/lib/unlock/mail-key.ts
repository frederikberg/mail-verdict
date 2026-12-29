/** Reading a typed or pasted Mail Key the way the server does
 * (auth/mail_key.py): case, dashes and spaces do not matter, and a letter the
 * alphabet leaves out is the digit it is mistaken for. */

const LENGTH = 25;
const NOT_IN_IT = /[^0-9A-HJKMNP-TV-Z]/;

/** The 25 characters without dashes, as the QR code holds them. */
export function compactMailKey(text: string): string {
  return text
    .replace(/[\s-]/g, "")
    .toUpperCase()
    .replace(/O/g, "0")
    .replace(/[IL]/g, "1");
}

/** What is wrong with it as typed, or null when it can be tried. */
export function mailKeyProblem(text: string): string | null {
  const plain = compactMailKey(text);
  if (NOT_IN_IT.test(plain)) return "A Mail Key has only letters and digits, and never the letter U.";
  if (plain.length !== LENGTH) {
    return `A Mail Key has ${LENGTH} characters; this has ${plain.length}.`;
  }
  return null;
}
