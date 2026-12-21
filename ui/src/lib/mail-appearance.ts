/**
 * Which form of a message body to ask the server for.
 *
 * An adaptive body pairs every colour the sender declared with a dark
 * counterpart through CSS `light-dark()`, and is drawn light or dark by one
 * variable on its container (`--mv-flow`). A browser without `light-dark()`
 * asks for the body as written and draws it on a white canvas.
 */
export type BodyAppearance = "plain" | "adaptive";

export function requestedAppearance(): BodyAppearance {
  return typeof CSS !== "undefined" && CSS.supports("color", "light-dark(#000, #fff)")
    ? "adaptive"
    : "plain";
}
