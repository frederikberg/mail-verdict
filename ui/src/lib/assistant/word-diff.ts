/**
 * Which words differ between a rule's sentence before and after a change,
 * to mark them in place. Both sentences are the server's; this only
 * decides what to highlight, never what is said.
 */

export interface WordPart {
  text: string;
  changed: boolean;
}

function tokens(s: string): string[] {
  return s.split(/(\s+)/).filter((t) => t.length > 0);
}

/** The two sentences as runs of words, each marked changed where it is not
 * part of their longest common sequence of words. */
export function diffWords(before: string, after: string): { before: WordPart[]; after: WordPart[] } {
  const a = tokens(before);
  const b = tokens(after);
  // Longest common subsequence table, sized by the two token counts.
  const lcs: number[][] = Array.from({ length: a.length + 1 }, () => new Array<number>(b.length + 1).fill(0));
  for (let i = a.length - 1; i >= 0; i--) {
    for (let j = b.length - 1; j >= 0; j--) {
      lcs[i][j] = a[i] === b[j] ? lcs[i + 1][j + 1] + 1 : Math.max(lcs[i + 1][j], lcs[i][j + 1]);
    }
  }
  const outA: WordPart[] = [];
  const outB: WordPart[] = [];
  const push = (out: WordPart[], text: string, changed: boolean) => {
    // Whitespace between two changed words belongs to the change.
    const last = out[out.length - 1];
    if (last && last.changed === changed) last.text += text;
    else out.push({ text, changed });
  };
  let i = 0;
  let j = 0;
  while (i < a.length && j < b.length) {
    if (a[i] === b[j]) {
      push(outA, a[i++], false);
      push(outB, b[j++], false);
    } else if (lcs[i + 1][j] >= lcs[i][j + 1]) {
      push(outA, a[i++], true);
    } else {
      push(outB, b[j++], true);
    }
  }
  while (i < a.length) push(outA, a[i++], true);
  while (j < b.length) push(outB, b[j++], true);
  return { before: outA, after: outB };
}
