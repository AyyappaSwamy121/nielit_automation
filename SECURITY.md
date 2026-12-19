# Security Policy

## Supported Versions

Security fixes and maintenance updates are provided for the following release series:

| Version | Supported          |
| ------- | ------------------ |
| 1.0.x   | :white_check_mark: |
| < 1.0   | :x:                |

## Reporting a Vulnerability

Because this application handles student registration metadata, uploaded spreadsheets, identity identifiers, and local session keys, **please do not report security vulnerabilities through public GitHub issues**.

Instead, report vulnerabilities privately via one of the following channels:

1. **Email:** Send details to **ayyappaswamypragada@gmail.com** with the subject `[SECURITY] nielit_automation: <brief description>`.
2. **GitHub Security Advisories:** Open a private draft advisory on the repository's **Security** tab (`https://github.com/AyyappaSwamy121/nielit_automation/security/advisories/new`).

Please include as much of the following as possible:

- Affected component (`registration/`, `config/settings.py`, `nielit_extension/`, etc.)
- Steps to reproduce or proof-of-concept
- Potential impact (e.g., CSRF, path traversal, unauthorized document access, extension message injection)
- Suggested remediation if known

You should expect an initial acknowledgment within **48 hours** and a status update or remediation plan within **7 days**.

## Operational Security Practices

- Never commit `.env`, `local_data/`, `db.sqlite3`, `logs/`, `media/`, or student workbooks.
- Always configure a strong random `DJANGO_SECRET_KEY`, `DJANGO_DEBUG=False`, `DJANGO_ALLOWED_HOSTS`, and `DJANGO_CSRF_TRUSTED_ORIGINS` before deploying outside `127.0.0.1`.
- Automation stops strictly before OTP, CAPTCHA (`#txtcode`), and final submission—never modify this tool to bypass anti-bot or authentication controls.
