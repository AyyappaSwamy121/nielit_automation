# NIELIT Registration Desk

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Release](https://img.shields.io/badge/Release-v1.0.0-green.svg)](CHANGELOG.md)
[![Python](https://img.shields.io/badge/Python-3.10%E2%80%933.14-blue.svg)](https://www.python.org/)
[![Django](https://img.shields.io/badge/Django-5.2-092E20.svg)](https://www.djangoproject.com/)
[![Chrome Extension](https://img.shields.io/badge/Chrome%20Extension-MV3-4285F4.svg)](nielit_extension/manifest.json)

A Django operator workbench with a companion Manifest V3 Chrome Extension and Playwright automation engine for validating institutional student Excel sheets, preparing Google Drive photos/signatures/thumbs, and auto-filling the official NIELIT student registration portal side-by-side without bypassing OTP, CAPTCHA, or manual submission controls.

---

## Problem Statement

Institutional operators registering large student batches on `student.nielit.gov.in` face repetitive, error-prone manual workflows: reconciling multi-sheet Excel responses, manually downloading and resizing Google Drive photos/signatures/thumb impressions to strict NIELIT JPEG and filename limits (`< 13` characters), navigating multi-frame ASP.NET postbacks, handling dependent state/centre/district dropdowns, and re-entering 30+ fields per candidate.

**NIELIT Registration Desk** solves this by separating local verification from supervised portal entry:

- **Excel Import & Conflict Detection (`registration/importer.py`, `registration/schema.py`):** Reads `.xlsx` workbooks via OpenPyXL, supports sheet selection and college/admission filters, flags cross-sheet identity conflicts instead of silently overwriting, splits long addresses into 30-character lines, and enforces validation gates before portal launch.
- **Automatic Google Drive Image Sync (`registration/documents.py`):** Automatically fetches `Photo`, `Signature`, and `Thumb` links from Google Drive, validates image bytes with Pillow (rejecting restricted HTML links), resizes/compresses to NIELIT JPEG constraints, caches locally under `media/portal_cache/c_<pk>/`, and guarantees ultra-short filenames (`photo.jpg`, `sign.jpg`, `thumb.jpg` — strictly `< 13` chars).
- **Zero-Latency Split-Screen Chrome Extension (`nielit_extension/`):** Opens/reuses a right-half Chrome window alongside the left-half Django Desk, navigates `Apply Online` -> candidate's dynamic course -> `Declaration` -> `I Agree`, fills mapped fields cleanly in exact order (`mappingList`), dismisses the NIELIT accreditation `Alert!` modal, uploads the 3 images, checks `Same as Permanent Address` (`#chkSame`), and focuses the CAPTCHA box (`#txtcode`) for manual verification and submission.
- **Dynamic Course & District Matching (`portal_filler.js`, `portal.py`, `automation_session.py`):** Dynamically matches student courses against NIELIT's full course catalog (`allCourses.aspx`), resets cleanly if an open portal tab is on a different course, resolves cross-course centre accreditation codes, and protects `#ddlPState` -> `#ddlPdistrict` against ASP.NET `UpdatePanel` races and district spelling variations.
- **Playwright Fallback & CLI (`registration/automation_session.py`, `registration/management/commands/portal.py`):** Provides an alternate `PersistentPortalWorker` desktop/server session and `python manage.py portal` CLI command sharing the exact same payload and validation rules.

---

## Prerequisites

- **Python:** 3.10 – 3.14 (64-bit Python 3.11+ recommended)
- **Google Chrome** (for the recommended MV3 Chrome Extension split-screen workflow) and/or **Playwright Chromium** (installed via `playwright install chromium` for server/CLI mode)
- **Node.js** *(optional, only needed for running `node --check` on extension JS during development)*

---

## Installation & Quick Start

### Option A: Windows One-Click Setup

```bat
:: Double-click StartDesk.bat (or run from Command Prompt)
StartDesk.bat
```

`StartDesk.bat` calls `install.bat` on first run to create `.venv/`, install `requirements.txt`, install Playwright Chromium into `local_data/ms-playwright/`, run database migrations, prompt for a superuser account, and launch `http://127.0.0.1:8765/`.

### Option B: Manual Local Setup (Windows / Linux / macOS)

```bash
git clone https://github.com/AyyappaSwamy121/nielit_automation.git
cd nielit_automation

# 1. Create and activate a virtual environment
python -m venv .venv
# Windows PowerShell:
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
# Linux / macOS:
# ./.venv/bin/python -m pip install -r requirements.txt

# 2. (Optional, for Playwright CLI / server worker) Install Chromium
.\.venv\Scripts\python.exe -m playwright install chromium

# 3. Initialize database and create an operator login
.\.venv\Scripts\python.exe manage.py migrate
.\.venv\Scripts\python.exe manage.py createsuperuser

# 4. Run checks and start the local development server
.\.venv\Scripts\python.exe manage.py check
.\.venv\Scripts\python.exe manage.py runserver 127.0.0.1:8000
```

### Option C: Chrome Extension Setup (Recommended for Operators)

1. Open Google Chrome and navigate to `chrome://extensions`.
2. Toggle **Developer mode** ON.
3. Click **Load unpacked** and select the [`nielit_extension/`](nielit_extension/) folder (or click **Download Chrome Extension** from the Desk UI and unzip it).
4. Sign in to the Desk (`http://127.0.0.1:8000/` or your deployed HTTPS Desk URL), open any verified applicant, tick the confirmation checkbox, and click **Launch / Fill Portal Form Now**.

### Option D: Production Server Deployment

Copy `.env.example` to `.env` and configure `DJANGO_SECRET_KEY`, `DJANGO_DEBUG=False`, `DJANGO_ALLOWED_HOSTS`, and `DJANGO_CSRF_TRUSTED_ORIGINS`.

**Linux (Gunicorn + WhiteNoise):**
```bash
chmod +x build.sh start_prod.sh
./build.sh
./start_prod.sh
```

**Windows Server (Waitress):**
```bat
StartProd.bat
```

> **Note:** Production runners intentionally use **1 worker process with 4 threads** so `PersistentPortalWorker` and SQLite remain synchronized without lock contention.

---

## Usage Examples

```bash
# Run the local Django Desk
python manage.py runserver 127.0.0.1:8000

# Run supervised Playwright CLI automation for a specific Ready applicant ID
python manage.py portal 1152

# Dry-run static checks and run the full test suite (57 tests)
python manage.py check
python manage.py test -v 2

# Validate Chrome Extension scripts (if Node.js is installed)
node --check nielit_extension/background.js
node --check nielit_extension/desk_bridge.js
node --check nielit_extension/portal_filler.js
```

---

## Project Structure

```text
nielit_automation/
├── config/                         # Django project settings, root URLs, and WSGI entry point
│   ├── settings.py
│   ├── urls.py
│   └── wsgi.py
├── registration/                   # Core Django application
│   ├── automation_session.py       # Persistent split-screen Playwright worker & DOM prerequisite runner
│   ├── documents.py                # Google Drive downloader, Pillow image validator/resizer, <13-char cache
│   ├── importer.py                 # OpenPyXL multi-sheet importer & conflict detector
│   ├── management/commands/
│   │   └── portal.py               # Core field-fill engine, matchers, and `manage.py portal` CLI
│   ├── migrations/
│   ├── models.py                   # ImportBatch, Applicant, Document, Activity models
│   ├── schema.py                   # Field aliases, validation rules, address splitter
│   ├── tests.py                    # 57 unit & integration tests (offline mocked Playwright/Drive)
│   ├── urls.py
│   └── views.py                    # Dashboard, import, inline review, Drive sync & extension endpoints
├── nielit_extension/               # Manifest V3 Chrome Extension
│   ├── background.js               # Window bounds, active run state (`mappingList`), frame reinjection
│   ├── desk_bridge.js              # Origin-scoped bridge between Django Desk and extension worker
│   ├── manifest.json               # MV3 manifest
│   └── portal_filler.js            # Dynamic course clicker, batched filler, modal & postback handler
├── templates/                      # Django HTML templates (dashboard, upload, configure, detail, login)
├── static/desk.css                 # Desk UI stylesheet
├── portal_mapping.json             # Declarative portal URL, prerequisite & field selector map
├── requirements.txt                # Pinned dependency bounds
├── .env.example                    # Environment configuration template
├── build.sh / start_prod.sh        # Linux build & Gunicorn startup scripts
├── install.bat / StartDesk.bat / StartProd.bat  # Windows local & production batch launchers
├── CHANGELOG.md
├── CODE_OF_CONDUCT.md
├── CONTRIBUTING.md
├── SECURITY.md
└── LICENSE
```

---

## Documentation & Policies

- [Contributing Guidelines](CONTRIBUTING.md)
- [Code of Conduct](CODE_OF_CONDUCT.md)
- [Security Policy](SECURITY.md)
- [Changelog](CHANGELOG.md)
- [MIT License](LICENSE)
