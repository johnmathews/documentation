# Chroma: not affected by the 2026 advisories, now on its own network

> Purpose
>
> Records the answer to #24 and the network change that followed (run `manual-20261210T173934Z`, unit W1).

## 1. The advisories don't reach the sidecar

Dependabot lists four open ChromaDB advisories (GHSA-f4j7-r4q5-qw2c, GHSA-36p7-vc44-83pf, GHSA-xph7-9rjv-w5fr,
GHSA-2wm9-hf6c-p5cr), none with a patched release.

- All four are in Chroma's Python server. The `chromadb/chroma:1.5.8` image runs only the Rust server: entrypoint
  `dumb-init -- chroma run`, and no `python`, `pip` or `uvicorn` in the image.
- A throwaway local 1.5.8 container stored a collection config with `trust_remote_code: true` and ran nothing.
- The client side: after a stored config was rewritten to `sentence_transformer` with `trust_remote_code: true`,
  `get_or_create_collection("docs", embedding_function=...)` with the 1.5.9 client still opened the collection,
  because the server passes its own embedding function. `sentence_transformers` isn't installed either.
- The newest stable Chroma is 1.5.9 (2026-05-05). `audit.yml`'s pip-audit job goes red once a fix ships.

## 2. What was still wrong

Chroma 1.x has no built-in auth, and the sidecar sat on the shared compose network, so any neighbouring container
could read, change or delete the vector store.

## 3. The change

- Production (home-server `roles/infra_vm/templates/docker-compose.yml.j2`): an `internal: true` network
  `documentation-chroma`, joined by `documentation-chroma` alone and by `documentation-server`, which keeps
  `default` for the webapp, cloudflared, the SRE tools and git fetches.
- Local (`server/docker-compose.yml`): the same split with a network named `chroma`. A probe on the local stack: a
  container on `default` got `nc: bad address 'unified-documentation-chroma'`; one on `chroma` connected.
- The stale comment that called 1.5.9 "still in dev" and the client 1.5.5 now gives the real versions and why the
  image stays on 1.5.8.
- `docs/operations.md` → *Production deploy* names the network.

## 4. What is deliberately not done

- No Chroma or `chromadb` upgrade: no release fixes the advisories yet, and the deployed image is not affected.
- No token or proxy in front of Chroma: the user chose network isolation alone.
- Production is not changed by this repo. The home-server change (branch `eng-docs-chroma-network`, commit
  `50c91fd8`) was held for the end of the run, and ships by its own PR and `make infra t=docserver`.
