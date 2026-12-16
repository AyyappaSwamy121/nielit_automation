import base64
import csv
from io import BytesIO
import json
import os
import subprocess
import sys
import threading
import zipfile
from pathlib import Path
from django.contrib import messages
from django.contrib.auth.decorators import login_required, user_passes_test
from django.core.paginator import Paginator
from django.db import close_old_connections, connection
from django.db.models import Q, Count
from django.http import HttpResponse, FileResponse, JsonResponse
from django.shortcuts import render, redirect, get_object_or_404
from django.views.decorators.http import require_POST
from django.conf import settings
from .models import Applicant, ImportBatch, Activity, Document
from .importer import sheets, import_batch
from .schema import FIELDS, DOCS, DEFAULTS, normalize, validate, identity, split_address
from .documents import (
    PORTAL_IMAGE_FIELDS,
    extract_drive_file_id,
    is_portal_cache_warm,
    prepare_document,
    prepare_portal_images,
    schedule_candidate_drive_prewarm,
    sync_candidate_drive_documents,
)
from .automation_session import portal_worker
from .management.commands.portal import (
    _record_automation_failure,
    _record_fill_attempt,
    automate_single_candidate,
    build_candidate_payload,
    get_session_fill_state,
    load_portal_mapping,
    request_fill_now,
)

_AUTOMATION_LOCK = threading.Lock()
_ACTIVE_AUTOMATIONS = set()


def staff(view):
    return login_required(user_passes_test(lambda u: u.is_staff)(view))


def refresh(applicant, sync_drive=False):
    if sync_drive:
        sync_candidate_drive_documents(applicant, force=False)
    applicant.name = applicant.data.get('name', '')
    applicant.college = applicant.data.get('college', '')
    applicant.issues = validate(applicant.data, applicant.documents.values_list('kind', flat=True)) + applicant.data.get('import_conflicts', [])
    if applicant.status not in ('Submitted', 'In progress', 'Filled'):
        applicant.status = 'Review' if applicant.issues else 'Ready'
    applicant.save()


def _missing_field_keys(issues):
    keys = set()
    for issue in issues or ():
        low = issue.lower()
        if low.startswith('missing: '):
            keys.add(low[len('missing: '):].strip().replace(' ', '_'))
        elif low.startswith('invalid format: '):
            keys.add(low[len('invalid format: '):].strip().replace(' ', '_'))
        elif 'date of birth' in low:
            keys.add('dob')
        elif low.startswith('address '):
            keys.add('address')
        elif low.startswith('attach and verify: '):
            keys.add(low[len('attach and verify: '):].strip())
    return keys


def _detail_context(applicant):
    fields = list(FIELDS) + list(DEFAULTS)
    latest_failure = (
        applicant.activity.filter(event='Portal automation failed').first()
        if applicant.status == 'Failed'
        else None
    )
    latest_fill = applicant.activity.filter(event='Portal fill attempted').first()
    all_docs = list(applicant.documents.all())
    docs_by_kind = {d.kind: d for d in all_docs}
    synced_ids = (applicant.data or {}).get('_drive_file_ids') or {}
    drive_errors = (applicant.data or {}).get('_drive_errors') or {}
    doc_cards = []
    for kind in PORTAL_IMAGE_FIELDS:
        doc = docs_by_kind.get(kind)
        size_kb = None
        has_file = False
        if doc and doc.file:
            try:
                if doc.file.storage.exists(doc.file.name):
                    size_kb = round(doc.file.size / 1024, 1)
                    has_file = True
            except Exception:
                pass
        source = 'missing'
        if has_file:
            source = 'manual' if synced_ids.get(kind) == 'manual' else ('drive' if synced_ids.get(kind) else 'manual')
        doc_cards.append(
            {
                'kind': kind,
                'label': 'Left Thumb' if kind == 'thumb' else kind.title(),
                'doc': doc if has_file else None,
                'size_kb': size_kb,
                'source': source,
                'error': drive_errors.get(kind, ''),
                'drive_url': (applicant.data or {}).get(kind, ''),
            }
        )
    other_docs = [d for d in all_docs if d.kind not in PORTAL_IMAGE_FIELDS]
    missing_keys = _missing_field_keys(applicant.issues)
    next_candidate = (
        Applicant.objects.filter(
            Q(name__gt=applicant.name) | Q(name=applicant.name, id__gt=applicant.id)
        )
        .order_by('name', 'id')
        .first()
    )
    session_snapshot = portal_worker.get_snapshot()
    return {
        'a': applicant,
        'fields': [(k, k.replace('_', ' ').title(), applicant.data.get(k, ''), k in missing_keys) for k in fields],
        'kinds': DOCS,
        'lines': split_address(applicant.data.get('address', '')),
        'docs': all_docs,
        'doc_cards': doc_cards,
        'other_docs': other_docs,
        'latest_failure': latest_failure,
        'latest_fill': latest_fill,
        'next_candidate': next_candidate,
        'session_snapshot': session_snapshot,
    }


@staff
def dashboard(request):
    records = Applicant.objects.all()
    counts = dict(records.values_list('status').annotate(total=Count('id')))
    q, status, college = (request.GET.get(k, '').strip() for k in ('q','status','college'))
    if q:
        records = records.filter(Q(name__icontains=q) | Q(application_number__icontains=q))
    if status:
        records = records.filter(status=status)
    if college:
        records = records.filter(college__icontains=college)
    page = Paginator(records, 50).get_page(request.GET.get('page'))
    filters = request.GET.copy()
    filters.pop('page', None)
    return render(request, 'registration/dashboard.html', {'page':page, 'counts':counts, 'total':sum(counts.values()), 'filters':filters.urlencode(), 'batches':ImportBatch.objects.exclude(sheet='').order_by('-created')[:5]})


@staff
def upload(request):
    if request.method == 'POST':
        f = request.FILES.get('workbook')
        if not f or not f.name.lower().endswith('.xlsx') or f.size > 30*1024*1024:
            messages.error(request, 'Choose an XLSX file of up to 30 MB.')
        else:
            batch = ImportBatch.objects.create(filename=Path(f.name).name[:255], workbook=f)
            try:
                options = sheets(batch.workbook.path)
                if not any(x['applicant'] for x in options):
                    raise ValueError('No applicant sheets found.')
                return redirect('configure', batch.pk)
            except Exception:
                batch.workbook.delete(save=False)
                batch.delete()
                messages.error(request, 'Workbook cannot be read or has no recognised applicant sheet.')
    return render(request, 'registration/upload.html')


@staff
def configure(request, pk):
    batch = get_object_or_404(ImportBatch, pk=pk)
    if batch.sheet:
        return redirect('dashboard')
    options = sheets(batch.workbook.path)
    if request.method == 'POST':
        try:
            result = import_batch(batch, request.POST.get('primary',''), request.POST.get('supplement',''), request.POST.get('admission',''), request.POST.get('college',''), request.POST.get('admitted_only') == 'on')
            messages.success(request, f"Import complete: {result['imported']} added, {result['duplicates']} duplicates, {result['filtered']} filtered, {result['missing_identity']} without identity.")
            return redirect('dashboard')
        except ValueError as exc:
            messages.error(request, str(exc))
    return render(request, 'registration/configure.html', {'batch':batch, 'options':options})


@staff
def detail(request, pk):
    applicant = get_object_or_404(Applicant, pk=pk)
    fields = list(FIELDS) + list(DEFAULTS)
    if request.method == 'POST' and applicant.status not in ('In progress', 'Filled', 'Submitted'):
        data = normalize({k: request.POST.get(k, '') for k in fields})
        new_id = identity(data)
        if not new_id or Applicant.objects.exclude(pk=pk).filter(identity=new_id).exists():
            messages.error(request, 'Identity missing or already belongs to another record.')
        else:
            data['import_conflicts'] = [] if request.POST.get('resolve_conflicts') == 'on' else applicant.data.get('import_conflicts', [])
            if applicant.data.get('_drive_file_ids'):
                data['_drive_file_ids'] = dict(applicant.data['_drive_file_ids'])
            applicant.identity = new_id
            applicant.data = data
            refresh(applicant, sync_drive=True)
            Activity.objects.create(applicant=applicant, event='Details updated')
            messages.success(request, 'Applicant saved.')
            return redirect('detail', pk)
    elif request.method == 'GET' and applicant.status not in ('In progress', 'Filled', 'Submitted'):
        existing_kinds = set(applicant.documents.values_list('kind', flat=True))
        expected_issues = validate(applicant.data, existing_kinds) + (applicant.data or {}).get('import_conflicts', [])
        expected_status = 'Review' if expected_issues else 'Ready'
        if expected_issues != (applicant.issues or []) or applicant.status != expected_status:
            refresh(applicant, sync_drive=False)
        if not is_portal_cache_warm(applicant):
            # Avoid reading uncommitted TestCase/atomic rows from a background thread.
            if connection.in_atomic_block:
                refresh(applicant, sync_drive=True)
            else:
                schedule_candidate_drive_prewarm(applicant.pk)
    return render(request, 'registration/detail.html', _detail_context(applicant))


@staff
@require_POST
def attach(request, pk):
    applicant = get_object_or_404(Applicant, pk=pk)
    if applicant.status in ('In progress', 'Filled', 'Submitted'):
        return redirect('detail', pk)
    try:
        kind = request.POST.get('kind','')
        upload = request.FILES.get('document')
        if not upload:
            raise ValueError('Select a document first.')
        content = prepare_document(kind, upload)
        doc, _ = Document.objects.get_or_create(applicant=applicant, kind=kind)
        if doc.file:
            doc.file.delete(save=False)
        doc.file.save(content.name, content)
        if kind in PORTAL_IMAGE_FIELDS:
            data = dict(applicant.data or {})
            synced_ids = dict(data.get('_drive_file_ids') or {})
            synced_ids[kind] = 'manual'
            data['_drive_file_ids'] = synced_ids
            drive_errors = dict(data.get('_drive_errors') or {})
            drive_errors.pop(kind, None)
            if drive_errors:
                data['_drive_errors'] = drive_errors
            else:
                data.pop('_drive_errors', None)
            applicant.data = data
        refresh(applicant)
        Activity.objects.create(applicant=applicant, event='Document attached', detail=kind)
        messages.success(request, 'Document attached and checked.')
    except ValueError as exc:
        messages.error(request, str(exc))
    return redirect('detail', pk)


@staff
@require_POST
def sync_drive_documents(request, pk):
    applicant = get_object_or_404(Applicant, pk=pk)
    if applicant.status in ('In progress', 'Filled', 'Submitted'):
        messages.error(request, 'Unlock or wait for completion before re-syncing Drive documents.')
        return redirect('detail', pk)
    result = sync_candidate_drive_documents(applicant, force=True)
    refresh(applicant)
    if result['errors']:
        for err in result['errors'].values():
            messages.error(request, err)
    if result['synced']:
        Activity.objects.create(
            applicant=applicant,
            event='Drive images synced',
            detail=', '.join(result['synced']),
        )
        messages.success(request, 'Synced from Google Drive: ' + ', '.join(result['synced']))
    elif not result['errors']:
        messages.info(request, 'No Google Drive image URLs found to sync.')
    return redirect('detail', pk)


@staff
def document(request, pk):
    doc = get_object_or_404(Document, pk=pk)
    inline = request.GET.get('inline') == '1'
    return FileResponse(doc.file.open('rb'), as_attachment=not inline, filename=Path(doc.file.name).name)


@staff
@require_POST
def launch(request, pk):
    applicant = get_object_or_404(Applicant, pk=pk)
    if applicant.status != 'Ready' or request.POST.get('consent') != 'on':
        messages.error(request, 'Resolve validation issues and confirm registration authority first.')
    elif os.name != 'nt':
        messages.info(request, f'Run locally: python manage.py portal {pk}')
    else:
        try:
            subprocess.Popen([sys.executable, str(settings.BASE_DIR/'manage.py'), 'portal', str(pk)], cwd=settings.BASE_DIR, creationflags=subprocess.CREATE_NEW_CONSOLE)
            messages.success(request, 'Browser worker launched. Follow instructions in its console.')
        except OSError:
            messages.error(request, 'Could not start the browser worker.')
    return redirect('detail', pk)


def _wants_json(request):
    return (
        'application/json' in request.headers.get('Accept', '')
        or request.headers.get('X-Requested-With') == 'XMLHttpRequest'
    )


def _automation_error(request, applicant, message, status_code):
    if _wants_json(request):
        return JsonResponse({'ok': False, 'error': message, 'status': applicant.status}, status=status_code)
    messages.error(request, message)
    return render(request, 'registration/detail.html', _detail_context(applicant), status=status_code)


def _run_automation_worker(candidate_id, screen_width, screen_height, preloaded_files=None):
    close_old_connections()
    try:
        automate_single_candidate(
            candidate_id,
            interactive=False,
            screen_width=screen_width,
            screen_height=screen_height,
            wait_until_closed=True,
            allow_in_progress=True,
            preloaded_files=preloaded_files,
            use_shared_session=True,
        )
    finally:
        with _AUTOMATION_LOCK:
            _ACTIVE_AUTOMATIONS.discard(candidate_id)
        close_old_connections()


def _save_inline_candidate_fields(request, applicant):
    fields = list(FIELDS) + list(DEFAULTS)
    if not any(k in request.POST for k in fields):
        return True, None
    if applicant.status in ('In progress', 'Filled', 'Submitted'):
        return True, None
    data = normalize({k: request.POST.get(k, applicant.data.get(k, '')) for k in fields})
    new_id = identity(data)
    if not new_id or Applicant.objects.exclude(pk=applicant.pk).filter(identity=new_id).exists():
        return False, 'Identity missing or already belongs to another record.'
    data['import_conflicts'] = (
        []
        if request.POST.get('resolve_conflicts') == 'on'
        else applicant.data.get('import_conflicts', [])
    )
    if applicant.data.get('_drive_file_ids'):
        data['_drive_file_ids'] = dict(applicant.data['_drive_file_ids'])
    applicant.identity = new_id
    applicant.data = data
    refresh(applicant, sync_drive=True)
    Activity.objects.create(applicant=applicant, event='Details updated')
    return True, None


def _launch_or_fill_candidate(request, applicant, allow_reopen_in_progress=False):
    if request.POST.get('verified_checkbox') != 'on':
        return _automation_error(
            request,
            applicant,
            'Confirm that you have verified all candidate details and documents.',
            400,
        )

    ok_save, save_err = _save_inline_candidate_fields(request, applicant)
    if not ok_save:
        return _automation_error(request, applicant, save_err, 400)

    try:
        preloaded_files = prepare_portal_images(applicant)
    except ValueError as exc:
        refresh(applicant)
        return _automation_error(request, applicant, str(exc), 400)

    refresh(applicant)
    issues = (
        validate(applicant.data, applicant.documents.values_list('kind', flat=True))
        + applicant.data.get('import_conflicts', [])
    )
    if issues:
        applicant.issues = issues
        if applicant.status not in ('Submitted', 'In progress', 'Filled'):
            applicant.status = 'Review'
        applicant.save(update_fields=['issues', 'status', 'updated'])
        return _automation_error(
            request,
            applicant,
            'Complete all missing/invalid fields before launching portal automation: ' + '; '.join(issues),
            400,
        )

    snap = portal_worker.get_snapshot()
    allowed_statuses = ('Ready', 'Failed')
    if allow_reopen_in_progress and snap['browser_open']:
        allowed_statuses = ('Ready', 'Failed', 'In progress', 'Filled')

    with _AUTOMATION_LOCK:
        if applicant.pk in _ACTIVE_AUTOMATIONS or snap['is_filling']:
            return _automation_error(
                request,
                applicant,
                'Portal automation is already running for this candidate.',
                409,
            )
        updated = Applicant.objects.filter(pk=applicant.pk, status__in=allowed_statuses).update(status='In progress')
        if updated != 1:
            applicant.refresh_from_db()
            return _automation_error(
                request,
                applicant,
                'Candidate is already in progress or submitted.',
                409,
            )
        _ACTIVE_AUTOMATIONS.add(applicant.pk)

    try:
        screen_width = int(request.POST.get('screen_width')) if request.POST.get('screen_width') else None
        screen_height = int(request.POST.get('screen_height')) if request.POST.get('screen_height') else None
    except ValueError:
        screen_width = screen_height = None

    thread = threading.Thread(
        target=_run_automation_worker,
        args=(applicant.pk, screen_width, screen_height, preloaded_files),
        daemon=True,
    )
    thread.start()

    applicant.refresh_from_db()
    if _wants_json(request):
        return JsonResponse(
            {
                'ok': True,
                'status': applicant.status,
                'browser_open': True,
                'message': 'Launching NIELIT Portal on right half...',
            }
        )
    messages.success(request, 'Launching NIELIT Portal on right half...')
    return redirect('detail', applicant.pk)


@staff
@require_POST
def trigger_candidate_automation(request, pk):
    """Validate candidate and verification checkbox, then launch split-screen automation."""
    applicant = get_object_or_404(Applicant, pk=pk)
    return _launch_or_fill_candidate(request, applicant, allow_reopen_in_progress=False)


@staff
@require_POST
def save_and_fill_portal(request, pk):
    """Save inline edits (if any), validate, and launch/reuse shared portal browser to fill candidate."""
    applicant = get_object_or_404(Applicant, pk=pk)
    return _launch_or_fill_candidate(request, applicant, allow_reopen_in_progress=True)


@staff
def candidate_automation_status(request, pk):
    applicant = get_object_or_404(Applicant, pk=pk)
    latest = applicant.activity.first()
    session_state = get_session_fill_state(pk)
    snap = portal_worker.get_snapshot()
    return JsonResponse(
        {
            'status': applicant.status,
            'issues': applicant.issues,
            'detail': latest.detail if latest else '',
            'event': latest.event if latest else '',
            'is_filling': session_state['is_filling'],
            'active_session': session_state['active'],
            'browser_open': snap['browser_open'],
            'form_state': snap['form_state'],
            'current_candidate_id': snap['current_candidate_id'],
            'last_error': snap['last_error'],
        }
    )


@staff
@require_POST
def trigger_fill_now(request, pk):
    applicant = get_object_or_404(Applicant, pk=pk)
    force = request.POST.get('force') in ('1', 'true', 'on')
    session_state = get_session_fill_state(pk)
    if not session_state['active']:
        err = 'No active NIELIT browser session found. Unlock for retry and relaunch if closed.'
        if _wants_json(request):
            return JsonResponse({'ok': False, 'error': err}, status=409)
        messages.error(request, err)
        return redirect('detail', pk)
    if session_state['is_filling']:
        err = 'Auto-fill is already in progress. Please wait.'
        if _wants_json(request):
            return JsonResponse({'ok': False, 'error': err}, status=409)
        messages.error(request, err)
        return redirect('detail', pk)

    try:
        extra_files = prepare_portal_images(applicant)
    except ValueError as exc:
        if _wants_json(request):
            return JsonResponse({'ok': False, 'error': str(exc)}, status=400)
        messages.error(request, str(exc))
        return redirect('detail', pk)

    ok, reason, msg = request_fill_now(pk, force=force, extra_files=extra_files)
    if ok:
        if _wants_json(request):
            return JsonResponse({'ok': True, 'message': msg, 'force': force})
        messages.success(request, msg)
        return redirect('detail', pk)
    if _wants_json(request):
        return JsonResponse({'ok': False, 'error': msg}, status=409)
    messages.error(request, msg)
    return redirect('detail', pk)


@staff
@require_POST
def extension_payload(request, pk):
    """Validate/claim candidate and return full JSON + short-named image payloads for the Chrome Extension."""
    applicant = get_object_or_404(Applicant, pk=pk)
    mode = (request.POST.get('mode') or 'launch').strip().lower()
    force = request.POST.get('force') in ('1', 'true', 'on')

    if mode != 'fill_now' and request.POST.get('verified_checkbox') != 'on':
        return JsonResponse(
            {'ok': False, 'error': 'Confirm that you have verified all candidate details and documents.'},
            status=400,
        )

    ok_save, save_err = _save_inline_candidate_fields(request, applicant)
    if not ok_save:
        return JsonResponse({'ok': False, 'error': save_err}, status=400)

    try:
        prepared_files = prepare_portal_images(applicant)
    except ValueError as exc:
        refresh(applicant)
        return JsonResponse({'ok': False, 'error': str(exc)}, status=400)

    refresh(applicant)
    issues = (
        validate(applicant.data, applicant.documents.values_list('kind', flat=True))
        + applicant.data.get('import_conflicts', [])
    )
    if issues:
        applicant.issues = issues
        if applicant.status not in ('Submitted', 'In progress', 'Filled'):
            applicant.status = 'Review'
        applicant.save(update_fields=['issues', 'status', 'updated'])
        return JsonResponse(
            {
                'ok': False,
                'error': 'Complete all missing/invalid fields before launching portal automation: ' + '; '.join(issues),
            },
            status=400,
        )

    with _AUTOMATION_LOCK:
        updated = Applicant.objects.filter(
            pk=applicant.pk,
            status__in=('Ready', 'Failed', 'In progress', 'Filled'),
        ).update(status='In progress')
        if updated != 1:
            return JsonResponse(
                {'ok': False, 'error': 'Candidate has already been submitted.'},
                status=409,
            )

    applicant.refresh_from_db()
    config = load_portal_mapping()
    data, files = build_candidate_payload(applicant)
    files.update(prepared_files)

    encoded_files = {}
    for kind, file_path in files.items():
        fpath = Path(file_path)
        if not fpath.is_file():
            continue
        assert len(fpath.name) < 13, f'Portal filename {fpath.name!r} must be < 13 characters'
        encoded_files[kind] = {
            'filename': fpath.name,
            'content_type': 'image/jpeg' if fpath.suffix.lower() in ('.jpg', '.jpeg') else 'application/octet-stream',
            'base64': base64.b64encode(fpath.read_bytes()).decode('ascii'),
        }

    return JsonResponse(
        {
            'ok': True,
            'candidate_id': applicant.pk,
            'status': applicant.status,
            'force': force,
            'portal_url': config['url'],
            'prerequisites': config.get('prerequisites', {}),
            'mapping': config['fields'],
            'data': data,
            'files': encoded_files,
        }
    )


@staff
@require_POST
def extension_complete(request, pk):
    """Record completion or failure reported by the client-side Chrome Extension."""
    applicant = get_object_or_404(Applicant, pk=pk)
    try:
        body = json.loads(request.body.decode('utf-8') or '{}')
    except (ValueError, UnicodeDecodeError):
        body = {}

    ok = bool(body.get('ok', True))
    if not ok:
        err = str(body.get('error') or 'Chrome Extension automation failed.')
        _record_automation_failure(applicant.pk, err)
        applicant.refresh_from_db()
        return JsonResponse({'ok': True, 'status': applicant.status, 'error': err})

    completed = list(body.get('completed') or [])
    pending = list(body.get('pending') or [])
    notes = [
        m for m in pending
        if isinstance(m, str) and m.startswith(('photo:', 'signature:', 'thumb:')) and 'not uniquely visible' not in m
    ]
    _record_fill_attempt(
        applicant.pk,
        len(completed),
        len(pending),
        mark_filled=True,
        upload_notes=notes,
    )
    applicant.refresh_from_db()
    return JsonResponse(
        {
            'ok': True,
            'status': applicant.status,
            'completed_count': len(completed),
            'pending_count': len(pending),
            'pending': pending,
        }
    )


@staff
def download_extension(request):
    """Package nielit_extension/ as a downloadable zip for one-click Chrome Load Unpacked."""
    ext_dir = settings.BASE_DIR / 'nielit_extension'
    if not ext_dir.is_dir():
        return HttpResponse('Chrome extension directory not found.', status=404)

    buf = BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
        for file_path in sorted(ext_dir.rglob('*')):
            if file_path.is_file() and '__pycache__' not in file_path.parts:
                arcname = Path('nielit_extension') / file_path.relative_to(ext_dir)
                zf.write(file_path, arcname.as_posix())
    buf.seek(0)
    resp = HttpResponse(buf.getvalue(), content_type='application/zip')
    resp['Content-Disposition'] = 'attachment; filename="nielit_extension.zip"'
    return resp


@staff
@require_POST
def reconcile(request, pk):
    a = get_object_or_404(Applicant, pk=pk)
    if a.status in ('In progress', 'Filled', 'Failed'):
        number = request.POST.get('number','').strip()
        if request.POST.get('confirmed') == 'on' and number and len(number) <= 100 and a.status in ('In progress', 'Filled'):
            if Applicant.objects.exclude(pk=pk).filter(application_number=number).exists():
                messages.error(request, 'Application number is already assigned to another applicant.')
                return redirect('detail', pk)
            a.application_number = number
            a.status = 'Submitted'
            a.save(update_fields=['application_number','status','updated'])
            Activity.objects.create(applicant=a, event='Submission manually confirmed')
        elif request.POST.get('not_submitted') == 'on':
            a.status = 'Review'
            refresh(a)
            Activity.objects.create(applicant=a, event='Confirmed not submitted; unlocked')
    return redirect('detail', pk)


@staff
def export(request):
    response = HttpResponse(content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = 'attachment; filename="registration_status.csv"'
    response.write('\ufeff')
    writer = csv.writer(response)
    writer.writerow(['ID','Name','College','Admission','Status','Application number','Issues'])
    def safe(v):
        v = str(v)
        return "'"+v if v[:1] in ('=','+','-','@','\t','\r') else v
    for a in Applicant.objects.iterator():
        writer.writerow([safe(v) for v in [a.pk,a.name,a.college,a.admission,a.status,a.application_number,'; '.join(a.issues)]])
    return response
