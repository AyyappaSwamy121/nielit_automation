from concurrent.futures import ThreadPoolExecutor
import http.cookiejar
from io import BytesIO
from pathlib import Path
import re
import shutil
import threading
import urllib.error
import urllib.parse
import urllib.request
from PIL import Image, ImageOps
from django.conf import settings
from django.core.files.base import ContentFile
from django.db import close_old_connections
from .models import Document
from .schema import DOCS, validate

PORTAL_IMAGE_FIELDS = ('photo', 'signature', 'thumb')
SHORT_PORTAL_FILENAMES = {
    'photo': 'photo.jpg',
    'signature': 'sign.jpg',
    'thumb': 'thumb.jpg',
}
_PORTAL_IMAGE_SPECS = {
    'photo': {'size': (132, 170), 'min_bytes': 5 * 1024, 'max_bytes': 50 * 1024, 'dpi': (150, 150)},
    'signature': {'size': (170, 132), 'min_bytes': 5 * 1024, 'max_bytes': 20 * 1024, 'dpi': (150, 150)},
    'thumb': {'size': (170, 132), 'min_bytes': 5 * 1024, 'max_bytes': 20 * 1024, 'dpi': (150, 150)},
}
_DRIVE_FILE_RE = re.compile(
    r'(?:https?://)?(?:drive|docs)\.google\.com/'
    r'(?:file/d/|open\?(?:[^#]*&)?id=|uc\?(?:[^#]*&)?id=|[^?#]*/d/)'
    r'([A-Za-z0-9_-]{10,})',
    re.IGNORECASE,
)


def prepare_document(kind, upload):
    if kind not in DOCS or upload.size > 10 * 1024 * 1024:
        raise ValueError('Unsupported document or file exceeds 10 MB.')
    if kind not in ('photo', 'signature', 'thumb') and upload.name.lower().endswith('.pdf'):
        if upload.read(5) != b'%PDF-':
            raise ValueError('Invalid PDF header.')
        upload.seek(0)
        return ContentFile(upload.read(), name=kind + '.pdf')
    try:
        with Image.open(upload) as original:
            if original.width * original.height > 25_000_000:
                raise ValueError('Image is too large.')
            image = ImageOps.exif_transpose(original).convert('RGB')
            if kind in PORTAL_IMAGE_FIELDS:
                spec = _PORTAL_IMAGE_SPECS[kind]
                image = ImageOps.pad(image, spec['size'], color='white')
                for quality in range(95, 19, -5):
                    buffer = BytesIO()
                    image.save(buffer, 'JPEG', quality=quality, dpi=spec['dpi'])
                    raw = buffer.getvalue()
                    if spec['min_bytes'] <= len(raw) <= spec['max_bytes']:
                        return ContentFile(raw, name=kind + '.jpg')
                raise ValueError('Image does not meet the required size range. Supply a suitable image.')
            buffer = BytesIO()
            image.save(buffer, 'JPEG', quality=92, dpi=(150, 150))
            return ContentFile(buffer.getvalue(), name=kind + '.jpg')
    except (OSError, Image.DecompressionBombError) as exc:
        raise ValueError('Cannot read image. Use a valid image file.') from exc


def extract_drive_file_id(url):
    """Extract a Google Drive file ID from open/file/uc URL formats."""
    text = str(url or '').strip()
    if not text:
        return None
    match = _DRIVE_FILE_RE.search(text)
    if match:
        return match.group(1)
    parsed = urllib.parse.urlparse(text)
    if parsed.netloc.lower() in ('drive.google.com', 'docs.google.com'):
        file_id = urllib.parse.parse_qs(parsed.query).get('id', [''])[0].strip()
        if re.fullmatch(r'[A-Za-z0-9_-]{10,}', file_id):
            return file_id
    return None


def _looks_like_html(content_type, raw):
    if 'text/html' in (content_type or '').lower():
        return True
    head = raw[:256].lstrip().lower()
    return head.startswith((b'<!doctype', b'<html', b'<head', b'<body', b'<script'))


def _extract_confirm_token(html_bytes):
    text = html_bytes.decode('utf-8', errors='ignore')
    for pattern in (
        r'confirm=([0-9A-Za-z_-]+)',
        r'name=["\']confirm["\'][^>]*value=["\']([^"\']+)["\']',
        r'value=["\']([^"\']+)["\'][^>]*name=["\']confirm["\']',
    ):
        match = re.search(pattern, text)
        if match:
            return match.group(1)
    if 'download-form' in text or 'uc-download-link' in text:
        return 't'
    return None


def _download_drive_bytes(file_id, field_name, timeout=15):
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    base_url = f'https://drive.google.com/uc?export=download&id={urllib.parse.quote(file_id)}'
    headers = {'User-Agent': 'Mozilla/5.0'}

    def _fetch(url):
        req = urllib.request.Request(url, headers=headers)
        with opener.open(req, timeout=timeout) as resp:
            status = getattr(resp, 'status', 200)
            ctype = resp.headers.get('Content-Type', '') if resp.headers else ''
            data = resp.read(20 * 1024 * 1024 + 1)
            return status, ctype, data

    restricted_msg = (
        f"{field_name.title()} Drive link is restricted\u2014set Drive sharing to "
        f"'Anyone with the link' or upload manually."
    )
    try:
        status, ctype, raw = _fetch(base_url)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ValueError(restricted_msg) from exc

    if status != 200 or not raw:
        raise ValueError(restricted_msg)

    if _looks_like_html(ctype, raw):
        token = _extract_confirm_token(raw)
        if token:
            confirm_url = (
                f'https://drive.google.com/uc?export=download'
                f'&confirm={urllib.parse.quote(token)}&id={urllib.parse.quote(file_id)}'
            )
            try:
                status, ctype, raw = _fetch(confirm_url)
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                raise ValueError(restricted_msg) from exc
        if status != 200 or not raw or _looks_like_html(ctype, raw):
            raise ValueError(restricted_msg)

    if len(raw) > 20 * 1024 * 1024:
        raise ValueError(f'{field_name.title()} Drive image exceeds maximum allowed size.')
    return raw


def _normalize_portal_image(kind, raw_bytes):
    spec = _PORTAL_IMAGE_SPECS[kind]
    try:
        with Image.open(BytesIO(raw_bytes)) as check_img:
            check_img.verify()
        with Image.open(BytesIO(raw_bytes)) as original:
            if original.width * original.height > 25_000_000:
                raise ValueError(f'{kind.title()} image dimensions are too large.')
            image = ImageOps.exif_transpose(original).convert('RGB')
    except (OSError, Image.DecompressionBombError) as exc:
        raise ValueError(f'{kind.title()} Drive link did not return a valid image.') from exc

    if spec['size'] is not None:
        image = ImageOps.pad(image, spec['size'], color='white')
    elif max(image.size) > 800:
        image.thumbnail((800, 800))

    min_bytes = spec['min_bytes']
    max_bytes = spec['max_bytes']
    dpi = spec['dpi']

    for subsampling in (2, 0):
        for quality in range(95, 19, -5):
            buf = BytesIO()
            image.save(buf, 'JPEG', quality=quality, subsampling=subsampling, dpi=dpi)
            out = buf.getvalue()
            if min_bytes <= len(out) <= max_bytes:
                return out

    # If a very smooth image compresses below NIELIT's 5 KB floor, pad JPEG COM metadata safely.
    buf = BytesIO()
    image.save(buf, 'JPEG', quality=95, subsampling=0, dpi=dpi)
    out = buf.getvalue()
    if len(out) < min_bytes:
        pad_needed = min_bytes - len(out) + 64
        buf = BytesIO()
        image.save(buf, 'JPEG', quality=95, subsampling=0, dpi=dpi, comment=b' ' * pad_needed)
        out = buf.getvalue()
        if len(out) <= max_bytes:
            return out

    buf = BytesIO()
    image.save(buf, 'JPEG', quality=20, dpi=dpi)
    return buf.getvalue()


def _existing_doc_path(doc):
    if not doc or not doc.file:
        return None
    try:
        path = doc.file.path
    except (ValueError, NotImplementedError):
        return None
    if path and Path(path).is_file() and Path(path).stat().st_size > 0:
        return path
    return None


def ensure_short_portal_file(candidate_pk, kind, src_path):
    """Ensure every file passed to NIELIT portal has filename < 13 chars inside portal_cache/c_<pk>/."""
    short_name = SHORT_PORTAL_FILENAMES.get(kind, f'{kind[:8]}.jpg')
    assert len(short_name) < 13, f'Portal filename {short_name!r} must be < 13 characters'
    cache_dir = Path(settings.MEDIA_ROOT) / 'portal_cache' / f'c_{candidate_pk}'
    cache_dir.mkdir(parents=True, exist_ok=True)
    dest = cache_dir / short_name
    src = Path(src_path)
    if src.resolve() != dest.resolve():
        shutil.copyfile(src, dest)
    assert len(dest.name) < 13, f'Portal filename {dest.name!r} must be < 13 characters'
    return str(dest)


def sync_candidate_drive_documents(candidate, force=False):
    """Automatically fetch, resize, and attach Photo/Signature/Thumb from candidate Drive URLs."""
    data = dict(candidate.data or {})
    synced_ids = dict(data.get('_drive_file_ids') or {})
    drive_errors = {}
    docs_by_kind = {d.kind: d for d in candidate.documents.all() if d.kind in PORTAL_IMAGE_FIELDS}

    synced = []
    cached = []
    files = {}
    cache_dir = Path(settings.MEDIA_ROOT) / 'portal_cache' / f'c_{candidate.pk}'
    data_changed = False

    pending_downloads = []
    for kind in PORTAL_IMAGE_FIELDS:
        short_name = SHORT_PORTAL_FILENAMES[kind]
        assert len(short_name) < 13
        raw_url = str(data.get(kind, '')).strip()
        file_id = extract_drive_file_id(raw_url)
        doc = docs_by_kind.get(kind)
        doc_path = _existing_doc_path(doc)
        prev_id = synced_ids.get(kind)

        if not force and doc_path:
            if prev_id == 'manual' or not file_id or prev_id == file_id:
                files[kind] = ensure_short_portal_file(candidate.pk, kind, doc_path)
                cached.append(kind)
                continue

        if not raw_url:
            if doc_path:
                files[kind] = ensure_short_portal_file(candidate.pk, kind, doc_path)
                cached.append(kind)
            continue

        if not file_id:
            if doc_path and not force:
                files[kind] = ensure_short_portal_file(candidate.pk, kind, doc_path)
                cached.append(kind)
            elif raw_url.lower().startswith(('http://', 'https://')):
                drive_errors[kind] = f'{kind.title()} Drive link is invalid or not a Google Drive URL.'
            continue

        cache_img = cache_dir / short_name
        cache_id_file = cache_dir / f'{kind}.id'
        if (
            not force
            and cache_img.is_file()
            and cache_img.stat().st_size > 0
            and cache_id_file.is_file()
            and cache_id_file.read_text(encoding='utf-8').strip() == file_id
        ):
            normalized = cache_img.read_bytes()
            doc_obj, _ = Document.objects.get_or_create(applicant=candidate, kind=kind)
            if doc_obj.file:
                doc_obj.file.delete(save=False)
            doc_obj.file.save(short_name, ContentFile(normalized), save=True)
            synced_ids[kind] = file_id
            data_changed = True
            files[kind] = ensure_short_portal_file(candidate.pk, kind, doc_obj.file.path)
            cached.append(kind)
            continue

        pending_downloads.append((kind, file_id, short_name, doc_path, prev_id))

    if pending_downloads:
        def _fetch_and_normalize(item):
            kind, file_id, *_ = item
            raw_bytes = _download_drive_bytes(file_id, kind)
            return _normalize_portal_image(kind, raw_bytes)

        downloaded = {}
        with ThreadPoolExecutor(max_workers=min(3, len(pending_downloads))) as pool:
            future_map = {pool.submit(_fetch_and_normalize, item): item for item in pending_downloads}
            for item in pending_downloads:
                kind = item[0]
                fut = next(f for f, it in future_map.items() if it[0] == kind)
                try:
                    downloaded[kind] = (fut.result(), None)
                except ValueError as exc:
                    downloaded[kind] = (None, exc)

        for kind, file_id, short_name, doc_path, prev_id in pending_downloads:
            normalized, exc = downloaded[kind]
            if exc is not None:
                if doc_path and prev_id == 'manual' and not force:
                    files[kind] = ensure_short_portal_file(candidate.pk, kind, doc_path)
                    cached.append(kind)
                else:
                    drive_errors[kind] = str(exc)
                continue

            cache_dir.mkdir(parents=True, exist_ok=True)
            cache_img = cache_dir / short_name
            cache_id_file = cache_dir / f'{kind}.id'
            cache_img.write_bytes(normalized)
            cache_id_file.write_text(file_id, encoding='utf-8')

            doc_obj, _ = Document.objects.get_or_create(applicant=candidate, kind=kind)
            if doc_obj.file:
                doc_obj.file.delete(save=False)
            doc_obj.file.save(short_name, ContentFile(normalized), save=True)

            synced_ids[kind] = file_id
            data_changed = True
            files[kind] = ensure_short_portal_file(candidate.pk, kind, doc_obj.file.path)
            synced.append(kind)

    if data.get('_drive_file_ids') != synced_ids or data.get('_drive_errors', {}) != drive_errors:
        data['_drive_file_ids'] = synced_ids
        if drive_errors:
            data['_drive_errors'] = drive_errors
        else:
            data.pop('_drive_errors', None)
        data_changed = True

    if data_changed:
        candidate.data = data
        candidate.save(update_fields=['data'])

    return {'synced': synced, 'cached': cached, 'errors': drive_errors, 'files': files}


_PREWARM_LOCK = threading.Lock()
_PREWARM_EVENTS = {}


def is_portal_cache_warm(candidate):
    """Return True if all Drive-linked portal images already exist in portal_cache/c_<pk>/."""
    data = candidate.data or {}
    synced_ids = data.get('_drive_file_ids') or {}
    drive_errors = data.get('_drive_errors') or {}
    existing_kinds = set(candidate.documents.values_list('kind', flat=True))
    cache_dir = Path(settings.MEDIA_ROOT) / 'portal_cache' / f'c_{candidate.pk}'
    for kind in PORTAL_IMAGE_FIELDS:
        file_id = extract_drive_file_id(data.get(kind))
        if not file_id or kind in drive_errors:
            continue
        if synced_ids.get(kind) == 'manual':
            continue
        cache_img = cache_dir / SHORT_PORTAL_FILENAMES[kind]
        if (
            kind not in existing_kinds
            or synced_ids.get(kind) != file_id
            or not cache_img.is_file()
            or cache_img.stat().st_size == 0
        ):
            return False
    return True


def wait_for_drive_prewarm(candidate_id, timeout=15):
    """Wait for any in-flight background Drive cache pre-warm for candidate_id."""
    with _PREWARM_LOCK:
        ev = _PREWARM_EVENTS.get(int(candidate_id))
    if ev is not None:
        return ev.wait(timeout=timeout)
    return True


def schedule_candidate_drive_prewarm(candidate_id):
    """Pre-warm Drive image cache (photo/signature/thumb) asynchronously in a background thread."""
    cid = int(candidate_id)
    with _PREWARM_LOCK:
        if cid in _PREWARM_EVENTS:
            return False
        ev = threading.Event()
        _PREWARM_EVENTS[cid] = ev

    def _worker():
        from .models import Applicant

        close_old_connections()
        try:
            applicant = Applicant.objects.prefetch_related('documents').get(pk=cid)
            sync_candidate_drive_documents(applicant, force=False)
            applicant.refresh_from_db()
            attached = list(applicant.documents.values_list('kind', flat=True))
            applicant.issues = validate(applicant.data, attached) + (applicant.data or {}).get('import_conflicts', [])
            if applicant.status not in ('Submitted', 'In progress', 'Filled'):
                applicant.status = 'Review' if applicant.issues else 'Ready'
            applicant.save(update_fields=['issues', 'status', 'updated'])
        except Applicant.DoesNotExist:
            pass
        except Exception:
            pass
        finally:
            close_old_connections()
            with _PREWARM_LOCK:
                _PREWARM_EVENTS.pop(cid, None)
            ev.set()

    threading.Thread(target=_worker, daemon=True).start()
    return True


def prepare_portal_images(candidate):
    """Resolve photo, signature, and thumb into verified local JPEG paths for portal upload."""
    if wait_for_drive_prewarm(candidate.pk, timeout=15):
        candidate.refresh_from_db()
    result = sync_candidate_drive_documents(candidate, force=False)
    if result['errors']:
        raise ValueError(' '.join(result['errors'].values()))
    return result['files']
