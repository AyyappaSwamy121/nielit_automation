# Changelog

All notable changes to **NIELIT Registration Desk** (`nielit_automation`) will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.0.0] - 2026-12-19

### Added
- **Excel Bulk Workbook Importer (`registration/importer.py`, `registration/schema.py`):**
  - Header-above/below-title sheet detection, optional college & admission filtering, cross-sheet conflict flagging, and duplicate prevention.
  - Validation rules covering identity numbers, addresses (word-preserving 30-char line splitting), parent name normalization, optional `guardian_mobile` format validation, and required candidate fields.
- **Automatic Google Drive Image Sync & Caching (`registration/documents.py`):**
  - Parses `/open?id=`, `/file/d/<id>/`, and `/uc?id=` Drive URLs, handles `confirm=t` redirects, validates responses with Pillow, rejects restricted HTML responses with per-field errors, resizes/compresses to NIELIT JPEG limits, and enforces `< 13`-character filenames (`photo.jpg`, `sign.jpg`, `thumb.jpg`) under `media/portal_cache/c_<pk>/`.
  - Background cache pre-warming when opening candidate detail pages and optional manual file override fallback.
- **Zero-Latency Manifest V3 Chrome Extension (`nielit_extension/`):**
  - Side-by-side split-screen Chrome window management (`background.js`), authenticated Django desk bridge (`desk_bridge.js`), and DOM portal filler (`portal_filler.js`).
  - Ordered `mappingList` preservation in `chrome.storage.session`, static-URL prerequisite transitions (`Apply Online` -> dynamic course matching across `allCourses.aspx` -> `Declaration` -> `I Agree`), open-form course-mismatch reset, and downloadable zipped extension bundle (`/extension/download/`).
- **Split-Screen Playwright Automation & CLI (`registration/automation_session.py`, `registration/management/commands/portal.py`):**
  - Single persistent browser reuse across candidates via thread-isolated `PersistentPortalWorker` (`queue.Queue` isolation preventing `SynchronousOnlyOperation`), inline missing-data completion & `Save & Fill Portal Form Now`, and `python manage.py portal` CLI compatibility.
  - Dynamic course matching across NIELIT's course catalog, cascading `1.2.1` (`#DdlAccState`) -> `1.2.2` (`#DdlAccCentre`) with `"Alert!"` `Close` modal dismissal, cross-course centre prefix fallback, `#ddlPState` -> `#ddlPdistrict` UpdatePanel race guards + fuzzy/alias matching, Section 5 `#chkSame` checkbox automation, batched plain-text filling, CAPTCHA `#txtcode` focus, and manual submission pause.
- **Production & Deployment Support (`config/settings.py`, `build.sh`, `start_prod.sh`, `StartDesk.bat`, `StartProd.bat`):**
  - Environment-driven settings (`.env.example`), WhiteNoise static serving, SQLite WAL mode / optional `DATABASE_URL` PostgreSQL support, single-worker threaded Gunicorn/Waitress runners, headless display fallback, and comprehensive unit/integration test suite (`registration/tests.py`).
- **Open-Source Governance & CI:**
  - `LICENSE` (MIT), `README.md`, `CONTRIBUTING.md`, `CODE_OF_CONDUCT.md`, `SECURITY.md`, `.github/` issue/PR templates, and GitHub Actions CI workflow (`.github/workflows/ci.yml`).
