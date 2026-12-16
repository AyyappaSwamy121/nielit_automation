from collections import defaultdict
from pathlib import Path
from zipfile import ZipFile
from openpyxl import load_workbook
from django.db import transaction
from .documents import PORTAL_IMAGE_FIELDS, extract_drive_file_id, sync_candidate_drive_documents
from .models import Applicant
from .schema import FIELDS, DEFAULTS, clean, key, normalize, identity, validate


def open_book(path):
    with ZipFile(path) as archive:
        if sum(i.file_size for i in archive.infolist()) > 500 * 1024 * 1024:
            raise ValueError('Workbook expands beyond the supported size.')
    return load_workbook(path, read_only=True, data_only=True, keep_links=False)


def header(ws):
    for n, row in enumerate(ws.iter_rows(max_row=10, values_only=True), 1):
        columns = defaultdict(list)
        for i, cell in enumerate(row):
            if clean(cell):
                columns[key(cell)].append(i)
        mapping = {field: [i for alias in dict.fromkeys(map(key, aliases)) for i in columns.get(alias, [])] for field, aliases in FIELDS.items()}
        if mapping['name'] and (mapping['aadhaar'] or mapping['email'] or mapping['mobile']):
            return n, mapping
    return None


def sheets(path):
    book = open_book(path)
    try:
        result = []
        for ws in book:
            found = header(ws)
            if found:
                _, mapping = found
                result.append({'name': ws.title, 'applicant': bool(mapping['address'] and mapping['college']), 'admission': bool(mapping['admission'] and mapping['aadhaar'])})
        return result
    finally:
        book.close()


def rows(ws):
    found = header(ws)
    if not found:
        raise ValueError('No recognised applicant header in this sheet.')
    n, mapping = found
    for number, row in enumerate(ws.iter_rows(min_row=n+1, values_only=True), n+1):
        data = {}
        for field, indexes in mapping.items():
            data[field] = next((clean(row[i]) for i in indexes if i < len(row) and clean(row[i])), '')
        data = normalize(data)
        if data.get('name'):
            yield number, data


def make_index(ws):
    index = defaultdict(list)
    for _, data in rows(ws):
        a = data.get('aadhaar', '')
        if a.isdigit() and len(a) == 12:
            index[a].append(data)
    return index


def admission_value(value):
    if key(value) in ('yes', 'y', 'true', '1'):
        return 'Yes'
    if key(value) in ('no', 'n', 'false', '0'):
        return 'No'
    return 'Unknown'


def import_batch(batch, primary, supplement='', admission_sheet='', college='', admitted_only=False):
    book = open_book(batch.workbook.path)
    report = dict(rows=0, imported=0, duplicates=0, filtered=0, missing_identity=0, review=0, ready=0, conflicts=0)
    sync_targets = []
    try:
        available = {x['name']: x for x in sheets(batch.workbook.path)}
        if primary not in available or not available[primary]['applicant']:
            raise ValueError('Select an applicant sheet containing address and college.')
        if supplement and (supplement not in available or not available[supplement]['applicant'] or supplement == primary):
            raise ValueError('Invalid supplementary applicant sheet.')
        if admission_sheet and (admission_sheet not in available or not available[admission_sheet]['admission']):
            raise ValueError('Admission sheet must contain Aadhaar and AdmissionGranted.')
        extra = make_index(book[supplement]) if supplement else {}
        admissions = make_index(book[admission_sheet]) if admission_sheet else {}
        with transaction.atomic():
            for number, data in rows(book[primary]):
                report['rows'] += 1
                a = data.get('aadhaar', '')
                conflicts = []
                for other in extra.get(a, []):
                    if key(other['name']) != key(data['name']):
                        conflicts.append('Supplementary name differs; no merge performed')
                        continue
                    for field, value in other.items():
                        if not data.get(field) and value:
                            data[field] = value
                        elif field in ('dob', 'gender', 'apaar', 'college', 'mobile', 'email') and value and key(data[field]) != key(value):
                            conflicts.append('Supplementary conflict: ' + field)
                if college and key(college) not in key(data.get('college')):
                    report['filtered'] += 1
                    continue
                matches = admissions.get(a, [])
                flags = {admission_value(x.get('admission')) for x in matches if key(x['name']) == key(data['name'])} - {'Unknown'}
                admission = admission_value(data.get('admission'))
                if admission_sheet:
                    admission = next(iter(flags)) if len(flags) == 1 else 'Unknown'
                    if matches and not flags:
                        conflicts.append('Admission match not confirmed')
                    if len(flags) > 1:
                        conflicts.append('Contradictory admission status')
                if admitted_only and admission != 'Yes':
                    report['filtered'] += 1
                    continue
                ident = identity(data)
                if not ident:
                    report['missing_identity'] += 1
                    continue
                if Applicant.objects.filter(identity=ident).exists():
                    report['duplicates'] += 1
                    continue
                data.update(DEFAULTS)
                data['import_conflicts'] = sorted(set(conflicts))
                issues = validate(data) + data['import_conflicts']
                status = 'Review' if issues else 'Ready'
                applicant = Applicant.objects.create(batch=batch, source_sheet=primary, source_row=number, identity=ident, name=data['name'], college=data.get('college',''), admission=admission, data=data, issues=issues, status=status)
                if any(extract_drive_file_id(data.get(k)) for k in PORTAL_IMAGE_FIELDS):
                    sync_targets.append((applicant.pk, status))
                report['imported'] += 1
                report[status.lower()] += 1
                report['conflicts'] += bool(conflicts)
            batch.sheet = primary
            batch.report = report
            batch.save(update_fields=['sheet', 'report'])

        # Run Drive sync strictly AFTER transaction.atomic() releases the SQLite write lock,
        # and defer bulk imports (>10 rows) to detail-page pre-warming to prevent request timeouts/locks.
        if sync_targets and len(sync_targets) <= 10:
            for app_pk, old_status in sync_targets:
                applicant = Applicant.objects.prefetch_related('documents').get(pk=app_pk)
                sync_candidate_drive_documents(applicant)
                attached = list(applicant.documents.values_list('kind', flat=True))
                issues = validate(applicant.data, attached) + applicant.data.get('import_conflicts', [])
                new_status = 'Review' if issues else 'Ready'
                applicant.issues = issues
                applicant.status = new_status
                applicant.save(update_fields=['issues', 'status', 'updated'])
                if old_status != new_status:
                    report[old_status.lower()] = max(0, report[old_status.lower()] - 1)
                    report[new_status.lower()] += 1
            batch.report = report
            batch.save(update_fields=['report'])

        return report
    finally:
        book.close()
