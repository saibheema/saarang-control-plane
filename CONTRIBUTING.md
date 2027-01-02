# Contributing to Saarang Control Plane

Thank you for contributing to **Saarang**, an open-source ADLC Control Plane for multi-agent software delivery with deterministic verification gates.

## Development Setup

### Python Backend & Agent Engine

Requires Python 3.9+.

```sh
python3 -m unittest discover -s tests -v
```

To lint Python code:

```sh
ruff check saarang planner tests
```

### Meta Astryx Frontend (`web/`)

Requires Node.js 20+ only when modifying frontend source code. Production runtime (`python -m saarang serve`) serves the pre-compiled offline bundle from `saarang/ui/astryx/` with zero Node dependency.

```sh
cd web
npm install
npm run build
```

## Running Browser E2E Verification

With Playwright installed:

```sh
node tests/browser_smoke.cjs
node tests/browser_smoke.cjs /tmp/intake.sqlite --intake
node tests/desktop.cjs
```

## Pull Request Checklist

1. Keep changes scoped and focused; preserve deterministic verification gates and role separation across the 6-stage ADLC pipeline (`Architect`, `Plan Gate`, `Implementer`, `Code Reviewer`, `QA Verifier`, `Release`).
2. Add or update unit tests for any behavior introduced or fixed.
3. If modifying `web/src/`, run `cd web && npm run build` and commit the updated offline bundle in `saarang/ui/astryx/`.
4. Ensure `python3 -m unittest discover -s tests`, `ruff check`, and Playwright smoke tests pass with zero console or page errors.
5. Never commit credentials, private tokens, or proprietary/organization-specific identifiers.
