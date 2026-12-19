# Contributing to NIELIT Registration Desk

Thank you for your interest in contributing to **NIELIT Registration Desk** (`nielit_automation`)! Please take a moment to review these guidelines before opening an issue or submitting a pull request.

## Code of Conduct

All contributors are expected to uphold our [Code of Conduct](CODE_OF_CONDUCT.md).

## Reporting Bugs

Before filing a new bug report, check existing issues to avoid duplicates. When submitting a report via the [Bug Report template](.github/ISSUE_TEMPLATE/bug_report.md), include:

- Execution mode (Chrome Extension `nielit_extension/`, Playwright desktop UI, `python manage.py portal` CLI, or server deployment)
- Python, Django, OS, and Chrome/Chromium versions
- Exact error message or server traceback (with any student PII redacted!)
- Steps to reproduce cleanly

## Proposing Features

Use the [Feature Request template](.github/ISSUE_TEMPLATE/feature_request.md). Proposals should preserve core project constraints:

- Zero silent data mutation during Excel import (conflict flagging over silent overwrites)
- Strict frontend and backend validation gates before automation triggers
- Operator-in-the-loop pause before CAPTCHA, OTP, and final portal submission
- Full thread/async safety (`SynchronousOnlyOperation` isolation for Playwright workers)

## Local Development Setup

```bash
git clone https://github.com/AyyappaSwamy121/nielit_automation.git
cd nielit_automation

# Windows (PowerShell)
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m playwright install chromium
.\.venv\Scripts\python.exe manage.py migrate

# Linux / macOS
python3 -m venv .venv
./.venv/bin/python -m pip install -r requirements.txt
./.venv/bin/python -m playwright install chromium
./.venv/bin/python manage.py migrate
```

To test the Chrome Extension (`nielit_extension/`) locally:

1. Open `chrome://extensions` and enable **Developer mode**.
2. Click **Load unpacked** and select `nielit_extension/`.
3. Start the Django server (`python manage.py runserver`) and click **Reload** on the extension card after any JS/manifest edit.

## Branching & Commit Conventions

- Create feature or bugfix branches off `main`:
  - `feat/<short-topic>`
  - `fix/<short-topic>`
  - `docs/<short-topic>`
- Write clear, imperative commit messages following [Conventional Commits](https://www.conventionalcommits.org/):
  - `feat: add dynamic course matcher for allCourses.aspx`
  - `fix: guard UpdatePanel postback on ddlPdistrict`
  - `docs: update deployment instructions in README`
  - `test: cover cross-course centre code matching`

## Verification Checklist Before Submitting a PR

Run all local checks and ensure everything passes with zero errors:

```bash
# Django checks & full test suite
python manage.py check
python manage.py test -v 2

# Chrome Extension JavaScript syntax checks (Node.js required)
node --check nielit_extension/background.js
node --check nielit_extension/desk_bridge.js
node --check nielit_extension/portal_filler.js
```

Note: `registration/tests.py` mocks network/browser interactions so tests run deterministically offline without touching external services. Never commit test databases, `.env` secrets, student spreadsheets, or cached images.
