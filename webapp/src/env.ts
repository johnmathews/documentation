import { defineEnvVars } from "@sveltejs/kit/env";

/** A server-only variable that may be unset; an empty value reads as `undefined`. */
const optional = (description: string) => ({
 description,
 schema: (value: string | undefined): string | undefined => value || undefined,
});

// SvelteKit 3 exposes only the variables declared here, through `$app/env/private`. An undeclared variable reads as
// `undefined` with no error, so every variable the server code reads needs one line below.
export const variables = defineEnvVars({
 API_URL: optional("Base URL of the docserver backend. Unset means http://localhost:8080."),
 DOCS_PROXY_SECRET: optional(
  "Shared secret sent upstream as X-Docs-Proxy-Secret, so the docserver trusts X-Docs-Client-IP. " +
   "Must equal the docserver's DOCSERVER_PROXY_SECRET. Unset: the client IP is still sent, but the docserver ignores it.",
 ),
});
