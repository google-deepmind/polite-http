# Contributing to polite-http

Thanks for your interest in improving polite-http! Contributions of all kinds
are welcome.

## Development setup

This project uses [uv](https://docs.astral.sh/uv/) for environment and
dependency management.

```bash
git clone https://github.com/google-deepmind/polite-http.git
cd polite-http
uv venv
uv pip install -e ".[dev]"
```

## Running the checks

The CI runs the same commands; please make sure they pass before opening a PR.

```bash
uv run pytest              # tests (fully offline - no network needed)
uv run ruff check .        # lint
uv run ruff format .       # auto-format
uv run mypy                # type-check
```

## Guidelines

- Keep the library **dependency-free** — it targets the standard library only.
  (Test/lint/type tooling lives in the `dev` optional dependency group.)
- Add tests for new behaviour. The suite uses a tiny in-process HTTP server, so
  tests should not reach the network.
- Update `CHANGELOG.md` under the `## [Unreleased]` heading (create it at the
  top if absent).
- Follow the existing code style (enforced by `ruff format`).

## Releasing (maintainers)

1. Bump `version` in `pyproject.toml` and `__version__` in
   `src/polite_http/__init__.py` to the next `X.Y.Z` release.
2. Replace the `## [Unreleased]` heading in `CHANGELOG.md` with
   `## [X.Y.Z] - YYYY-MM-DD` (so GitHub `main` has no empty `Unreleased`
   section) and add the `[X.Y.Z]` release/compare link at the bottom.
3. Once the version bump lands, release automation pushes the `Release vX.Y.Z`
   commit to GitHub `main`, which runs [`CI`](.github/workflows/ci.yml). Once
   `CI` passes, the [`publish`](.github/workflows/publish.yml) workflow builds
   the distributions, creates the `vX.Y.Z` GitHub Release populated from
   `CHANGELOG.md`, and uploads the distributions to PyPI via Trusted Publishing.

## License

By contributing, you agree that your contributions will be licensed under the
[Apache License 2.0](LICENSE).
