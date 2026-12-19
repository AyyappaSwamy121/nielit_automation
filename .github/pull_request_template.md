## Summary

Briefly describe the problem solved or feature added and link any related issue.

## Changes Made

- [ ] Django backend / views / schema / documents (`registration/`, `config/`)
- [ ] Chrome Extension (`nielit_extension/`)
- [ ] Portal mapping (`portal_mapping.json`)
- [ ] Tests (`registration/tests.py`)
- [ ] Documentation / deployment config

## Verification Checklist

- [ ] `python manage.py check` passed with zero issues
- [ ] `python manage.py test -v 2` passed cleanly
- [ ] `node --check` passed on modified files in `nielit_extension/`
- [ ] No `.env`, `local_data/`, `db.sqlite3`, student workbooks, or log files are staged
- [ ] Existing CAPTCHA / OTP / manual submission gates remain intact
