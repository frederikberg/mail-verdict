/**
 * An answer kept in the browser from before this page load may be of any age,
 * and every live event since then was missed. A query that does not read again
 * on every mount still has to do so once for such an answer.
 */

import type { Query } from "@tanstack/react-query";

const LOADED_AT = Date.now();

/** For `refetchOnMount`: an answer from before the page load is read again;
 * for any other, `otherwise` decides (true: once it is stale). */
export function onceAPageLoad(otherwise: boolean) {
  return (query: { state: Pick<Query["state"], "dataUpdatedAt"> }): boolean | "always" =>
    query.state.dataUpdatedAt < LOADED_AT ? "always" : otherwise;
}
