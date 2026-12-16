import asyncio
from concurrent.futures import ThreadPoolExecutor
import ctypes
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import re
import threading
import time
from urllib.parse import urlparse
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections, transaction
from playwright.sync_api import sync_playwright, Error as BrowserError
from registration.documents import PORTAL_IMAGE_FIELDS, ensure_short_portal_file, prepare_portal_images
from registration.models import Applicant, Activity
from registration.schema import DEFAULTS, normalize_parent_name, split_address, validate

FALLBACK_SCREEN = (1920, 1080)
logger = logging.getLogger(__name__)
_FILL_TRIGGERS_LOCK = threading.Lock()
_FILL_TRIGGERS = {}


def request_fill_now(candidate_id, force=False, extra_files=None):
    """Signal an active split-screen browser worker to fill visible fields immediately."""
    with _FILL_TRIGGERS_LOCK:
        entry = _FILL_TRIGGERS.get(candidate_id)
        if entry:
            if entry.get('is_filling'):
                return False, 'busy', 'Auto-fill is already in progress. Please wait.'
            if extra_files:
                entry['extra_files'] = dict(extra_files)
            entry['manual'] = True
            entry['force'] = bool(force)
            entry['event'].set()
            msg = 'Re-filling visible fields and images...' if force else 'Downloading Drive images & filling...'
            return True, 'ok', msg

    from registration.automation_session import portal_worker
    snap = portal_worker.get_snapshot()
    if not snap['browser_open']:
        return False, 'inactive', 'No active NIELIT browser session found. Unlock for retry and relaunch if closed.'
    if snap['is_filling']:
        return False, 'busy', 'Auto-fill is already in progress. Please wait.'

    applicant = Applicant.objects.get(pk=candidate_id)
    data, files = build_candidate_payload(applicant)
    if extra_files:
        files.update(extra_files)
    config = load_portal_mapping()

    def _run_fill():
        close_old_connections()
        try:
            res = portal_worker.submit_command(
                'FILL_ONLY',
                candidate_id,
                data,
                files,
                config['fields'],
                config['url'],
                prerequisites=config.get('prerequisites', {}),
                force=force,
            )
            if res.get('status') == 'Filled':
                completed = res.get('completed', [])
                pending = res.get('pending', [])
                notes = [m for m in pending if m.startswith(('photo:', 'signature:', 'thumb:')) and 'not uniquely visible' not in m]
                _record_fill_attempt(candidate_id, len(completed), len(pending), mark_filled=True, upload_notes=notes)
            elif not res.get('ok') and res.get('error'):
                Activity.objects.create(applicant_id=candidate_id, event='Portal fill note', detail=res['error'][:500])
        finally:
            close_old_connections()

    threading.Thread(target=_run_fill, daemon=True).start()
    msg = 'Re-filling visible fields and images...' if force else 'Downloading Drive images & filling...'
    return True, 'ok', msg


def get_session_fill_state(candidate_id):
    with _FILL_TRIGGERS_LOCK:
        entry = _FILL_TRIGGERS.get(candidate_id)
        if entry:
            return {
                'active': True,
                'is_filling': bool(entry.get('is_filling')),
                'filled_count': sum(len(v) for v in entry.get('filled_fields_by_url', {}).values()),
            }
    from registration.automation_session import portal_worker
    return portal_worker.get_session_fill_state(candidate_id)


def official(url):
    u = urlparse(url)
    host = u.hostname or ''
    return u.scheme == 'https' and (
        host == 'nielit.gov.in'
        or host.endswith('.nielit.gov.in')
        or host == 'nielit.in'
        or host.endswith('.nielit.in')
    )


def _configured_fallback_screen():
    try:
        w = int(os.environ.get('PORTAL_SCREEN_WIDTH') or getattr(settings, 'PORTAL_SCREEN_WIDTH', FALLBACK_SCREEN[0]))
        h = int(os.environ.get('PORTAL_SCREEN_HEIGHT') or getattr(settings, 'PORTAL_SCREEN_HEIGHT', FALLBACK_SCREEN[1]))
        if w >= 640 and h >= 480:
            return w, h
    except (TypeError, ValueError):
        pass
    return FALLBACK_SCREEN


def resolve_portal_headless():
    """Determine Chromium headless mode from PORTAL_DISPLAY_MODE / PORTAL_HEADLESS and display availability."""
    mode = (os.environ.get('PORTAL_DISPLAY_MODE') or getattr(settings, 'PORTAL_DISPLAY_MODE', '') or '').strip().lower()
    raw_headless = (os.environ.get('PORTAL_HEADLESS') or getattr(settings, 'PORTAL_HEADLESS', '') or '').strip().lower()
    if mode == 'headless' or raw_headless in ('1', 'true', 'yes', 'on'):
        return True
    if os.name != 'nt' and not os.environ.get('DISPLAY') and not os.environ.get('WAYLAND_DISPLAY'):
        logger.warning('No X11/Wayland DISPLAY detected on non-Windows host; falling back to headless Chromium.')
        return True
    return False


def detect_screen_resolution():
    """Detect primary monitor usable dimensions with safe cross-platform env fallback."""
    if os.name == 'nt':
        try:
            class RECT(ctypes.Structure):
                _fields_ = [
                    ('left', ctypes.c_long),
                    ('top', ctypes.c_long),
                    ('right', ctypes.c_long),
                    ('bottom', ctypes.c_long),
                ]

            rect = RECT()
            if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0):
                w, h = rect.right - rect.left, rect.bottom - rect.top
                if w >= 640 and h >= 480:
                    return w, h
            w = ctypes.windll.user32.GetSystemMetrics(0)
            h = ctypes.windll.user32.GetSystemMetrics(1)
            if w >= 640 and h >= 480:
                return w, h
        except Exception:
            pass
    try:
        import tkinter as tk
        root = tk.Tk()
        root.withdraw()
        w, h = root.winfo_screenwidth(), root.winfo_screenheight()
        root.destroy()
        if w >= 640 and h >= 480:
            return w, h
    except Exception:
        pass
    return _configured_fallback_screen()


def calculate_split_geometry(width=None, height=None):
    """Return left-half and right-half window coordinates for split-screen layout."""
    try:
        w = int(width) if width is not None else 0
        h = int(height) if height is not None else 0
    except (TypeError, ValueError):
        w, h = 0, 0
    if w < 640 or h < 480:
        w, h = detect_screen_resolution()
    half = w // 2
    return {
        'screen_width': w,
        'screen_height': h,
        'left': {'x': 0, 'y': 0, 'width': half, 'height': h},
        'right': {'x': half, 'y': 0, 'width': w - half, 'height': h},
    }


def get_screen_geometry(width=None, height=None):
    """Safe cross-platform screen split-geometry helper for server and desktop runs."""
    return calculate_split_geometry(width, height)


def load_portal_mapping():
    config = json.loads((settings.BASE_DIR / 'portal_mapping.json').read_text(encoding='utf-8'))
    override_url = (os.environ.get('PORTAL_BASE_URL') or getattr(settings, 'PORTAL_BASE_URL', '') or '').strip()
    if override_url and official(override_url):
        config['url'] = override_url
    if not official(config.get('url', '')):
        raise CommandError('Configure an official HTTPS NIELIT URL first.')
    return config


def build_candidate_payload(applicant):
    """Build normalized pure-Python field dict and available document paths for an applicant."""
    data = dict(applicant.data)
    data['centre_state'] = data.get('centre_state') or data.get('institute_state') or DEFAULTS['centre_state']
    data['centre'] = data.get('centre') or DEFAULTS['centre']
    if data.get('father') or data.get('father_name'):
        data['father'] = normalize_parent_name(data.get('father') or data.get('father_name'))
    if data.get('mother') or data.get('mother_name'):
        data['mother'] = normalize_parent_name(data.get('mother') or data.get('mother_name'))
    for i, line in enumerate(split_address(data.get('address', '')) or [], 1):
        data['address' + str(i)] = line
    files = {}
    for doc in applicant.documents.all():
        try:
            path = doc.file.path
        except (ValueError, NotImplementedError):
            continue
        if path and os.path.isfile(path):
            if doc.kind in PORTAL_IMAGE_FIELDS:
                path = ensure_short_portal_file(applicant.pk, doc.kind, path)
            files[doc.kind] = path
    return data, files


def _run_db_sync(fn, *args, **kwargs):
    """Run synchronous Django ORM work outside any active asyncio event loop."""
    def _worker():
        close_old_connections()
        try:
            return fn(*args, **kwargs)
        finally:
            close_old_connections()

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return _worker()
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(_worker).result()


def _visible_enabled_matches(page, spec):
    matches = []
    allow_hidden = spec.get('type') == 'file'
    for frame in page.frames:
        if not official(frame.url):
            continue
        locators = []
        if spec.get('selector'):
            locators.append(frame.locator(spec['selector']))
        for label in spec.get('labels', []):
            locators.append(frame.get_by_label(label, exact=True))
        for label in spec.get('labels', []):
            locators.append(frame.get_by_label(label, exact=False))
        for locator in locators:
            try:
                count = locator.count()
            except BrowserError:
                continue
            for i in range(count):
                element = locator.nth(i)
                try:
                    if element.is_enabled() and (allow_hidden or element.is_visible()):
                        matches.append((frame, element))
                except BrowserError:
                    continue
            if matches:
                return matches
    return matches


def locate(page, spec):
    matches = _visible_enabled_matches(page, spec)
    return matches[0][1] if len(matches) == 1 else None


def _norm_text(text):
    return re.sub(r'[^a-z0-9]+', ' ', str(text or '').casefold()).strip()


def _norm_spaceless(text):
    return re.sub(r'[^a-z0-9]+', '', str(text or '').casefold())


_OPTION_ALIASES = {
    'applied_as': {'through institute': 'nielit center accredited institute'},
    'category': {
        'obc': 'other backward class',
        'sc': 'scheduled caste',
        'st': 'scheduled tribe',
        'oc': 'general',
    },
    'religion': {
        'hindu': 'hinduism',
        'christian': 'christianity',
        'muslim': 'islam',
    },
    'district': {
        'ysr kadapa': 'kadapa',
        'cuddapah': 'kadapa',
        'spsr nellore': 'sri potti sri ramulu nellore',
        'nellore': 'sri potti sri ramulu nellore',
        'trichy': 'tiruchirappalli',
        'tuticorin': 'thoothukudi',
        'tanjore': 'thanjavur',
    },
    'course': {
        'aida': 'ai development associate',
        'artificial intelligence development associate': 'ai development associate',
        'ccc': 'course on computer concepts',
        'bcc': 'basic computer course',
        'acc': 'awareness in computer concepts',
        'ecc': 'ecc',
        'cccp': 'ccc plus',
        'o level': 'o level',
        'a level': 'a level',
        'b level': 'b level',
        'c level': 'c level',
    },
}


def _strip_district_noise(text):
    return re.sub(r'\b(district|distt?)\b', ' ', str(text or ''), flags=re.IGNORECASE).strip()


def _levenshtein_similarity(a, b):
    s = _norm_spaceless(a)
    t = _norm_spaceless(b)
    if not s or not t:
        return 0.0
    if s == t:
        return 1.0
    m, n = len(s), len(t)
    dp = list(range(n + 1))
    for i in range(1, m + 1):
        prev = dp[0]
        dp[0] = i
        for j in range(1, n + 1):
            tmp = dp[j]
            dp[j] = prev if s[i - 1] == t[j - 1] else 1 + min(prev, dp[j], dp[j - 1])
            prev = tmp
    return 1.0 - (dp[n] / max(m, n))


def _extract_course_codes(raw):
    codes = []
    for inner in re.findall(r'\(([^()]{1,32})\)', str(raw or '')):
        inner = inner.strip()
        if re.match(r'^[A-Z0-9][A-Z0-9/_-]*$', inner, flags=re.IGNORECASE):
            codes.append(inner.lower())
    return codes


def _canonical_course_name(raw):
    s = str(raw or '')
    s = s.replace('’', "'").replace('‘', "'").replace('“', '"').replace('”', '"')
    s = s.replace('&', ' and ')
    s = re.sub(
        r'\(([A-Z]{1,5}/[0-9A-Z/_-]+|VL\d+-\d+|DVP-[A-Z]+|MAT-O|CCCP?|BCC|ACC|ECC|[OABC])\)\s*$',
        '',
        s,
        flags=re.IGNORECASE,
    )
    s = re.sub(r'\(([A-Z]{1,5}/[0-9A-Z/_-]+)\)', '', s, flags=re.IGNORECASE)
    n = _norm_text(s)
    for k, target in _OPTION_ALIASES.get('course', {}).items():
        if n == k:
            return target
    return n


def _courses_match(a, b):
    ca = _canonical_course_name(a)
    cb = _canonical_course_name(b)
    if not ca or not cb:
        return False
    if ca == cb:
        return True
    comp_a = _norm_spaceless(ca)
    comp_b = _norm_spaceless(cb)
    if comp_a and comp_b and comp_a == comp_b:
        return True
    codes_a = _extract_course_codes(a)
    codes_b = set(_extract_course_codes(b))
    if codes_a and any(c in codes_b for c in codes_a):
        return True
    if min(len(comp_a), len(comp_b)) >= 8 and (comp_a in comp_b or comp_b in comp_a):
        return True
    return False


def _score_course_candidate(link_text, target_course):
    raw_link = str(link_text or '').strip()
    raw_target = str(target_course or '').strip()
    if not raw_link or not raw_target:
        return 0
    if raw_link.casefold() == raw_target.casefold():
        return 1000
    t_codes = _extract_course_codes(raw_target)
    l_codes = set(_extract_course_codes(raw_link))
    if t_codes and any(c in l_codes for c in t_codes):
        return 950
    c_link = _canonical_course_name(raw_link)
    c_target = _canonical_course_name(raw_target)
    if c_link and c_target and c_link == c_target:
        return 900
    comp_link = _norm_spaceless(c_link)
    comp_target = _norm_spaceless(c_target)
    if comp_link and comp_target and comp_link == comp_target:
        return 850
    if len(c_target) >= 6 and c_link and (c_link in c_target or c_target in c_link):
        return max(600, 800 - abs(len(comp_link) - len(comp_target)))
    stop = {'of', 'in', 'for', 'and', 'the', 'to', 'on', 'with', 'using', 'level', 'course'}
    t_tokens = [w for w in c_target.split() if w and w not in stop]
    l_tokens = set(w for w in c_link.split() if w and w not in stop)
    if t_tokens and l_tokens:
        common = sum(1 for w in t_tokens if w in l_tokens)
        overlap = (2.0 * common) / (len(t_tokens) + len(l_tokens))
        if overlap >= 0.78:
            return int(round(500 + overlap * 200))
    return 0


def _get_open_form_course_name(page):
    frames = [page] + [f for f in getattr(page, 'frames', []) if f is not getattr(page, 'main_frame', None)]
    for target in frames:
        try:
            body = target.inner_text('body')
        except Exception:
            continue
        if not isinstance(body, str):
            continue
        m = re.search(r'REGISTRATION APPLICATION FORM FOR COURSE\s*[–\-:]\s*([^\r\n]+)', body, flags=re.IGNORECASE)
        if m:
            return m.group(1).strip()
    return ''


def _strip_centre_prefix(text):
    return re.sub(r'^[A-Z0-9]+/[0-9A-Z/_-]+\s*[–\-]\s*', '', str(text or ''), flags=re.IGNORECASE).strip()


def _match_select_option(options, value, field=''):
    raw_val = str(value or '').strip()
    if not raw_val:
        return None
    non_empty = [o for o in options if not o.strip().startswith('--') and o.strip() != '']
    val_cf = raw_val.casefold()
    exact = [o for o in non_empty if o.strip().casefold() == val_cf]
    if len(exact) == 1:
        return exact[0]

    eng_prefix = [o for o in non_empty if o.split('/')[0].strip().casefold() == val_cf]
    if len(eng_prefix) == 1:
        return eng_prefix[0]

    clean_raw = _strip_district_noise(raw_val) if field == 'district' else raw_val
    val_norm = _norm_text(clean_raw)
    if field in _OPTION_ALIASES:
        for alias_key, target in _OPTION_ALIASES[field].items():
            if val_norm == alias_key or (len(alias_key) >= 4 and val_norm.startswith(alias_key + ' ')):
                val_norm = target
                break

    def _opt_first(o):
        part = o.split('/')[0]
        return _norm_text(_strip_district_noise(part) if field == 'district' else part)

    def _opt_full(o):
        return _norm_text(_strip_district_noise(o) if field == 'district' else o)

    norm_exact = [o for o in non_empty if _opt_first(o) == val_norm or _opt_full(o) == val_norm]
    if len(norm_exact) == 1:
        return norm_exact[0]

    val_compact = _norm_spaceless(val_norm)
    if val_compact:
        compact_exact = [
            o for o in non_empty
            if _norm_spaceless(_opt_first(o)) == val_compact or _norm_spaceless(_opt_full(o)) == val_compact
        ]
        if len(compact_exact) == 1:
            return compact_exact[0]

    best_opt, best_sim, second_sim = None, 0.0, 0.0
    if field in ('district', 'centre', 'state') and len(val_compact) >= 4:
        for o in non_empty:
            sim = max(
                _levenshtein_similarity(_opt_first(o), val_norm),
                _levenshtein_similarity(_opt_full(o), val_norm),
            )
            if sim > best_sim:
                second_sim = best_sim
                best_sim = sim
                best_opt = o
            elif sim > second_sim:
                second_sim = sim
        if best_opt and best_sim >= 0.85 and (best_sim - second_sim) >= 0.08:
            return best_opt

    if len(val_norm) >= 5:
        prefix_matches = [
            o for o in non_empty
            if _opt_first(o) and (_opt_first(o).startswith(val_norm) or val_norm.startswith(_opt_first(o)))
        ]
        if len(prefix_matches) == 1:
            return prefix_matches[0]
        if len(val_compact) >= 5:
            substr_matches = [
                o for o in non_empty
                if _norm_spaceless(_opt_full(o)) and (
                    val_compact in _norm_spaceless(_opt_full(o)) or _norm_spaceless(_opt_full(o)) in val_compact
                )
            ]
            if len(substr_matches) == 1:
                return substr_matches[0]

    # Fallback for centre across courses where accreditation code differs (IT/2026/00141-9 vs EL/04921-9)
    if field == 'centre':
        centre_name = _norm_text(_strip_centre_prefix(raw_val))
        centre_compact = _norm_spaceless(centre_name)
        if len(centre_compact) >= 5:
            centre_hits = [
                o for o in non_empty
                if centre_compact in _norm_spaceless(_strip_centre_prefix(o))
                or _norm_spaceless(_strip_centre_prefix(o)) in centre_compact
            ]
            if len(centre_hits) == 1:
                return centre_hits[0]

    if field in ('district', 'centre', 'state') and len(val_compact) >= 4:
        if best_opt and best_sim >= 0.80 and (best_sim - second_sim) >= 0.08:
            return best_opt
    return None


def _wait_for_dependent_select(frame, dependent_selector, target_value='', timeout_ms=15000, prev_options=None, field=''):
    """Wait dynamically until a dependent <select> is enabled and populated."""
    target_compact = _norm_spaceless(target_value)
    stripped_centre = _norm_spaceless(_strip_centre_prefix(target_value)) if field == 'centre' else ''
    try:
        if prev_options:
            frame.wait_for_timeout(450)
        frame.wait_for_function(
            """([sel, target, altTarget]) => {
                const el = document.querySelector(sel);
                if (!el || el.disabled) return false;
                const opts = Array.from(el.options || []).filter(o => !o.text.trim().startsWith('--') && o.text.trim() !== '');
                if (!opts.length) return false;
                if (!target) return true;
                const matched = opts.some(o => {
                    const norm = o.text.toLowerCase().replace(/[^a-z0-9]+/g, '');
                    return norm === target || norm.includes(target) || target.includes(norm)
                        || (altTarget && (norm.includes(altTarget) || altTarget.includes(norm)));
                });
                return matched || opts.length >= 2;
            }""",
            arg=[dependent_selector, target_compact, stripped_centre],
            timeout=timeout_ms,
        )
        return True
    except BrowserError:
        return False


def _format_field_value(value, spec):
    fmt = spec.get('date_format')
    if fmt and value:
        try:
            return datetime.strptime(str(value).strip(), '%Y-%m-%d').strftime(fmt)
        except ValueError:
            pass
    return str(value)


def _dispatch_events(element):
    element.evaluate(
        "(e) => {"
        " e.dispatchEvent(new Event('input', {bubbles: true}));"
        " e.dispatchEvent(new Event('change', {bubbles: true}));"
        " e.dispatchEvent(new Event('blur', {bubbles: true}));"
        "}"
    )


def _fill_radio(matches, value):
    target = str(value).strip().casefold()
    radios = []
    for frame, element in matches:
        tag = element.evaluate('(e) => e.tagName.toLowerCase()')
        input_type = (element.get_attribute('type') or '').lower()
        if tag == 'input' and input_type == 'radio':
            radios.append((frame, element))
    if not radios:
        return None
    chosen = []
    for frame, radio in radios:
        val = (radio.get_attribute('value') or '').strip().casefold()
        rid = radio.get_attribute('id') or ''
        label_text = ''
        if rid:
            lbl = frame.locator(f'label[for="{rid}"]')
            if lbl.count() == 1:
                label_text = lbl.first.inner_text().strip().casefold()
        if not label_text:
            label_text = radio.evaluate(
                '(e) => (e.closest("label")?.innerText || e.parentElement?.innerText || "").trim()'
            ).casefold()
        eng_label = label_text.split('/')[0].strip()
        if val == target or label_text == target or eng_label == target:
            chosen.append(radio)
    if len(chosen) != 1:
        return False
    if not chosen[0].is_checked():
        chosen[0].check(timeout=3000)
        _dispatch_events(chosen[0])
    return True


def _perform_with_postback(frame, action_fn, expects_postback=False):
    if not expects_postback:
        action_fn()
        return
    try:
        with frame.expect_navigation(wait_until='domcontentloaded', timeout=15000):
            action_fn()
        frame.wait_for_load_state('domcontentloaded', timeout=5000)
    except BrowserError:
        pass


def _dismiss_portal_alert_modal(page, frame, timeout_ms=5000):
    """Dismiss NIELIT's 1.2.2 Accreditation Alert modal ('Close' / #CancleBtn) and wait until hidden."""
    frames_to_check = [frame] + [fr for fr in page.frames if fr != frame and official(fr.url)]
    close_selectors = (
        '#CancleBtn',
        '#PopUpPanel input[value="Close"]',
        '#PopUpPanel button:has-text("Close")',
        'input[type="submit"][value="Close"]',
        'input[type="button"][value="Close"]',
        'button:has-text("Close")',
        '[role="button"]:has-text("Close")',
    )
    for target_fr in frames_to_check:
        try:
            modal_loc = target_fr.locator('#PopUpPanel, .modalPopup:has-text("already enrolled")')
            modal_had_match = modal_loc.count() > 0
            if modal_had_match:
                try:
                    modal_loc.first.wait_for(state='visible', timeout=timeout_ms)
                except BrowserError:
                    pass
            for sel in close_selectors:
                btn_loc = target_fr.locator(sel)
                if btn_loc.count() == 0:
                    continue
                btn = btn_loc.first
                if not btn.is_visible():
                    continue
                btn_type = (btn.get_attribute('type') or '').lower()
                onclick = btn.get_attribute('onclick') or ''
                expects_postback = (
                    btn_type == 'submit'
                    or '__doPostBack' in onclick
                    or 'WebForm_DoPostBackWithOptions' in onclick
                )
                _perform_with_postback(
                    target_fr,
                    lambda: btn.click(timeout=3000),
                    expects_postback=expects_postback,
                )
                if modal_had_match:
                    try:
                        modal_loc.first.wait_for(state='hidden', timeout=timeout_ms)
                    except BrowserError:
                        pass
                return True
        except BrowserError:
            continue
    return False


def _maybe_fill_salutation(page, data):
    gender = str(data.get('gender', '')).strip().casefold()
    sal_map = {'male': 'mr.', 'female': 'ms.', 'transgender': 'others'}
    target = sal_map.get(gender)
    if not target:
        return
    for frame in page.frames:
        if not official(frame.url):
            continue
        sal = frame.locator('#ddlSalutaionName')
        try:
            if sal.count() == 1 and sal.first.is_visible() and sal.first.is_enabled():
                current = sal.first.evaluate('(e) => e.options[e.selectedIndex]?.text?.trim() || ""')
                if not current.startswith('--'):
                    return
                options = sal.first.locator('option').all_text_contents()
                match = [o for o in options if o.split('/')[0].strip().casefold() == target]
                if len(match) == 1:
                    onchange = sal.first.get_attribute('onchange') or ''
                    expects_postback = '__doPostBack' in onchange
                    _perform_with_postback(
                        frame,
                        lambda: sal.first.select_option(label=match[0], timeout=3000),
                        expects_postback=expects_postback,
                    )
                    if not expects_postback:
                        _dispatch_events(sal.first)
                return
        except BrowserError:
            continue


_BATCH_TEXT_FILL_JS = """(items) => {
    const results = {};
    for (const item of items) {
        const matches = Array.from(document.querySelectorAll(item.selector));
        const visible = matches.filter((el) => {
            const style = window.getComputedStyle ? window.getComputedStyle(el) : null;
            if (style && (style.display === 'none' || style.visibility === 'hidden')) return false;
            return Boolean(el.offsetParent !== null || (el.getClientRects && el.getClientRects().length > 0));
        });
        if (visible.length !== 1) {
            results[item.field] = matches.length === 0 ? 'not_found' : 'fallback';
            continue;
        }
        const el = visible[0];
        const tag = (el.tagName || '').toLowerCase();
        if (tag !== 'input' && tag !== 'textarea') {
            results[item.field] = 'fallback';
            continue;
        }
        const itype = (el.getAttribute('type') || 'text').toLowerCase();
        if (tag === 'input' && !['text', 'email', 'tel', 'number', 'search', 'url', ''].includes(itype)) {
            results[item.field] = 'fallback';
            continue;
        }
        if (el.disabled || el.readOnly) {
            results[item.field] = 'fallback';
            continue;
        }
        const onchange = el.getAttribute('onchange') || '';
        if (onchange.includes('__doPostBack')) {
            results[item.field] = 'fallback';
            continue;
        }
        const maxLen = el.getAttribute('maxlength');
        if (maxLen && /^\\d+$/.test(maxLen) && item.value.length > parseInt(maxLen, 10)) {
            results[item.field] = 'exceeds';
            continue;
        }
        const current = el.value || '';
        if (!item.force && current && current.trim() !== item.value.trim()) {
            results[item.field] = 'retained';
            continue;
        }
        if (item.force || current.trim() !== item.value.trim()) {
            el.value = item.value;
            el.dispatchEvent(new Event('input', { bubbles: true }));
            el.dispatchEvent(new Event('change', { bubbles: true }));
            el.dispatchEvent(new Event('blur', { bubbles: true }));
            if ((el.value || '') !== item.value) {
                results[item.field] = 'fallback';
                continue;
            }
        }
        results[item.field] = 'filled';
    }
    return results;
}"""


def _is_batchable_text_field(spec):
    return (
        bool(spec.get('selector'))
        and spec.get('type') not in ('file', 'checkbox', 'radio')
        and not spec.get('date_format')
        and not spec.get('wait_for_dependent')
        and not spec.get('dismiss_modal')
    )


def _batch_fill_text_fields(page, batch_items, force=False):
    """Fill contiguous plain-text selector fields in a single evaluate() call."""
    if not batch_items:
        return {}
    js_items = [
        {'field': f, 'selector': spec['selector'], 'value': str(val), 'force': bool(force)}
        for f, spec, val in batch_items
    ]
    targets = [page]
    main_frame = getattr(page, 'main_frame', None)
    for fr in getattr(page, 'frames', []):
        if fr is page or fr is main_frame:
            continue
        try:
            url = fr.url or ''
        except Exception:
            continue
        if official(url) and 'ImportantNotification' not in url:
            targets.append(fr)

    outcomes = {}
    remaining = js_items
    for target in targets:
        if not remaining:
            break
        try:
            res = target.evaluate(_BATCH_TEXT_FILL_JS, remaining)
        except Exception:
            continue
        if not isinstance(res, dict):
            continue
        next_remaining = []
        for item in remaining:
            status = res.get(item['field'])
            if status in ('filled', 'retained', 'exceeds'):
                outcomes[item['field']] = status
            elif status == 'fallback':
                outcomes[item['field']] = 'fallback'
            else:
                next_remaining.append(item)
        remaining = next_remaining
    return outcomes


def _focus_captcha_input(page):
    """Scroll NIELIT's Capture Code / CAPTCHA box into view and focus it for manual entry."""
    css_selectors = (
        '#txtcode',
        "input[name='txtcode']",
        "input[id*='captch' i]",
        "input[name*='captch' i]",
        "input[placeholder*='Capture' i]",
        "input[aria-label*='Capture' i]",
    )
    targets = []
    for fr in getattr(page, 'frames', []):
        try:
            url = fr.url or ''
        except Exception:
            continue
        if official(url) and 'ImportantNotification' not in url:
            targets.append(fr)
    if page not in targets:
        targets.append(page)

    for target in targets:
        selectors_and_labels = [(target.locator, sel, {}) for sel in css_selectors]
        if hasattr(target, 'get_by_label'):
            for label in ('Capture Code', 'Captcha'):
                selectors_and_labels.append((target.get_by_label, label, {'exact': False}))
        for fn, arg, kw in selectors_and_labels:
            try:
                loc = fn(arg, **kw)
                count = loc.count()
            except Exception:
                continue
            for i in range(count):
                el = loc.nth(i)
                try:
                    if el.is_visible() and el.is_enabled():
                        el.scroll_into_view_if_needed(timeout=2000)
                        el.focus(timeout=2000)
                        return True
                except Exception:
                    continue
    return False


def fill_fields(page, data, files, mapping, uploaded_files=None, filled_fields=None, force=False):
    completed, pending = [], []
    if not official(page.url):
        return [], ['Navigate to an official HTTPS NIELIT page.']

    dialogs = []

    def _on_dialog(dialog):
        try:
            dialogs.append(dialog.message)
            dialog.accept()
        except Exception:
            pass

    has_dialog_hooks = hasattr(page, 'on') and hasattr(page, 'remove_listener')
    if has_dialog_hooks:
        try:
            page.on('dialog', _on_dialog)
        except Exception:
            has_dialog_hooks = False

    def _fill_single_field(field, spec, value):
        try:
            matches = _visible_enabled_matches(page, spec)
            if not matches:
                if field == 'course':
                    open_course = _get_open_form_course_name(page)
                    if open_course and _courses_match(open_course, value):
                        completed.append(field)
                        if filled_fields is not None:
                            filled_fields.add(field)
                        return
                pending.append(field + ': not uniquely visible')
                return
            if len(matches) > 1:
                radio_result = _fill_radio(matches, value)
                if radio_result is True:
                    completed.append(field)
                    if filled_fields is not None:
                        filled_fields.add(field)
                elif radio_result is False:
                    pending.append(field + ': select radio option manually')
                else:
                    pending.append(field + ': not uniquely visible')
                return
            frame, element = matches[0]
            tag = element.evaluate('(e) => e.tagName.toLowerCase()')
            input_type = (element.get_attribute('type') or '').lower()
            # Never target credentials, verification inputs, hidden fields or actions.
            if tag not in ('input', 'select', 'textarea') or input_type in (
                'password', 'hidden', 'submit', 'button', 'reset', 'image'
            ):
                pending.append(field + ': unsupported control')
                return
            if spec.get('type') == 'file':
                if input_type != 'file':
                    pending.append(field + ': expected file input')
                    return
                already_attached = False if force else element.evaluate('(e) => Boolean(e.files && e.files.length > 0)')
                if not already_attached:
                    before_dialogs = len(dialogs)
                    onchange = element.get_attribute('onchange') or ''
                    expects_postback = bool(onchange.strip())
                    _perform_with_postback(
                        frame,
                        lambda: element.set_input_files(str(value), timeout=3000),
                        expects_postback=expects_postback,
                    )
                    if not expects_postback:
                        _dispatch_events(element)
                    try:
                        frame.wait_for_load_state('domcontentloaded', timeout=5000)
                        element.wait_for(state='attached', timeout=10000)
                    except BrowserError:
                        pass
                    if len(dialogs) > before_dialogs:
                        pending.append(f'{field}: {dialogs[-1]}')
                        return
                if uploaded_files is not None:
                    uploaded_files.add(field)
            elif tag == 'select':
                options = element.locator('option').all_text_contents()
                chosen_option = _match_select_option(options, value, field=field)
                if not chosen_option:
                    pending.append(field + ': option requires manual selection')
                    return
                current_text = element.evaluate('(e) => e.options[e.selectedIndex]?.text?.trim() || ""')
                dep_sel = spec.get('wait_for_dependent')
                prev_dep_opts = []
                if dep_sel:
                    try:
                        prev_dep_opts = [
                            o for o in frame.locator(dep_sel).locator('option').all_text_contents()
                            if not o.strip().startswith('--') and o.strip() != ''
                        ]
                    except Exception:
                        prev_dep_opts = []
                needs_change = (
                    force
                    or current_text.casefold() != chosen_option.strip().casefold()
                    or bool(dep_sel and not prev_dep_opts)
                )
                did_change = False
                if needs_change:
                    onchange = element.get_attribute('onchange') or ''
                    expects_postback = '__doPostBack' in onchange and (
                        not spec.get('wait_for_dependent') or field == 'centre_state'
                    )
                    _perform_with_postback(
                        frame,
                        lambda: element.select_option(label=chosen_option, timeout=3000),
                        expects_postback=expects_postback,
                    )
                    if not expects_postback:
                        _dispatch_events(element)
                    did_change = True
                if dep_sel:
                    dep_target = data.get('centre', '') if dep_sel == '#DdlAccCentre' else data.get('district', '')
                    dep_field = 'centre' if dep_sel == '#DdlAccCentre' else 'district'
                    _wait_for_dependent_select(
                        frame,
                        dep_sel,
                        dep_target,
                        timeout_ms=15000,
                        prev_options=prev_dep_opts if did_change else None,
                        field=dep_field,
                    )
                if spec.get('dismiss_modal'):
                    _dismiss_portal_alert_modal(page, frame, timeout_ms=5000)
            elif input_type == 'radio':
                if _fill_radio(matches, value) is True:
                    completed.append(field)
                    if filled_fields is not None:
                        filled_fields.add(field)
                else:
                    pending.append(field + ': select manually')
                return
            elif input_type == 'checkbox':
                if spec.get('type') != 'checkbox':
                    pending.append(field + ': select manually')
                    return
                wants_checked = value if isinstance(value, bool) else str(value).strip().lower() in ('1', 'true', 'yes', 'on')
                if not wants_checked:
                    return
                element.scroll_into_view_if_needed(timeout=3000)
                if force or not element.is_checked():
                    onclick = element.get_attribute('onclick') or ''
                    onchange = element.get_attribute('onchange') or ''
                    expects_postback = '__doPostBack' in onclick or '__doPostBack' in onchange

                    def _check_box():
                        if not element.is_checked():
                            try:
                                element.check(timeout=3000)
                            except BrowserError:
                                element.click(timeout=3000)
                        elif force:
                            _dispatch_events(element)

                    _perform_with_postback(
                        frame,
                        _check_box,
                        expects_postback=expects_postback,
                    )
                    if not expects_postback:
                        _dispatch_events(element)
            elif input_type == 'file':
                pending.append(field + ': select manually')
                return
            else:
                limit = element.get_attribute('maxlength')
                if limit and limit.isdigit() and len(str(value)) > int(limit):
                    pending.append(field + ': value exceeds control length')
                    return
                if not element.is_editable():
                    pending.append(field + ': read-only')
                    return
                current = element.input_value(timeout=2000)
                if not force and current and current.strip() != str(value).strip():
                    pending.append(field + ': existing value differs; retained')
                    return
                if force or current.strip() != str(value).strip():
                    onchange = element.get_attribute('onchange') or ''
                    expects_postback = '__doPostBack' in onchange
                    _perform_with_postback(
                        frame,
                        lambda: (element.fill(str(value), timeout=3000), _dispatch_events(element)),
                        expects_postback=expects_postback,
                    )
                    if element.input_value(timeout=2000) != str(value):
                        pending.append(field + ': verify entered value')
                        return
            completed.append(field)
            if filled_fields is not None:
                filled_fields.add(field)
        except BrowserError:
            pending.append(field + ': control changed or unavailable')

    pending_batch = []

    def _flush_batch():
        nonlocal pending_batch
        if not pending_batch:
            return
        handled = _batch_fill_text_fields(page, pending_batch, force=force)
        for b_field, b_spec, b_val in pending_batch:
            status = handled.get(b_field, 'fallback')
            if status == 'filled':
                completed.append(b_field)
                if filled_fields is not None:
                    filled_fields.add(b_field)
            elif status == 'exceeds':
                pending.append(b_field + ': value exceeds control length')
            elif status == 'retained':
                pending.append(b_field + ': existing value differs; retained')
            else:
                _fill_single_field(b_field, b_spec, b_val)
        pending_batch = []

    try:
        _maybe_fill_salutation(page, data)
        for field, spec in mapping.items():
            if field not in data and field not in files:
                if spec.get('type') == 'checkbox' and spec.get('default_checked'):
                    value = True
                else:
                    continue
            else:
                value = files.get(field) if spec.get('type') == 'file' else data.get(field)
            if not value:
                continue
            if not force and filled_fields is not None and field in filled_fields:
                completed.append(field)
                continue
            if not force and spec.get('type') == 'file' and uploaded_files is not None and field in uploaded_files:
                completed.append(field)
                continue
            if spec.get('type') == 'file' and not Path(str(value)).is_file():
                pending.append(field + ': file not found on disk')
                continue
            if spec.get('type') != 'file':
                value = _format_field_value(value, spec)
            if _is_batchable_text_field(spec):
                pending_batch.append((field, spec, value))
                continue
            _flush_batch()
            _fill_single_field(field, spec, value)
        _flush_batch()
        _focus_captcha_input(page)
    finally:
        if has_dialog_hooks:
            try:
                page.remove_listener('dialog', _on_dialog)
            except Exception:
                pass
    return completed, pending


def _claim_applicant_payload(candidate_id, allow_in_progress=False, preloaded_files=None):
    """Validate candidate, prepare Drive/local images, claim session, and return pure payload."""
    with transaction.atomic():
        a = Applicant.objects.select_for_update().get(pk=candidate_id)
        issues = validate(a.data, a.documents.values_list('kind', flat=True)) + a.data.get('import_conflicts', [])
        if issues:
            raise CommandError('Applicant is not ready: ' + '; '.join(issues))
        allowed = ('Ready', 'Failed', 'In progress') if allow_in_progress else ('Ready', 'Failed')
        if a.status not in allowed:
            raise CommandError('Another registration session has already started or completed.')
        if a.status != 'In progress':
            a.status = 'In progress'
            a.save(update_fields=['status', 'updated'])
        Activity.objects.create(applicant=a, event='Portal session started')
        data, files = build_candidate_payload(a)
        if preloaded_files is not None:
            files.update(preloaded_files)
        else:
            try:
                files.update(prepare_portal_images(a))
            except ValueError as exc:
                raise CommandError(str(exc)) from exc
        return {'id': a.pk, 'data': data, 'files': files}


def _is_session_active(candidate_id):
    return Applicant.objects.filter(pk=candidate_id, status__in=('In progress', 'Filled')).exists()


def _record_fill_attempt(candidate_id, filled_count, pending_count, mark_filled=False, upload_notes=None):
    detail = f'{filled_count} controls filled; {pending_count} pending'
    if upload_notes:
        detail += ' | Upload alerts: ' + '; '.join(upload_notes)[:300]
    Activity.objects.create(
        applicant_id=candidate_id,
        event='Portal fill attempted',
        detail=detail,
    )
    if mark_filled:
        Applicant.objects.filter(pk=candidate_id, status='In progress').update(status='Filled')


def _record_manual_submission(candidate_id, number):
    if Applicant.objects.exclude(pk=candidate_id).filter(application_number=number).exists():
        return 'duplicate'
    updated = Applicant.objects.filter(pk=candidate_id, status__in=('In progress', 'Filled')).update(
        status='Submitted', application_number=number
    )
    if not updated:
        return 'inactive'
    Activity.objects.create(applicant_id=candidate_id, event='Submission manually confirmed')
    return 'ok'


def _record_automation_failure(candidate_id, error_message):
    Applicant.objects.filter(pk=candidate_id).exclude(status='Submitted').update(status='Failed')
    Activity.objects.create(
        applicant_id=candidate_id,
        event='Portal automation failed',
        detail=str(error_message)[:500],
    )


def _set_window_bounds(context, page, bounds):
    try:
        cdp = context.new_cdp_session(page)
        info = cdp.send('Browser.getWindowForTarget')
        cdp.send(
            'Browser.setWindowBounds',
            {
                'windowId': info['windowId'],
                'bounds': {
                    'left': bounds['x'],
                    'top': bounds['y'],
                    'width': bounds['width'],
                    'height': bounds['height'],
                    'windowState': 'normal',
                },
            },
        )
    except Exception:
        pass


def automate_single_candidate(
    candidate_id,
    interactive=False,
    screen_width=None,
    screen_height=None,
    wait_until_closed=True,
    allow_in_progress=False,
    preloaded_files=None,
    use_shared_session=False,
    stdout=None,
    stderr=None,
):
    """Shared portal automation engine for both UI split-screen trigger and CLI command.

    All Django ORM calls and Drive image downloads are isolated from Playwright's
    asyncio event loop via pre-fetching and _run_db_sync() worker threads.
    """
    config = load_portal_mapping()
    if interactive:
        msg = "Only proceed with the applicant's authorization. OTP, CAPTCHA, login, and final submission remain manual."
        if stdout:
            stdout.write(msg)
        if input('Type AUTHORISED to continue: ').strip() != 'AUTHORISED':
            return {'status': 'cancelled'}

    try:
        payload = _run_db_sync(
            _claim_applicant_payload,
            candidate_id,
            allow_in_progress=allow_in_progress,
            preloaded_files=preloaded_files,
        )
    except CommandError as exc:
        if not interactive:
            _run_db_sync(_record_automation_failure, candidate_id, str(exc))
            return {'status': 'Failed', 'error': str(exc)}
        raise
    data = payload['data']
    files = payload['files']

    if use_shared_session and not interactive:
        from registration.automation_session import portal_worker

        result = portal_worker.submit_command(
            'PREPARE_AND_FILL',
            payload['id'],
            data,
            files,
            config['fields'],
            config['url'],
            prerequisites=config.get('prerequisites', {}),
            screen_width=screen_width,
            screen_height=screen_height,
        )
        status = result.get('status')
        if status == 'Filled':
            completed = result.get('completed', [])
            pending = result.get('pending', [])
            notes = [m for m in pending if m.startswith(('photo:', 'signature:', 'thumb:')) and 'not uniquely visible' not in m]
            _run_db_sync(
                _record_fill_attempt,
                payload['id'],
                len(completed),
                len(pending),
                mark_filled=True,
                upload_notes=notes,
            )
        elif result.get('form_state') == 'AWAITING_PREREQUISITES':
            _run_db_sync(
                lambda: Activity.objects.create(
                    applicant_id=payload['id'],
                    event='Portal awaiting prerequisites',
                    detail=result.get('message', '')[:500],
                )
            )
        elif not result.get('ok'):
            _run_db_sync(_record_automation_failure, payload['id'], result.get('error', 'Automation failed'))
        return result

    tmp_dir = settings.DATA_DIR / 'tmp'
    tmp_dir.mkdir(exist_ok=True)
    os.environ['TEMP'] = str(tmp_dir)
    os.environ['TMP'] = str(tmp_dir)

    right = get_screen_geometry(screen_width, screen_height)['right']
    headless = resolve_portal_headless()
    launch_args = [
        f"--window-position={right['x']},{right['y']}",
        f"--window-size={right['width']},{right['height']}",
    ]

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=headless, slow_mo=0, args=launch_args)
            context_kwargs = {'accept_downloads': True}
            if headless:
                context_kwargs['viewport'] = {'width': right['width'], 'height': right['height']}
            else:
                context_kwargs['no_viewport'] = True
            context = browser.new_context(**context_kwargs)
            page = context.new_page()
            if not headless:
                _set_window_bounds(context, page, right)
            page.goto(config['url'], wait_until='domcontentloaded', timeout=45000)

            if interactive:
                if stdout:
                    stdout.write('Open Apply Online and choose the correct course/form in the browser. Review every populated field.')
                while True:
                    action = input('[F] Fill visible fields, [R] Record confirmed submission, [Q] Close: ').strip().lower()
                    if action == 'f':
                        if not _run_db_sync(_is_session_active, payload['id']):
                            if stdout:
                                stdout.write('Session no longer active. Close this browser.')
                            break
                        if not context.pages:
                            break
                        page = context.pages[-1]
                        completed, pending = fill_fields(page, data, files, config['fields'])
                        if stdout:
                            stdout.write('Filled: ' + (', '.join(completed) or 'none'))
                            stdout.write('Review: ' + (', '.join(pending) or 'none'))
                        _run_db_sync(_record_fill_attempt, payload['id'], len(completed), len(pending), mark_filled=False)
                    elif action == 'r':
                        number = input('Application number from official confirmation: ').strip()
                        if not number or len(number) > 100:
                            if stdout:
                                stdout.write('Enter a valid confirmation number.')
                            continue
                        if input('Type SUBMITTED only after checking the official receipt: ').strip() == 'SUBMITTED':
                            outcome = _run_db_sync(_record_manual_submission, payload['id'], number)
                            if outcome == 'duplicate':
                                if stderr:
                                    stderr.write('Application number is already assigned. Review before recording.')
                            elif outcome == 'ok':
                                if stdout:
                                    stdout.write('Recorded. Print the official receipt from the browser before closing.')
                            elif stderr:
                                stderr.write('Session is no longer active. No change recorded.')
                    elif action == 'q':
                        break
                context.close()
                browser.close()
                return {'status': 'closed'}

            fill_state = {
                'event': threading.Event(),
                'manual': False,
                'force': False,
                'is_filling': False,
                'extra_files': None,
                'filled_fields_by_url': {},
                'uploaded_files': set(),
            }
            auto_filled_urls = set()
            uploaded_files = fill_state['uploaded_files']
            with _FILL_TRIGGERS_LOCK:
                _FILL_TRIGGERS[payload['id']] = fill_state

            def _is_target_frame(frame):
                try:
                    return official(frame.url) and 'ImportantNotification' not in frame.url
                except Exception:
                    return False

            def _target_frame_urls(target_page):
                urls = []
                for fr in target_page.frames:
                    if _is_target_frame(fr):
                        urls.append(fr.url.split('#')[0])
                return urls

            def _page_has_unfilled_frame(target_page):
                return any(u not in auto_filled_urls for u in _target_frame_urls(target_page))

            def _mark_frames_filled(target_page):
                for u in _target_frame_urls(target_page):
                    auto_filled_urls.add(u)

            def _page_key(target_page):
                urls = _target_frame_urls(target_page)
                return '|'.join(sorted(urls)) or target_page.url.split('#')[0]

            def _on_frame_navigated(frame):
                if fill_state['is_filling']:
                    return
                if _is_target_frame(frame) and frame.url.split('#')[0] not in auto_filled_urls:
                    fill_state['event'].set()

            def _on_page_load(*_):
                if not fill_state['is_filling']:
                    fill_state['event'].set()

            def _attach_load_hook(target_page):
                try:
                    target_page.on('load', _on_page_load)
                    target_page.on('framenavigated', _on_frame_navigated)
                except Exception:
                    pass

            _attach_load_hook(page)
            try:
                context.on('page', lambda new_page: (_attach_load_hook(new_page), fill_state['event'].set()))
            except Exception:
                pass

            fill_state['is_filling'] = True
            try:
                page_filled = fill_state['filled_fields_by_url'].setdefault(_page_key(page), set())
                completed, pending = fill_fields(
                    page,
                    data,
                    files,
                    config['fields'],
                    uploaded_files=uploaded_files,
                    filled_fields=page_filled,
                )
                _mark_frames_filled(page)
                fill_state['event'].clear()
            finally:
                fill_state['is_filling'] = False
            _run_db_sync(_record_fill_attempt, payload['id'], len(completed), len(pending), mark_filled=True)

            if wait_until_closed:
                while browser.is_connected() and context.pages:
                    current_page = context.pages[-1]
                    if fill_state['event'].is_set():
                        is_manual = fill_state['manual']
                        is_force = fill_state['force']
                        if fill_state['extra_files']:
                            files.update(fill_state['extra_files'])
                            fill_state['extra_files'] = None
                        should_fill = is_manual or (
                            official(current_page.url) and _page_has_unfilled_frame(current_page)
                        )
                        if should_fill and official(current_page.url):
                            fill_state['is_filling'] = True
                            try:
                                try:
                                    current_page.wait_for_load_state('domcontentloaded', timeout=5000)
                                except BrowserError:
                                    pass
                                key = _page_key(current_page)
                                page_filled = fill_state['filled_fields_by_url'].setdefault(key, set())
                                if is_force:
                                    page_filled.clear()
                                    uploaded_files.clear()
                                c2, p2 = fill_fields(
                                    current_page,
                                    data,
                                    files,
                                    config['fields'],
                                    uploaded_files=uploaded_files,
                                    filled_fields=page_filled,
                                    force=is_force,
                                )
                                _mark_frames_filled(current_page)
                            finally:
                                fill_state['manual'] = False
                                fill_state['force'] = False
                                fill_state['event'].clear()
                                fill_state['is_filling'] = False
                            if c2 or is_manual:
                                upload_notes = [
                                    msg for msg in p2
                                    if msg.startswith(('photo:', 'signature:', 'thumb:'))
                                    and 'not uniquely visible' not in msg
                                ]
                                _run_db_sync(
                                    _record_fill_attempt,
                                    payload['id'],
                                    len(c2),
                                    len(p2),
                                    mark_filled=False,
                                    upload_notes=upload_notes,
                                )
                        else:
                            fill_state['manual'] = False
                            fill_state['force'] = False
                            fill_state['event'].clear()
                    try:
                        current_page.wait_for_timeout(300)
                    except BrowserError:
                        break
            else:
                context.close()
                browser.close()

            return {'status': 'Filled', 'completed': completed, 'pending': pending}

    except (BrowserError, EOFError, KeyboardInterrupt, Exception) as exc:
        if interactive:
            if stderr:
                stderr.write('Session interrupted. Reconcile the official application before retrying.')
            return {'status': 'interrupted', 'error': str(exc)}
        _run_db_sync(_record_automation_failure, payload['id'], str(exc))
        return {'status': 'Failed', 'error': str(exc)}
    finally:
        with _FILL_TRIGGERS_LOCK:
            _FILL_TRIGGERS.pop(payload['id'], None)
        if interactive and stdout:
            stdout.write('Unconfirmed sessions remain In progress to prevent duplicate registrations.')


class Command(BaseCommand):
    help = 'Open a supervised NIELIT registration session for one ready applicant.'

    def add_arguments(self, parser):
        parser.add_argument('applicant_id', type=int)

    def handle(self, *args, **options):
        automate_single_candidate(
            options['applicant_id'],
            interactive=True,
            stdout=self.stdout,
            stderr=self.stderr,
        )
