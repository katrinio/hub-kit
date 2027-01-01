# Repository Guidelines

## Project Structure

`hub-kit` is a library of shared building blocks for The Hub applications (Postbox, roll, cockpit). Package code lives in `src/hub_kit/`, grouped by area (`auth/`, ...), one module per provider or concern. Tests are in `tests/`. Project metadata, dependencies, and tool configuration live in `pyproject.toml`. CI workflows in `.github/workflows/` call the reusable workflows from `katrinio/shared-utils`.

Keep the library free of application logic: users, invitations, and framework routes belong to the apps. So do the sessions themselves: their table, transactions, cookies, and CSRF. `hub_kit.auth.sessions` holds only the shared rules (token, digest, time limits); do not add storage to it. A module that needs third-party packages declares them as an optional extra in `[project.optional-dependencies]` and also adds them to the `dev` group so tests can import them. Ship `py.typed` so apps type-check against the package.

## Setup and Development

Use Python 3.15 and Poetry for development. 3.15 is the only supported version: CI tests nothing older, and code needs no workarounds for it. Applications that have not moved yet stay on the last `1.x` release. Install project and development dependencies with:

```bash
poetry install
poetry run pre-commit install
```

Run commands through `poetry run` so local development uses the project environment. This is a library: it has no entry point or run command.

## Code Style

Use four spaces for Python indentation and keep lines to 120 characters. Ruff handles linting, import sorting, and formatting; Mypy checks `src/` with untyped definitions disallowed. Name modules and functions in `snake_case`, classes in `PascalCase`, and constants in `UPPER_SNAKE_CASE`. Follow `.editorconfig` for text-file whitespace and newline settings.

## Tests and Quality Checks

Write Pytest tests under `tests/`, using `test_*.py` files and `test_*` functions. Keep tests focused on observable behavior and place reusable fixtures alongside the tests that use them. Run the same checks locally that CI runs:

```bash
poetry run ruff check .
poetry run mypy src
poetry run pytest tests --cov=src
```

## Commits and Pull Requests

Use Conventional Commit prefixes: `feat:` for a feature, `fix:` for a bug fix, and `docs:`, `test:`, `ci:`, or `refactor:` for the corresponding work. A `feat!:` prefix or `BREAKING CHANGE:` footer marks a breaking change. These messages drive automated releases from `main`. Pull requests should explain the change and its impact, link related issues when applicable, and pass the quality checks; include screenshots only when changing visual assets or user-facing interfaces.

## Configuration and Secrets

Keep credentials and machine-specific settings out of the repository. Add dependencies through Poetry and update the lockfile with dependency changes so CI and local installs stay aligned.
