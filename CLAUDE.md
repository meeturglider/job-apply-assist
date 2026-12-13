# job-apply-assist

FastAPI app that tailors resumes to job descriptions using evidence from the candidate's own
resume. General engineering rules live in the parent `dev-repo/CLAUDE.md`; this file holds only
project facts.

## Commands

Run from the repo root with the project venv:

- Tests: `.venv/bin/python -m pytest -q`
- Lint and format: `.venv/bin/ruff check app tests` and `.venv/bin/ruff format --check app tests`
- Types: `.venv/bin/mypy app`
- Serve: `.venv/bin/job-assist serve --port 8765`. GitHub OAuth only works on port 8765.

All four checks must pass before a commit; CI (`.github/workflows/ci.yml`) runs the same ones.

## Layout

- `app/main.py`: FastAPI app, routes, auth middleware. `app/service.py`: analysis pipeline.
- `app/jd/` job description fetch and extraction, `app/matching/` scoring, `app/tailoring/`
  resume rewrite, `app/rendering/` PDF/DOCX/HTML output, `app/profile/` candidate sources.
- `app/auth.py`, `app/oauth.py`, `app/workspaces.py`: portal accounts and per-user storage.
- `app/web/`: single-page UI (`index.html`, `static/app.js`). `extension/`: Chrome prefill.

## Rules

- `/data/`, `.env` and generated output contain personal data: never commit or print them.
  `MASTER_RESUME.md` is tracked in this public repo, so it must never contain an email address or
  phone number: those live in the ignored `MASTER_RESUME.contact.md`, which is never committed or
  printed. Don't paste the resume into external services.
- Generated resume text must stay grounded in the candidate's evidence; don't add claims the
  source doesn't support.
- Portal mode is for invited users: keep `INVITE_EMAILS` and the startup guard in
  `Settings.portal_config_problems` intact. Every unsafe API route needs the CSRF check.
- Tests must not depend on the developer's `.env` (`tests/conftest.py` disables it).
- The LLM is local Ollama (`qwen3:8b`); a full analysis takes 1 to 4 minutes, so prefer
  `LLM_PROVIDER=none` in tests.
