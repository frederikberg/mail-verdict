import type { SignIn } from "@/types/api";

/** What a sign-in is called in a list: by the name it sends, which only its
 * own person can read; without one, by what it is, and a machine client by
 * its subject. */
export function signInLabel(signIn: SignIn): string {
  if (signIn.name) return signIn.name;
  if (signIn.kind === "phone") return "Phone";
  return signIn.kind === "browser" ? "Web browser" : signIn.subject;
}

/** What revoking it does, said to whoever is about to. */
export function revokeConsequence(signIn: SignIn): string {
  if (signIn.kind === "browser") {
    return "This browser is signed out. Signing in again at the identity provider, with a password or passkey, lets them back in.";
  }
  if (signIn.kind === "phone") {
    return "This phone is signed out. Signing in again on it starts a new sign-in.";
  }
  return "This access key stops working for good. A replacement is a new machine user at the identity provider.";
}
