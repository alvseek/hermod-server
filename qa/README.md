---
doc_type: qa-riao-readme
---

# Hermod procedure QA bench

Run the packaged Hermod server on loopback (port `8210` by default) and read a composed procedure from each pinned content checkout. Other local clients, including Asgard, can use the same running `/mcp` endpoint.

## The R/I/A/O Loop

| Phase | Mechanism | Result | Status |
|---|---|---|---|
| Reset | [QA Compose project](compose.yaml), `down` | Removes only this project's container and network; no store reset. | Documented |
| Inject | [Product Dockerfile](../Dockerfile), `build` | Packages both [content roots](seeds/qa-seeds-map.md) from this checkout. No database seed. | Documented |
| Act | [QA Compose project](compose.yaml), `up --wait` | Starts the service and waits for its container health check. | Documented |
| Observe | [MCP smoke](scripts/smoke.py) | Checks HTTP identity, reads `awaken-coder` and `high-wizard` and checks for expanded content. Nonzero exit on failure. | Documented |

## Daily loop

From the **Hermod server repository root**, with Docker Compose v2 and `uv`:

```sh
git submodule update --init --recursive
docker compose -p hermod-qa -f qa/compose.yaml up --build --wait
uv run --locked --no-dev python qa/scripts/smoke.py
```

For a second instance, use a different `-p` project name and export `HERMOD_QA_PORT` with a free port in the shell that runs both Compose and the smoke. Use that port in the Asgard `/mcp` URL too.

Rebuild after edits to either content root. Keep the project running while Asgard needs it. To stop or reset it, run `docker compose -p hermod-qa -f qa/compose.yaml down` with the same project name you started. With that port now unused, rerun the smoke to confirm it exits nonzero.

## Scope and evidence

The [QA configuration](config/REQUIRED.md) is content-only: neither a live PostgreSQL instance nor a login is needed for these procedure reads. This does not verify tenant or database behavior. The store test suite uses its own disposable database.

On 2026-11-28, the bench built against current `main` with both pinned submodules. On `127.0.0.1:18210` the smoke passed both procedure checks, exited `1` with connection refused after `down`, and passed again after `up --wait`. See the [runbook](runbooks/hermod.md) for diagnosis and the [inventory](qa-map.md) for test boundaries.
