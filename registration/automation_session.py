import logging
import os
import queue
import threading
import time
from django.conf import settings
from playwright.sync_api import sync_playwright, Error as BrowserError
from .management.commands.portal import (
    _courses_match,
    _get_open_form_course_name,
    _match_select_option,
    _perform_with_postback,
    _score_course_candidate,
    _set_window_bounds,
    calculate_split_geometry,
    fill_fields,
    get_screen_geometry,
    official,
    resolve_portal_headless,
)

logger = logging.getLogger(__name__)


def _dismiss_blocking_overlays(page):
    """Hide NIELIT landing notification overlay if it intercepts clicks."""
    try:
        page.evaluate(
            "() => {"
            " const d = document.getElementById('showimage');"
            " if (d && getComputedStyle(d).display !== 'none') d.style.display = 'none';"
            "}"
        )
    except Exception:
        pass


def _find_visible_in_frames(page, selectors):
    """Return (frame, locator) for the first visible match across main page and official frames."""
    frames = []
    if hasattr(page, 'main_frame') and page.main_frame:
        frames.append(page.main_frame)
    for fr in getattr(page, 'frames', []):
        if fr not in frames:
            try:
                url = fr.url or ''
            except Exception:
                url = ''
            if (not url or official(url)) and 'ImportantNotification' not in url:
                frames.append(fr)
    for fr in frames:
        for sel in selectors:
            if not sel:
                continue
            try:
                loc = fr.locator(sel)
                count = loc.count()
            except Exception:
                continue
            for i in range(count):
                el = loc.nth(i)
                try:
                    if el.is_visible():
                        return fr, el
                except Exception:
                    continue
    return None, None


def _find_apply_online(page, prereqs):
    selectors = list(prereqs.get('apply_online_selectors') or [
        "input[value='Apply Online']",
        "a:has-text('Apply Online')",
        "button:has-text('Apply Online')",
    ])
    fr, el = _find_visible_in_frames(page, selectors)
    if el is not None:
        return fr, el
    for role in ('link', 'button'):
        for target in [page] + list(getattr(page, 'frames', [])):
            try:
                loc = target.get_by_role(role, name='Apply Online')
                if loc.count() > 0 and loc.first.is_visible():
                    return target, loc.first
            except Exception:
                continue
    return None, None


def _is_blank_form_ready(page, anchor_selector, target_course=''):
    """Return True if the registration form anchor is already visible, blank, and matches target_course."""
    fr, anchor = _find_visible_in_frames(page, [anchor_selector])
    if anchor is None:
        return False
    if target_course:
        open_course = _get_open_form_course_name(page)
        if open_course and not _courses_match(open_course, target_course):
            return False
    try:
        tag = anchor.evaluate('(e) => e.tagName.toLowerCase()')
        if tag == 'select':
            cur_text = anchor.evaluate('(e) => e.options[e.selectedIndex]?.text?.trim() || ""')
            if cur_text and not cur_text.startswith('--'):
                return False
        name_loc = fr.locator('#txtAppName')
        if name_loc.count() > 0 and name_loc.first.is_visible():
            if (name_loc.first.input_value(timeout=1000) or '').strip():
                return False
    except Exception:
        pass
    return True


def _is_filled_or_confirmation_page(page, anchor_selector):
    """Detect whether the current page holds prior candidate data or a post-submit receipt."""
    fr, anchor = _find_visible_in_frames(page, [anchor_selector])
    if anchor is not None and not _is_blank_form_ready(page, anchor_selector):
        return True
    try:
        body = (page.inner_text('body') or '').lower()
        if any(
            tok in body
            for tok in (
                'application number',
                'registration successful',
                'print application',
                'error occured during the execution',
                'please go to home page and try again',
                'return to the home page',
            )
        ):
            return True
    except Exception:
        pass
    return False


def _find_dynamic_course_link(page, course_text):
    """Find best-matching course link on allCourses.aspx across main page and official frames."""
    if not course_text:
        return None, None
    frames = []
    if hasattr(page, 'main_frame') and page.main_frame:
        frames.append(page.main_frame)
    for fr in getattr(page, 'frames', []):
        if fr not in frames:
            try:
                url = fr.url or ''
            except Exception:
                url = ''
            if (not url or official(url)) and 'ImportantNotification' not in url:
                frames.append(fr)

    best = (0, 0, None, None)
    for fr in frames:
        try:
            anchors = fr.locator("a[href*='aboutcourse' i], a[href*='RulesForOnlineRegistration' i]")
            count = anchors.count()
        except Exception:
            continue
        for i in range(count):
            el = anchors.nth(i)
            try:
                if not el.is_visible():
                    continue
                txt = (el.inner_text() or '').strip()
            except Exception:
                continue
            if not txt or txt.casefold() == 'courses':
                continue
            sc = _score_course_candidate(txt, course_text)
            if sc > best[0]:
                best = (sc, best[0], fr, el)
            elif sc > best[1]:
                best = (best[0], sc, best[2], best[3])

    best_score, runner_up, best_fr, best_el = best
    if best_el is not None and (best_score >= 600 or (best_score >= 500 and best_score - runner_up >= 40)):
        return best_fr, best_el
    return None, None


def _run_static_url_prerequisites(page, base_url, prereqs, timeout_ms=15000, target_course=''):
    """Navigate static-URL DOM transitions (Apply Online -> Course -> Declaration -> Form Anchor)."""
    anchor_sel = prereqs.get('form_anchor_selector') or '#DdlAccState'
    effective_course = str(target_course or prereqs.get('course_text') or 'AI Development Associate').strip()
    if _is_blank_form_ready(page, anchor_sel, target_course=effective_course):
        return 'READY_ON_FORM', ''

    current_url = getattr(page, 'url', '') or ''
    open_course = _get_open_form_course_name(page) if _find_visible_in_frames(page, [anchor_sel])[1] is not None else ''
    course_mismatch = bool(open_course and effective_course and not _courses_match(open_course, effective_course))
    if not official(current_url) or course_mismatch or _is_filled_or_confirmation_page(page, anchor_sel):
        page.goto(base_url, wait_until='domcontentloaded', timeout=45000)

    decl_selectors = list(prereqs.get('declaration_checkbox_selectors') or [
        '#chk1', "input[type='checkbox'][name*='chk' i]", "input[type='checkbox']"
    ])
    agree_selectors = list(prereqs.get('agree_button_selectors') or [
        '#btnSave', "input[value*='I Agree' i]", "button:has-text('I Agree')"
    ])
    raw_course_selectors = list(prereqs.get('course_selectors') or [
        "select#DDLRegForCourse", "select[name*='course' i]"
    ])
    course_selectors = [
        sel for sel in raw_course_selectors
        if 'AI Development Associate' not in sel or _courses_match('AI Development Associate', effective_course)
    ]
    proceed_selectors = list(prereqs.get('proceed_button_selectors') or [
        "input[value*='Proceed' i]", "button:has-text('Proceed')"
    ])
    course_text = effective_course

    deadline = time.monotonic() + max(timeout_ms / 1000.0, 5.0) * 2
    completed_steps = set()

    while time.monotonic() < deadline:
        _dismiss_blocking_overlays(page)

        _, anchor = _find_visible_in_frames(page, [anchor_sel])
        if anchor is not None:
            return 'READY_ON_FORM', ''

        # Step: Declaration checkbox + I Agree button
        decl_fr, decl_chk = _find_visible_in_frames(page, decl_selectors)
        agree_fr, agree_btn = _find_visible_in_frames(page, agree_selectors)
        if decl_chk is not None and agree_btn is not None and 'declaration' not in completed_steps:
            try:
                decl_chk.wait_for(state='visible', timeout=timeout_ms)
                if not decl_chk.is_checked():
                    decl_chk.check(timeout=3000)
                wait_until = time.monotonic() + (timeout_ms / 1000.0)
                if not agree_btn.is_enabled():
                    try:
                        agree_btn.wait_for(state='visible', timeout=timeout_ms)
                    except BrowserError:
                        pass
                while not agree_btn.is_enabled() and time.monotonic() < wait_until:
                    page.wait_for_timeout(50)
                if agree_btn.is_enabled():
                    agree_btn.click(timeout=5000)
                    completed_steps.add('declaration')
                    try:
                        agree_fr.wait_for_load_state('domcontentloaded', timeout=timeout_ms)
                    except Exception:
                        pass
                    continue
            except BrowserError:
                pass

        # Step: Course / Domain selection
        if 'course' not in completed_steps:
            c_fr, c_el = _find_dynamic_course_link(page, course_text)
            if c_el is None:
                c_fr, c_el = _find_visible_in_frames(page, course_selectors)
            if c_el is not None:
                try:
                    c_el.wait_for(state='visible', timeout=timeout_ms)
                    tag = (c_el.evaluate('(e) => e.tagName.toLowerCase()') or '').lower()
                    if tag == 'select':
                        options = c_el.locator('option').all_text_contents()
                        chosen = _match_select_option(options, course_text, field='course') or (
                            next((o for o in options if not o.strip().startswith('--')), None)
                        )
                        if chosen:
                            c_el.select_option(label=chosen, timeout=3000)
                        _, proc_btn = _find_visible_in_frames(page, proceed_selectors)
                        if proc_btn is not None:
                            proc_btn.click(timeout=5000)
                    else:
                        c_el.click(timeout=5000)
                    completed_steps.add('course')
                    try:
                        c_fr.wait_for_load_state('domcontentloaded', timeout=timeout_ms)
                    except Exception:
                        pass
                    continue
                except BrowserError:
                    pass

        # Step: Apply Online
        if 'apply_online' not in completed_steps:
            app_fr, app_el = _find_apply_online(page, prereqs)
            if app_el is not None:
                try:
                    app_el.wait_for(state='visible', timeout=timeout_ms)
                    app_el.click(timeout=5000)
                    completed_steps.add('apply_online')
                    try:
                        app_fr.wait_for_load_state('domcontentloaded', timeout=timeout_ms)
                    except Exception:
                        pass
                    continue
                except BrowserError:
                    pass

        page.wait_for_timeout(50)

    return (
        'AWAITING_PREREQUISITES',
        'Could not automatically reach the registration form. Finish clicking manually in the right browser, then click Fill Portal Form Now.',
    )


class PersistentPortalWorker:
    """Manages one persistent right-half Playwright Chromium session via a pure-Python command queue."""

    def __init__(self):
        self._lock = threading.Lock()
        self._queue = queue.Queue()
        self._thread = None
        self._playwright_ctx = None
        self._playwright = None
        self._browser = None
        self._context = None
        self._page = None
        self.current_candidate_id = None
        self.form_state = 'CLOSED'
        self.is_filling = False
        self.filled_fields_by_url = {}
        self.uploaded_files = set()
        self.last_error = ''
        self.last_summary = {}

    def _start_thread_locked(self):
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._worker_loop, daemon=True)
            self._thread.start()

    def get_snapshot(self):
        with self._lock:
            return {
                'browser_open': self.form_state != 'CLOSED',
                'current_candidate_id': self.current_candidate_id,
                'form_state': self.form_state,
                'is_filling': self.is_filling,
                'filled_fields': sorted(
                    {f for s in self.filled_fields_by_url.values() for f in s}
                ),
                'last_error': self.last_error,
                'last_summary': dict(self.last_summary),
            }

    def get_session_fill_state(self, candidate_id):
        with self._lock:
            active = self.form_state != 'CLOSED' and (
                self.current_candidate_id is None or self.current_candidate_id == candidate_id or self.form_state != 'CLOSED'
            )
            return {
                'active': active,
                'browser_open': self.form_state != 'CLOSED',
                'current_candidate_id': self.current_candidate_id,
                'form_state': self.form_state,
                'is_filling': self.is_filling,
                'filled_count': sum(len(v) for v in self.filled_fields_by_url.values()),
            }

    def submit_command(self, action, candidate_id, data, files, mapping, url, prerequisites=None,
                       screen_width=None, screen_height=None, force=False, wait=True, timeout=120):
        """Enqueue a pure-Python command dict for the single Playwright worker thread."""
        with self._lock:
            if self.is_filling:
                return {'ok': False, 'busy': True, 'error': 'Auto-fill is already in progress. Please wait.'}
            self._start_thread_locked()

        done = threading.Event()
        cmd = {
            'action': action,
            'candidate_id': int(candidate_id),
            'data': dict(data),
            'files': dict(files),
            'mapping': dict(mapping),
            'url': url,
            'prerequisites': dict(prerequisites or {}),
            'screen_width': screen_width,
            'screen_height': screen_height,
            'force': bool(force),
            'done': done,
            'result': {},
        }
        self._queue.put(cmd)
        if not wait:
            return {'ok': True, 'queued': True}
        if not done.wait(timeout=timeout):
            return {'ok': False, 'status': 'Failed', 'error': 'Timed out waiting for portal worker.'}
        return cmd['result']

    def stop(self, timeout=5):
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                return
        done = threading.Event()
        self._queue.put({'action': 'STOP', 'done': done, 'result': {}})
        done.wait(timeout=timeout)

    def _is_browser_alive(self):
        try:
            return bool(self._browser and self._browser.is_connected() and self._context and self._context.pages)
        except Exception:
            return False

    def _reset_browser_state(self):
        self._browser = None
        self._context = None
        self._page = None
        with self._lock:
            self.form_state = 'CLOSED'
            self.current_candidate_id = None
            self.filled_fields_by_url = {}
            self.uploaded_files = set()

    def _ensure_browser(self, base_url, screen_width, screen_height):
        if self._is_browser_alive():
            self._page = self._context.pages[-1]
            try:
                self._page.bring_to_front()
            except Exception:
                pass
            return self._page

        self._reset_browser_state()
        tmp_dir = settings.DATA_DIR / 'tmp'
        tmp_dir.mkdir(exist_ok=True)
        os.environ['TEMP'] = str(tmp_dir)
        os.environ['TMP'] = str(tmp_dir)

        if self._playwright is None:
            self._playwright_ctx = sync_playwright()
            self._playwright = self._playwright_ctx.__enter__()

        right = get_screen_geometry(screen_width, screen_height)['right']
        headless = resolve_portal_headless()
        launch_args = [
            f"--window-position={right['x']},{right['y']}",
            f"--window-size={right['width']},{right['height']}",
        ]
        self._browser = self._playwright.chromium.launch(headless=headless, slow_mo=0, args=launch_args)
        context_kwargs = {'accept_downloads': True}
        if headless:
            context_kwargs['viewport'] = {'width': right['width'], 'height': right['height']}
        else:
            context_kwargs['no_viewport'] = True
        self._context = self._browser.new_context(**context_kwargs)
        self._page = self._context.new_page()
        if not headless:
            _set_window_bounds(self._context, self._page, right)
        self._page.goto(base_url, wait_until='domcontentloaded', timeout=45000)
        return self._page

    def _page_key(self, page):
        urls = []
        for fr in getattr(page, 'frames', []):
            try:
                u = fr.url or ''
            except Exception:
                continue
            if official(u) and 'ImportantNotification' not in u:
                urls.append(u.split('#')[0])
        return '|'.join(sorted(urls)) or (getattr(page, 'url', '') or '').split('#')[0]

    def _execute_command(self, cmd):
        action = cmd['action']
        candidate_id = cmd['candidate_id']
        data = cmd['data']
        files = cmd['files']
        mapping = cmd['mapping']
        base_url = cmd['url']
        prereqs = cmd['prerequisites']
        force = cmd['force']

        with self._lock:
            self.is_filling = True
            self.last_error = ''

        try:
            page = self._ensure_browser(base_url, cmd['screen_width'], cmd['screen_height'])
            with self._lock:
                switching_candidate = self.current_candidate_id != candidate_id
                if switching_candidate:
                    self.current_candidate_id = candidate_id
                    self.filled_fields_by_url = {}
                    self.uploaded_files = set()

            target_course = data.get('course') or prereqs.get('course_text') or ''
            if action == 'PREPARE_AND_FILL':
                state, msg = _run_static_url_prerequisites(page, base_url, prereqs, target_course=target_course)
                with self._lock:
                    self.form_state = state
                    if msg:
                        self.last_error = msg
                if state == 'AWAITING_PREREQUISITES':
                    return {
                        'ok': True,
                        'status': 'In progress',
                        'form_state': 'AWAITING_PREREQUISITES',
                        'message': msg,
                        'completed': [],
                        'pending': [],
                    }
            else:
                # FILL_ONLY: check if we're already on form with right course; if not, run prerequisites.
                anchor_sel = prereqs.get('form_anchor_selector') or '#DdlAccState'
                _, anchor = _find_visible_in_frames(page, [anchor_sel])
                open_course = _get_open_form_course_name(page) if anchor is not None else ''
                course_mismatch = bool(open_course and target_course and not _courses_match(open_course, target_course))
                if anchor is None or course_mismatch:
                    state, msg = _run_static_url_prerequisites(page, base_url, prereqs, target_course=target_course)
                    if state == 'AWAITING_PREREQUISITES':
                        with self._lock:
                            self.form_state = 'AWAITING_PREREQUISITES'
                            self.last_error = msg
                        return {
                            'ok': False,
                            'status': 'In progress',
                            'form_state': 'AWAITING_PREREQUISITES',
                            'error': msg,
                            'completed': [],
                            'pending': [],
                        }

            page = self._context.pages[-1] if self._context.pages else page
            key = self._page_key(page)
            with self._lock:
                page_filled = self.filled_fields_by_url.setdefault(key, set())
                if force:
                    page_filled.clear()
                    self.uploaded_files.clear()
                uploaded_ref = self.uploaded_files

            completed, pending = fill_fields(
                page,
                data,
                files,
                mapping,
                uploaded_files=uploaded_ref,
                filled_fields=page_filled,
                force=force,
            )
            with self._lock:
                self.form_state = 'FILLED'
                self.last_summary = {'completed': completed, 'pending': pending}

            return {
                'ok': True,
                'status': 'Filled',
                'form_state': 'FILLED',
                'completed': completed,
                'pending': pending,
            }
        except Exception as exc:
            with self._lock:
                self.last_error = str(exc)
            return {'ok': False, 'status': 'Failed', 'form_state': self.form_state, 'error': str(exc)}
        finally:
            with self._lock:
                self.is_filling = False

    def _worker_loop(self):
        try:
            while True:
                try:
                    cmd = self._queue.get(timeout=0.3)
                except queue.Empty:
                    if self._browser is not None:
                        if not self._is_browser_alive():
                            self._reset_browser_state()
                        else:
                            try:
                                self._context.pages[-1].wait_for_timeout(50)
                            except Exception:
                                pass
                    continue

                if cmd.get('action') == 'STOP':
                    try:
                        if self._context:
                            self._context.close()
                        if self._browser:
                            self._browser.close()
                    except Exception:
                        pass
                    self._reset_browser_state()
                    cmd['result'] = {'ok': True}
                    cmd['done'].set()
                    break

                try:
                    cmd['result'] = self._execute_command(cmd)
                finally:
                    cmd['done'].set()
        finally:
            try:
                if self._playwright_ctx is not None:
                    self._playwright_ctx.__exit__(None, None, None)
            except Exception:
                pass
            self._playwright_ctx = None
            self._playwright = None


portal_worker = PersistentPortalWorker()
