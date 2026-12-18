# RubinTV (rebuild)

A ground-up rebuild of RubinTV — the Vera C. Rubin Observatory's web app for
near-real-time and historical viewing of telescope data products.

This repository is the reimplementation planned in
[design/00-overview.md](design/00-overview.md). It was first built in the
phases that plan sets out; the plan has not been updated since, and the note
at its head lists where the built app differs.

Work is done on `tickets/DM-NNNNN` branches, which merge into `develop`, and
`develop` into `main` for a release: see "Branch model" in the
[operator guide](docs/operator-guide.md).

## Layout

```
python/lsst/ts/rubintv/   Python backend (FastAPI), packaged as lsst.ts.rubintv
web/                       React + TypeScript SPA (Vite)
design/                    The rebuild plan and design notes
conda/, ups/, Jenkinsfile* lsst-ts conda/EUPS packaging (Jenkins CI)
```

## Development

Backend (uses [uv](https://docs.astral.sh/uv/)):

```sh
uv sync
uv run uvicorn lsst.ts.rubintv.main:app --reload
# or via the installed console script:
uv run run_rubintv
```

Frontend:

```sh
cd web
npm install
npm run dev
```

## Docs

- [docs/viewer-guide.md](docs/viewer-guide.md) — using the web app: table
  filters and shareable URLs (incl. the `seq_filter` parameter).
- [docs/operator-guide.md](docs/operator-guide.md) — running, configuring, and
  operating the server.
