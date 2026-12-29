# Repository Guidelines

## Project Structure

This repository is a starter template for small Python packages. Put package code in `src/` and tests in `tests/`; both currently contain only package initializers. Keep development notes in `docs/` and images or other documentation assets in `docs/images/`. Project metadata, dependencies, and tool configuration live in `pyproject.toml`. CI workflows are in `.github/workflows/`.

## Setup and Development

Use Python 3.14 and Poetry. Install project and development dependencies with:

```bash
poetry install
poetry run pre-commit install
```

Run commands through `poetry run` so local development uses the project environment. This template does not define an application entry point or run command; add one only when the project built from this template needs it.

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
