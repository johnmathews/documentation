import { loadScope } from "$lib/server/session";
import type { LayoutServerLoad } from "./$types";

// Runs once per full page load (it reads nothing that client-side navigation changes), so the scope stays as the
// docs server decided it for this visit.
export const load: LayoutServerLoad = async (event) => {
 return { scope: await loadScope(event) };
};
