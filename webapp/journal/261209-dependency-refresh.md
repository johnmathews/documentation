# 2026-12-09 — npm audit fix within current majors

## 1. What

- `npm audit fix` (never `--force`, which would downgrade `@eslint/js` to 9). `package-lock.json` only;
  `package.json` is unchanged and `@eslint/js` stays 10.0.1. Findings dropped from 26 to 6: vite 7.3.8,
  `@sveltejs/kit` 2.70.4 and the transitive fixes (devalue, dompurify, undici, cross-spawn, postcss and others).
- npm 10.9.4 crashed inside `audit fix` (`Cannot read properties of null (reading 'edgesOut')`), so the fix ran with
  the npm 11 CLI. The lockfile stays at version 3, and `npm ci` with npm 10 installs it.
- The root `audit.yml` workflow audits production dependencies weekly and fails only on high or critical advisories
  whose fix stays within the current major.

## 2. Accepted, left for the majors issue (F23)

- `@sveltejs/kit` high GHSA-3r8g-jcqq-3p5j (DoS while parsing form data from a remote-functions `form`) and two lows,
  fixed only in kit 3. This app defines no remote functions, so the vulnerable path is not reachable.
- vitest 4.1.6 moderate GHSA-82fw-gwwq-j7x9, dev only. npm does not move it within range.

## 3. Verification

`npm ci`, `npm run lint`, `npm run check` (0 errors), `npm test` (327 passed) and `npm run build` all pass on the new
lockfile.
