import asyncio
import json
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch
from django.conf import settings
from django.core.files.base import ContentFile
from django.core.management import call_command
from django.test import TestCase, TransactionTestCase, override_settings
from django.contrib.auth import get_user_model
from django.urls import reverse
from .automation_session import PersistentPortalWorker, _run_static_url_prerequisites
from .documents import SHORT_PORTAL_FILENAMES, extract_drive_file_id, prepare_portal_images, sync_candidate_drive_documents
from .schema import split_address, normalize, normalize_parent_name, validate, identity, FIELDS, DEFAULTS, DOCS
from .importer import admission_value, header, rows
from .models import ImportBatch, Applicant, Document, Activity
from .management.commands.portal import (
    _format_field_value,
    _match_select_option,
    automate_single_candidate,
    build_candidate_payload,
    calculate_split_geometry,
    fill_fields,
)
from PIL import Image
from openpyxl import Workbook


class SchemaTests(TestCase):
    def test_address_not_truncated(self):
        address = 'House 12 Main Road Example Nagar East Zone Near Central School'
        lines = split_address(address)
        self.assertEqual(' '.join(x for x in lines if x), address)
        self.assertTrue(all(len(x) <= 30 for x in lines))
        self.assertIsNone(split_address('a' * 31))

    def test_no_inferred_guardian(self):
        data = normalize({'name':'Example Applicant', 'alternate_mobile':'9876543210'})
        self.assertEqual(data.get('guardian_mobile', ''), '')
        self.assertNotIn('Missing: guardian mobile', validate(data))

    def test_identity_and_admission(self):
        data = normalize({'name':'Example Applicant', 'aadhaar':'2345 6789 0123'})
        self.assertEqual(identity(data), identity({'aadhaar':'234567890123'}))
        self.assertEqual(admission_value('Y'), 'Yes')
        self.assertEqual(admission_value('N'), 'No')
        self.assertEqual(admission_value('unverified'), 'Unknown')

    def test_header_below_title(self):
        wb = Workbook()
        ws = wb.active
        ws.append(['Course title'])
        ws.append(['Name', 'Aadhaar', 'AdmissionGranted'])
        ws.append(['Sample', '234567890123', 'Yes'])
        self.assertEqual(header(ws)[0], 2)
        row, data = next(rows(ws))
        self.assertEqual(row, 3)
        self.assertEqual(data['admission'], 'Yes')


class AccessTests(TestCase):
    def test_anonymous_redirected(self):
        self.assertEqual(self.client.get('/').status_code, 302)

    def test_staff_dashboard(self):
        staff = get_user_model().objects.create_user('operator', password='test-only-12345', is_staff=True)
        self.client.force_login(staff)
        self.assertEqual(self.client.get('/').status_code, 200)
        self.assertEqual(self.client.get('/upload/').status_code, 200)


class ImportTests(TestCase):
    def test_duplicate_import(self):
        from io import BytesIO, StringIO
        from tempfile import TemporaryDirectory
        from django.core.files.base import ContentFile
        from django.test import override_settings
        from .models import ImportBatch, Applicant
        from .importer import import_batch
        wb = Workbook()
        ws = wb.active
        ws.title = 'Applicants'
        ws.append(['Applicant Full Name', 'Applicant Aadhar Card Number', 'Complete Address', 'Name of Educational Institution'])
        ws.append(['Example Applicant', '234567890123', 'Main Road', 'Example College'])
        ws.append(['Example Applicant', '234567890123', 'Main Road', 'Example College'])
        stream = BytesIO()
        wb.save(stream)
        with TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=directory):
            batch = ImportBatch.objects.create(filename='sample.xlsx', workbook=ContentFile(stream.getvalue(), name='sample.xlsx'))
            report = import_batch(batch, 'Applicants')
            self.assertEqual(report['imported'], 1)
            self.assertEqual(report['duplicates'], 1)
            self.assertEqual(Applicant.objects.get().status, 'Review')


class PortalAutomationTests(TestCase):
    def setUp(self):
        self.staff = get_user_model().objects.create_user(
            'deskstaff', password='test-only-12345', is_staff=True
        )
        self.client.force_login(self.staff)
        self.batch = ImportBatch.objects.create(filename='test.xlsx', sheet='Sheet1')
        self.valid_data = normalize(
            {
                'name': 'Example Applicant',
                'father': 'Example Father',
                'mother': 'Example Mother',
                'gender': 'Female',
                'dob': '2004-05-10',
                'category': 'General',
                'religion': 'Hindu',
                'mobile': '9876543210',
                'guardian_mobile': '9876543211',
                'email': 'applicant@example.com',
                'address': 'House 12 Main Road Example Nagar',
                'state': 'Andhra Pradesh',
                'district': 'East Godavari',
                'pincode': '533437',
                'aadhaar': '234567890123',
                'apaar': '123456789012',
                'qualification': 'B.Tech',
                'college': 'Pragati University',
                'course': 'AIDA',
                **DEFAULTS,
            }
        )

    def _create_applicant(self, data=None, attach_docs=True, status='Ready'):
        payload = dict(data if data is not None else self.valid_data)
        ident = identity(payload) or 'fallback-ident-' + str(Applicant.objects.count() + 1)
        applicant = Applicant.objects.create(
            batch=self.batch,
            source_sheet='Sheet1',
            source_row=Applicant.objects.count() + 2,
            identity=ident,
            name=payload.get('name', 'Incomplete'),
            college=payload.get('college', ''),
            data=payload,
            issues=[],
            status=status,
        )
        if attach_docs:
            for kind in ('photo', 'signature', 'thumb'):
                Document.objects.create(
                    applicant=applicant,
                    kind=kind,
                    file=ContentFile(b'dummy-image-bytes', name=f'{kind}.jpg'),
                )
        applicant.issues = validate(
            applicant.data, applicant.documents.values_list('kind', flat=True)
        )
        if status in ('Ready', 'Review'):
            applicant.status = 'Review' if applicant.issues else 'Ready'
        applicant.save()
        return applicant

    @patch('registration.views.automate_single_candidate')
    def test_validation_gate_blocks_invalid_candidate(self, mock_automate):
        with TemporaryDirectory() as tmp:
            with override_settings(MEDIA_ROOT=tmp):
                bad_data = dict(self.valid_data)
                bad_data['aadhaar'] = ''
                bad_data['email'] = 'not-an-email'
                applicant = self._create_applicant(data=bad_data, attach_docs=False, status='Review')

                res = self.client.post(
                    reverse('trigger_automation', args=[applicant.pk]),
                    {'verified_checkbox': 'on'},
                    HTTP_ACCEPT='application/json',
                )
                self.assertEqual(res.status_code, 400)
                self.assertFalse(res.json()['ok'])
                mock_automate.assert_not_called()

                detail_res = self.client.get(reverse('detail', args=[applicant.pk]))
                self.assertContains(detail_res, 'name="verified_checkbox" disabled')

    @patch('registration.views.automate_single_candidate')
    def test_unchecked_verification_box_rejected(self, mock_automate):
        with TemporaryDirectory() as tmp:
            with override_settings(MEDIA_ROOT=tmp):
                applicant = self._create_applicant()
                res = self.client.post(
                    reverse('trigger_automation', args=[applicant.pk]),
                    {},
                    HTTP_ACCEPT='application/json',
                )
                self.assertEqual(res.status_code, 400)
                self.assertIn('verified', res.json()['error'].lower())
                mock_automate.assert_not_called()

    @patch('registration.views.threading.Thread')
    @patch('registration.views.automate_single_candidate')
    def test_valid_trigger_invokes_automation_and_blocks_duplicates(self, mock_automate, mock_thread):
        def run_sync(*args, **kwargs):
            target = kwargs.get('target') or args[0]
            t_args = kwargs.get('args', ())
            t_obj = MagicMock()
            t_obj.start.side_effect = lambda: target(*t_args)
            return t_obj

        mock_thread.side_effect = run_sync

        with TemporaryDirectory() as tmp:
            with override_settings(MEDIA_ROOT=tmp):
                applicant = self._create_applicant()

                def fake_automate(candidate_id, **kwargs):
                    Applicant.objects.filter(pk=candidate_id).update(status='Filled')
                    return {'status': 'Filled'}

                mock_automate.side_effect = fake_automate

                res = self.client.post(
                    reverse('trigger_automation', args=[applicant.pk]),
                    {'verified_checkbox': 'on', 'screen_width': '1920', 'screen_height': '1080'},
                    HTTP_ACCEPT='application/json',
                )
                self.assertEqual(res.status_code, 200)
                self.assertTrue(res.json()['ok'])
                mock_automate.assert_called_once()
                self.assertEqual(mock_automate.call_args.args[0], applicant.pk)
                self.assertEqual(mock_automate.call_args.kwargs['screen_width'], 1920)
                self.assertEqual(mock_automate.call_args.kwargs['screen_height'], 1080)

                applicant.refresh_from_db()
                self.assertEqual(applicant.status, 'Filled')

                # Duplicate launch while Filled/In progress must be blocked
                dup = self.client.post(
                    reverse('trigger_automation', args=[applicant.pk]),
                    {'verified_checkbox': 'on'},
                    HTTP_ACCEPT='application/json',
                )
                self.assertEqual(dup.status_code, 409)

    @patch('registration.management.commands.portal.sync_playwright')
    def test_automate_single_candidate_positions_browser_and_fills(self, mock_playwright):
        mock_p = MagicMock()
        mock_browser = MagicMock()
        mock_context = MagicMock()
        mock_page = MagicMock()
        mock_page.url = 'https://student.nielit.gov.in/'
        mock_page.frames = []
        mock_browser.new_context.return_value = mock_context
        mock_context.new_page.return_value = mock_page
        mock_p.chromium.launch.return_value = mock_browser
        mock_playwright.return_value.__enter__.return_value = mock_p

        with TemporaryDirectory() as tmp:
            with override_settings(MEDIA_ROOT=tmp, DATA_DIR=settings.DATA_DIR):
                applicant = self._create_applicant()
                with patch.dict('os.environ', {
                    'DISPLAY': ':99',
                    'PORTAL_DISPLAY_MODE': 'headed',
                    'PORTAL_HEADLESS': 'false',
                }):
                    result = automate_single_candidate(
                        applicant.pk,
                        interactive=False,
                        screen_width=1366,
                        screen_height=768,
                        wait_until_closed=False,
                    )
                self.assertEqual(result['status'], 'Filled')
                launch_kwargs = mock_p.chromium.launch.call_args.kwargs
                self.assertFalse(launch_kwargs['headless'])
                self.assertIn('--window-position=683,0', launch_kwargs['args'])
                self.assertIn('--window-size=683,768', launch_kwargs['args'])
                mock_page.goto.assert_called_once()

                applicant.refresh_from_db()
                self.assertEqual(applicant.status, 'Filled')
                self.assertTrue(Activity.objects.filter(applicant=applicant, event='Portal fill attempted').exists())

    @patch('registration.management.commands.portal.fill_fields')
    @patch('registration.management.commands.portal.sync_playwright')
    def test_no_repeated_fill_loop_on_filled_frame(self, mock_playwright, mock_fill):
        mock_p = MagicMock()
        mock_browser = MagicMock()
        mock_context = MagicMock()
        mock_page = MagicMock()
        mock_frame = MagicMock()
        mock_frame.url = 'https://student.nielit.gov.in/CAND/NielitRegistration.aspx'
        # First check (after initial mark) reports already filled (False = does NOT need fill)
        mock_frame.evaluate.return_value = False
        mock_page.url = 'https://student.nielit.gov.in/'
        mock_page.frames = [mock_frame]
        hooks = {}
        mock_page.on.side_effect = lambda ev, fn: hooks.setdefault(ev, fn)
        mock_context.pages = [mock_page]
        mock_context.new_page.return_value = mock_page
        mock_browser.new_context.return_value = mock_context
        # Run 3 loop ticks then disconnect
        mock_browser.is_connected.side_effect = [True, True, True, False]

        def simulate_postback_then_wait(*args, **kwargs):
            if 'framenavigated' in hooks:
                hooks['framenavigated'](mock_frame)
            if 'load' in hooks:
                hooks['load']()

        mock_page.wait_for_timeout.side_effect = simulate_postback_then_wait
        mock_p.chromium.launch.return_value = mock_browser
        mock_playwright.return_value.__enter__.return_value = mock_p
        mock_fill.return_value = (['name'], [])

        with TemporaryDirectory() as tmp:
            with override_settings(MEDIA_ROOT=tmp, DATA_DIR=settings.DATA_DIR):
                applicant = self._create_applicant()
                result = automate_single_candidate(
                    applicant.pk,
                    interactive=False,
                    wait_until_closed=True,
                )
                self.assertEqual(result['status'], 'Filled')
                # Must only fill once; spurious framenavigated/load on already-filled frame must not re-loop.
                self.assertEqual(mock_fill.call_count, 1)

    def test_split_screen_geometry_calculation(self):
        g1 = calculate_split_geometry(1920, 1080)
        self.assertEqual(g1['left'], {'x': 0, 'y': 0, 'width': 960, 'height': 1080})
        self.assertEqual(g1['right'], {'x': 960, 'y': 0, 'width': 960, 'height': 1080})

        g2 = calculate_split_geometry(1366, 768)
        self.assertEqual(g2['left'], {'x': 0, 'y': 0, 'width': 683, 'height': 768})
        self.assertEqual(g2['right'], {'x': 683, 'y': 0, 'width': 683, 'height': 768})

        with patch('registration.management.commands.portal.detect_screen_resolution', return_value=(1920, 1080)):
            g_fallback = calculate_split_geometry(None, 'bad')
            self.assertEqual(g_fallback['right'], {'x': 960, 'y': 0, 'width': 960, 'height': 1080})

    def test_portal_mapping_integrity_and_missing_optional_files(self):
        mapping = json.loads((settings.BASE_DIR / 'portal_mapping.json').read_text(encoding='utf-8'))
        known_keys = set(FIELDS) | set(DEFAULTS) | set(DOCS) | {'address1', 'address2', 'address3', 'same_as_permanent_address'}
        for field_key in mapping['fields']:
            self.assertIn(field_key, known_keys)

        with TemporaryDirectory() as tmp:
            with override_settings(MEDIA_ROOT=tmp):
                applicant = self._create_applicant(attach_docs=False, status='Review')
                # Attach a Document whose underlying file does not exist on disk
                Document.objects.create(applicant=applicant, kind='photo', file='documents/missing.jpg')
                data, files = build_candidate_payload(applicant)
                self.assertEqual(data['address1'], 'House 12 Main Road Example')
                self.assertEqual(data['address2'], 'Nagar')
                self.assertEqual(files, {})

    def test_bilingual_select_and_date_formatting(self):
        self.assertEqual(
            _match_select_option(['--Select One--', 'Single / अविवाहित', 'Married / विवाहित'], 'Single'),
            'Single / अविवाहित',
        )
        self.assertEqual(
            _match_select_option(
                ['--Select One--', 'IT/2026/00141-9 - NIELIT CHENNAI, CHENNAI'],
                'IT/2026/00141-9 – NIELIT CHENNAI',
                field='centre',
            ),
            'IT/2026/00141-9 - NIELIT CHENNAI, CHENNAI',
        )
        self.assertEqual(
            _match_select_option(['NIELIT Center/Accredited Institute'], 'Through Institute', field='applied_as'),
            'NIELIT Center/Accredited Institute',
        )
        self.assertEqual(
            _format_field_value('2004-07-01', {'date_format': '%d-%b-%Y'}),
            '01-Jul-2004',
        )

    @patch('registration.management.commands.portal.sync_playwright')
    @patch('builtins.input', side_effect=['AUTHORISED', 'f', 'q'])
    def test_cli_portal_command_regression(self, mock_input, mock_playwright):
        mock_p = MagicMock()
        mock_browser = MagicMock()
        mock_context = MagicMock()
        mock_page = MagicMock()
        mock_page.url = 'https://student.nielit.gov.in/'
        mock_page.frames = []
        mock_context.pages = [mock_page]
        mock_context.new_page.return_value = mock_page
        mock_browser.new_context.return_value = mock_context
        mock_p.chromium.launch.return_value = mock_browser
        mock_playwright.return_value.__enter__.return_value = mock_p

        with TemporaryDirectory() as tmp:
            with override_settings(MEDIA_ROOT=tmp):
                applicant = self._create_applicant()
                stdout = StringIO()
                call_command('portal', applicant.pk, stdout=stdout)
                applicant.refresh_from_db()
                self.assertEqual(applicant.status, 'In progress')
                self.assertIn('Filled:', stdout.getvalue())

    @patch('registration.views.prepare_portal_images', return_value={'photo': '/tmp/p.jpg'})
    @patch('registration.views.request_fill_now')
    @patch('registration.views.get_session_fill_state')
    def test_trigger_fill_now_endpoint(self, mock_state, mock_fill_now, mock_prep):
        with TemporaryDirectory() as tmp:
            with override_settings(MEDIA_ROOT=tmp):
                applicant = self._create_applicant()
                mock_state.return_value = {'active': True, 'is_filling': False, 'filled_count': 0}
                mock_fill_now.return_value = (True, 'ok', 'Downloading Drive images & filling...')
                res = self.client.post(
                    reverse('fill_now', args=[applicant.pk]),
                    HTTP_ACCEPT='application/json',
                )
                self.assertEqual(res.status_code, 200)
                self.assertTrue(res.json()['ok'])
                mock_fill_now.assert_called_once_with(
                    applicant.pk, force=False, extra_files={'photo': '/tmp/p.jpg'}
                )

                # Concurrent fill busy -> 409
                mock_state.return_value = {'active': True, 'is_filling': True, 'filled_count': 0}
                res_busy = self.client.post(
                    reverse('fill_now', args=[applicant.pk]),
                    HTTP_ACCEPT='application/json',
                )
                self.assertEqual(res_busy.status_code, 409)
                self.assertFalse(res_busy.json()['ok'])

                # Inactive session -> 409
                mock_state.return_value = {'active': False, 'is_filling': False, 'filled_count': 0}
                res_inactive = self.client.post(
                    reverse('fill_now', args=[applicant.pk]),
                    HTTP_ACCEPT='application/json',
                )
                self.assertEqual(res_inactive.status_code, 409)
                self.assertFalse(res_inactive.json()['ok'])

                # Private Drive link error -> 400
                mock_state.return_value = {'active': True, 'is_filling': False, 'filled_count': 0}
                mock_prep.side_effect = ValueError('Photo Drive link is not publicly accessible or invalid.')
                res_bad_drive = self.client.post(
                    reverse('fill_now', args=[applicant.pk]),
                    HTTP_ACCEPT='application/json',
                )
                self.assertEqual(res_bad_drive.status_code, 400)
                self.assertIn('publicly accessible', res_bad_drive.json()['error'])

    def test_drive_url_parsing(self):
        self.assertEqual(
            extract_drive_file_id('https://drive.google.com/open?id=198sy_gSZspA12345'),
            '198sy_gSZspA12345',
        )
        self.assertEqual(
            extract_drive_file_id('https://drive.google.com/file/d/1Uc1OOuSw2qn98765/view?usp=sharing'),
            '1Uc1OOuSw2qn98765',
        )
        self.assertEqual(
            extract_drive_file_id('https://drive.google.com/uc?export=download&id=16W9FstzX7FDabcde'),
            '16W9FstzX7FDabcde',
        )
        self.assertIsNone(extract_drive_file_id('https://example.com/not-drive.jpg'))

    @patch('registration.documents.urllib.request.build_opener')
    def test_private_drive_html_rejected(self, mock_opener):
        fake_resp = MagicMock()
        fake_resp.status = 200
        fake_resp.headers = {'Content-Type': 'text/html; charset=utf-8'}
        fake_resp.read.return_value = b'<!doctype html><html><body>Sign in to Google Drive</body></html>'
        fake_resp.__enter__.return_value = fake_resp
        mock_opener.return_value.open.return_value = fake_resp

        with TemporaryDirectory() as tmp:
            with override_settings(MEDIA_ROOT=tmp):
                bad_data = dict(self.valid_data)
                bad_data['photo'] = 'https://drive.google.com/open?id=198sy_gSZspA12345'
                applicant = self._create_applicant(data=bad_data, attach_docs=False, status='Review')
                with self.assertRaises(ValueError) as ctx:
                    prepare_portal_images(applicant)
                self.assertIn('Photo Drive link is restricted', str(ctx.exception))

    @patch('registration.documents.urllib.request.build_opener')
    def test_drive_image_download_and_smart_caching(self, mock_opener):
        png_stream = BytesIO()
        Image.new('RGBA', (200, 240), (30, 80, 140, 255)).save(png_stream, format='PNG')
        png_bytes = png_stream.getvalue()

        def make_resp(*args, **kwargs):
            r = MagicMock()
            r.status = 200
            r.headers = {'Content-Type': 'image/png'}
            r.read.return_value = png_bytes
            r.__enter__.return_value = r
            return r

        mock_opener.return_value.open.side_effect = make_resp

        with TemporaryDirectory() as tmp:
            with override_settings(MEDIA_ROOT=tmp):
                data = dict(self.valid_data)
                data['photo'] = 'https://drive.google.com/open?id=1PhotoIdABCDEFGH'
                data['signature'] = 'https://drive.google.com/file/d/1SignIdABCDEFGH/view'
                data['thumb'] = 'https://drive.google.com/uc?id=1ThumbIdABCDEFGH'
                applicant = self._create_applicant(data=data, attach_docs=False, status='Review')

                resolved = prepare_portal_images(applicant)
                self.assertEqual(set(resolved.keys()), {'photo', 'signature', 'thumb'})
                self.assertEqual(mock_opener.return_value.open.call_count, 3)

                for kind, path_str in resolved.items():
                    self.assertTrue(Path(path_str).is_file())
                    self.assertLess(len(Path(path_str).name), 13)
                    self.assertTrue((Path(tmp) / 'portal_cache' / f'c_{applicant.pk}' / SHORT_PORTAL_FILENAMES[kind]).is_file())
                    with Image.open(path_str) as im:
                        self.assertEqual(im.format, 'JPEG')

                # Second call must hit portal_cache without network downloads
                resolved_cached = prepare_portal_images(applicant)
                self.assertEqual(resolved_cached, resolved)
                self.assertEqual(mock_opener.return_value.open.call_count, 3)

    def test_file_input_hidden_supported_and_idempotent_no_duplicate_upload(self):
        with TemporaryDirectory() as tmp:
            files = {}
            for kind in ('photo', 'signature', 'thumb'):
                p = f'{tmp}/{kind}.jpg'
                Image.new('RGB', (132, 170), 'white').save(p, 'JPEG')
                files[kind] = p

            mock_frame = MagicMock()
            mock_frame.url = 'https://student.nielit.gov.in/CAND/NielitRegistration.aspx'

            locators = {}
            for sel in ('#ImgUpload', '#ImgUploadSignature', '#ImgUploadThumb'):
                el = MagicMock()
                el.is_enabled.return_value = True
                el.is_visible.return_value = False  # Hidden behind custom styled button
                el.get_attribute.side_effect = lambda attr, _s=sel: (
                    'file' if attr == 'type' else ''
                )
                el.evaluate.side_effect = lambda expr: (
                    'input' if 'tagName' in expr else False
                )
                loc = MagicMock()
                loc.count.return_value = 1
                loc.nth.return_value = el
                locators[sel] = (loc, el)

            mock_frame.locator.side_effect = lambda sel: locators[sel][0]
            mock_page = MagicMock()
            mock_page.url = 'https://student.nielit.gov.in/'
            mock_page.frames = [mock_frame]

            mapping = {
                'photo': {'selector': '#ImgUpload', 'type': 'file'},
                'signature': {'selector': '#ImgUploadSignature', 'type': 'file'},
                'thumb': {'selector': '#ImgUploadThumb', 'type': 'file'},
            }
            session_filled = set()
            uploaded_files = set()

            c1, p1 = fill_fields(
                mock_page, {}, files, mapping,
                uploaded_files=uploaded_files, filled_fields=session_filled,
            )
            self.assertEqual(c1, ['photo', 'signature', 'thumb'])
            self.assertEqual(p1, [])
            for sel, (_, el) in locators.items():
                self.assertEqual(el.set_input_files.call_count, 1)

            # Calling fill_fields a second time on the same page must NOT call set_input_files again
            c2, p2 = fill_fields(
                mock_page, {}, files, mapping,
                uploaded_files=uploaded_files, filled_fields=session_filled,
            )
            self.assertEqual(c2, ['photo', 'signature', 'thumb'])
            self.assertEqual(p2, [])
            for sel, (_, el) in locators.items():
                self.assertEqual(el.set_input_files.call_count, 1)

    def test_cascading_dropdown_dynamic_wait_and_selection(self):
        # Verify spaceless/case-insensitive matching for 1.2.1 and substring matching for 1.2.2
        self.assertEqual(
            _match_select_option(['--Select One--', 'Tamil Nadu', 'Delhi'], 'tamilnadu', field='centre_state'),
            'Tamil Nadu',
        )
        self.assertEqual(
            _match_select_option(['--Select One--', 'Tamil Nadu', 'Delhi'], 'TAMIL NADU', field='centre_state'),
            'Tamil Nadu',
        )

        centre_options = ['--Select One--']
        mock_frame = MagicMock()
        mock_frame.url = 'https://student.nielit.gov.in/CAND/NielitRegistration.aspx'

        state_el = MagicMock()
        state_el.is_enabled.return_value = True
        state_el.is_visible.return_value = True
        state_el.get_attribute.side_effect = lambda a: "__doPostBack('DdlAccState','')" if a == 'onchange' else ''
        state_el.evaluate.side_effect = lambda expr: 'select' if 'tagName' in expr else '--Select One--'
        state_opts = MagicMock()
        state_opts.all_text_contents.return_value = ['--Select One--', 'Tamil Nadu', 'Delhi']
        state_el.locator.return_value = state_opts

        centre_el = MagicMock()
        centre_el.is_enabled.return_value = True
        centre_el.is_visible.return_value = True
        centre_el.get_attribute.return_value = ''
        centre_el.evaluate.side_effect = lambda expr: 'select' if 'tagName' in expr else '--Select One--'
        centre_opts = MagicMock()
        centre_opts.all_text_contents.side_effect = lambda: list(centre_options)
        centre_el.locator.return_value = centre_opts

        def populate_on_wait(*args, **kwargs):
            centre_options.append('IT/2026/00141-9 - NIELIT CHENNAI, CHENNAI')

        mock_frame.wait_for_function.side_effect = populate_on_wait

        loc_state = MagicMock()
        loc_state.count.return_value = 1
        loc_state.nth.return_value = state_el
        loc_centre = MagicMock()
        loc_centre.count.return_value = 1
        loc_centre.nth.return_value = centre_el

        mock_frame.locator.side_effect = lambda sel: loc_state if sel == '#DdlAccState' else loc_centre
        mock_page = MagicMock()
        mock_page.url = 'https://student.nielit.gov.in/'
        mock_page.frames = [mock_frame]

        mapping = {
            'centre_state': {'selector': '#DdlAccState', 'wait_for_dependent': '#DdlAccCentre'},
            'centre': {'selector': '#DdlAccCentre'},
        }
        data = {'centre_state': 'TAMIL NADU', 'centre': 'IT/2026/00141-9'}
        c, pend = fill_fields(mock_page, data, {}, mapping)
        self.assertEqual(c, ['centre_state', 'centre'])
        self.assertEqual(pend, [])
        mock_frame.wait_for_function.assert_called_once()
        state_el.select_option.assert_called_once_with(label='Tamil Nadu', timeout=3000)
        centre_el.select_option.assert_called_once_with(
            label='IT/2026/00141-9 - NIELIT CHENNAI, CHENNAI', timeout=3000
        )

    def test_parent_names_normalization_and_filling(self):
        self.assertEqual(normalize_parent_name('  ram   kumar  '), 'RAM KUMAR')
        with TemporaryDirectory() as tmp:
            with override_settings(MEDIA_ROOT=tmp):
                d = dict(self.valid_data)
                d.pop('father', None)
                d.pop('mother', None)
                d['father_name'] = '  suresh   rao  '
                d['mother_name'] = '  lakshmi  devi '
                applicant = self._create_applicant(data=normalize(d))
                payload_data, _ = build_candidate_payload(applicant)
                self.assertEqual(payload_data['father'], 'SURESH RAO')
                self.assertEqual(payload_data['mother'], 'LAKSHMI DEVI')

                mock_frame = MagicMock()
                mock_frame.url = 'https://student.nielit.gov.in/CAND/NielitRegistration.aspx'
                inputs = {}
                for sel, expected_val in (('#txtFatherName', 'SURESH RAO'), ('#txtMotherName', 'LAKSHMI DEVI')):
                    el = MagicMock()
                    el.is_enabled.return_value = True
                    el.is_visible.return_value = True
                    el.is_editable.return_value = True
                    el.get_attribute.side_effect = lambda a: 'text' if a == 'type' else ('60' if a == 'maxlength' else '')
                    el.evaluate.return_value = 'input'
                    el.input_value.side_effect = ['', expected_val]
                    loc = MagicMock()
                    loc.count.return_value = 1
                    loc.nth.return_value = el
                    inputs[sel] = (loc, el)

                empty_loc = MagicMock()
                empty_loc.count.return_value = 0
                mock_frame.locator.side_effect = lambda sel: inputs[sel][0] if sel in inputs else empty_loc
                mock_page = MagicMock()
                mock_page.url = 'https://student.nielit.gov.in/'
                mock_page.frames = [mock_frame]
                mapping = {
                    'father': {'selector': '#txtFatherName'},
                    'mother': {'selector': '#txtMotherName'},
                }
                c, pend = fill_fields(mock_page, payload_data, {}, mapping)
                self.assertEqual(c, ['father', 'mother'])
                self.assertEqual(pend, [])
                inputs['#txtFatherName'][1].fill.assert_called_once_with('SURESH RAO', timeout=3000)
                inputs['#txtMotherName'][1].fill.assert_called_once_with('LAKSHMI DEVI', timeout=3000)

    @patch('registration.documents.urllib.request.build_opener')
    def test_image_sanitization_and_size_compliance(self, mock_opener):
        # Create oversized RGBA PNG with EXIF orientation tag (6 = 90 deg rotation)
        big_img = Image.new('RGBA', (1600, 1200), (80, 140, 200, 128))
        exif = Image.Exif()
        exif[274] = 6
        png_stream = BytesIO()
        big_img.save(png_stream, format='PNG', exif=exif.tobytes())
        raw_png = png_stream.getvalue()

        def make_resp(*args, **kwargs):
            r = MagicMock()
            r.status = 200
            r.headers = {'Content-Type': 'image/png'}
            r.read.return_value = raw_png
            r.__enter__.return_value = r
            return r

        mock_opener.return_value.open.side_effect = make_resp

        with TemporaryDirectory() as tmp:
            with override_settings(MEDIA_ROOT=tmp):
                data = dict(self.valid_data)
                data['photo'] = 'https://drive.google.com/open?id=1BigPhoto123456'
                data['signature'] = 'https://drive.google.com/open?id=1BigSign123456'
                data['thumb'] = 'https://drive.google.com/open?id=1BigThumb123456'
                applicant = self._create_applicant(data=data, attach_docs=False, status='Review')

                resolved = prepare_portal_images(applicant)
                expected_specs = {
                    'photo': ((132, 170), 5120, 51200),
                    'signature': ((170, 132), 5120, 20480),
                    'thumb': ((170, 132), 5120, 20480),
                }
                for kind, (dims, lo, hi) in expected_specs.items():
                    path = resolved[kind]
                    size_bytes = len(open(path, 'rb').read())
                    self.assertGreaterEqual(size_bytes, lo)
                    self.assertLessEqual(size_bytes, hi)
                    with Image.open(path) as im:
                        self.assertEqual(im.format, 'JPEG')
                        self.assertEqual(im.mode, 'RGB')
                        self.assertEqual(im.size, dims)

    def test_sequential_file_uploads_and_dialog_capture(self):
        with TemporaryDirectory() as tmp:
            p = f'{tmp}/photo.jpg'
            Image.new('RGB', (132, 170), 'white').save(p, 'JPEG')

            mock_frame = MagicMock()
            mock_frame.url = 'https://student.nielit.gov.in/CAND/NielitRegistration.aspx'
            el = MagicMock()
            el.is_enabled.return_value = True
            el.is_visible.return_value = False
            el.get_attribute.side_effect = lambda a: 'file' if a == 'type' else ('UploadFile(this)' if a == 'onchange' else '')
            el.evaluate.side_effect = lambda expr: 'input' if 'tagName' in expr else False
            loc = MagicMock()
            loc.count.return_value = 1
            loc.nth.return_value = el
            mock_frame.locator.return_value = loc

            dialog_hooks = {}
            mock_page = MagicMock()
            mock_page.url = 'https://student.nielit.gov.in/'
            mock_page.frames = [mock_frame]
            mock_page.on.side_effect = lambda ev, fn: dialog_hooks.setdefault(ev, fn)

            def trigger_alert(*args, **kwargs):
                fake_dialog = MagicMock()
                fake_dialog.message = 'Invalid image found.Facial features not clearly visible.'
                dialog_hooks['dialog'](fake_dialog)

            el.set_input_files.side_effect = trigger_alert
            c, pend = fill_fields(
                mock_page, {}, {'photo': p}, {'photo': {'selector': '#ImgUpload', 'type': 'file'}}
            )
            self.assertEqual(c, [])
            self.assertEqual(len(pend), 1)
            self.assertIn('Facial features not clearly visible', pend[0])

    @patch('registration.documents.urllib.request.build_opener')
    def test_zero_manual_upload_drive_validation_and_detail_preview(self, mock_opener):
        png_stream = BytesIO()
        Image.new('RGBA', (240, 240), (40, 90, 160, 255)).save(png_stream, format='PNG')
        png_bytes = png_stream.getvalue()

        def make_resp(*args, **kwargs):
            r = MagicMock()
            r.status = 200
            r.headers = {'Content-Type': 'image/png'}
            r.read.return_value = png_bytes
            r.__enter__.return_value = r
            return r

        mock_opener.return_value.open.side_effect = make_resp

        with TemporaryDirectory() as tmp:
            with override_settings(MEDIA_ROOT=tmp):
                data = dict(self.valid_data)
                data['photo'] = 'https://drive.google.com/open?id=1ZeroManualPhoto1'
                data['signature'] = 'https://drive.google.com/file/d/1ZeroManualSign1/view'
                data['thumb'] = 'https://drive.google.com/uc?id=1ZeroManualThumb1'
                applicant = self._create_applicant(data=data, attach_docs=False, status='Review')

                # Candidate with valid Drive URLs passes validation even before manual upload
                self.assertEqual(applicant.issues, [])
                self.assertEqual(applicant.status, 'Ready')

                # Opening detail page auto-syncs Drive URLs into Document records and renders previews
                res = self.client.get(reverse('detail', args=[applicant.pk]))
                self.assertEqual(res.status_code, 200)
                self.assertContains(res, 'Auto-fetched from Drive')
                self.assertContains(res, 'Re-Sync from Drive')
                self.assertContains(res, 'Manual Override (only if Drive link fails)')
                applicant.refresh_from_db()
                self.assertEqual(set(applicant.documents.values_list('kind', flat=True)), {'photo', 'signature', 'thumb'})
                for doc in applicant.documents.all():
                    with Image.open(doc.file.path) as im:
                        self.assertEqual(im.format, 'JPEG')

    @patch('registration.documents.urllib.request.build_opener')
    def test_drive_sync_cache_and_url_change_invalidation(self, mock_opener):
        jpg_stream = BytesIO()
        Image.new('RGB', (200, 200), (100, 120, 140)).save(jpg_stream, format='JPEG')
        jpg_bytes = jpg_stream.getvalue()

        def make_resp(*args, **kwargs):
            r = MagicMock()
            r.status = 200
            r.headers = {'Content-Type': 'image/jpeg'}
            r.read.return_value = jpg_bytes
            r.__enter__.return_value = r
            return r

        mock_opener.return_value.open.side_effect = make_resp

        with TemporaryDirectory() as tmp:
            with override_settings(MEDIA_ROOT=tmp):
                data = dict(self.valid_data)
                data['photo'] = 'https://drive.google.com/open?id=1CachePhotoABCDE'
                data['signature'] = 'https://drive.google.com/open?id=1CacheSignABCDE1'
                data['thumb'] = 'https://drive.google.com/open?id=1CacheThumbABCDE'
                applicant = self._create_applicant(data=data, attach_docs=False, status='Ready')

                res1 = sync_candidate_drive_documents(applicant)
                self.assertEqual(set(res1['synced']), {'photo', 'signature', 'thumb'})
                self.assertEqual(mock_opener.return_value.open.call_count, 3)

                # Unchanged Drive URLs -> 0 additional HTTP requests
                res2 = sync_candidate_drive_documents(applicant)
                self.assertEqual(set(res2['cached']), {'photo', 'signature', 'thumb'})
                self.assertEqual(res2['synced'], [])
                self.assertEqual(mock_opener.return_value.open.call_count, 3)

                # Change Signature URL -> only signature re-downloads (4th call total)
                applicant.data['signature'] = 'https://drive.google.com/open?id=1NewSignFileId99'
                applicant.save()
                res3 = sync_candidate_drive_documents(applicant)
                self.assertEqual(res3['synced'], ['signature'])
                self.assertEqual(set(res3['cached']), {'photo', 'thumb'})
                self.assertEqual(mock_opener.return_value.open.call_count, 4)

    @patch('registration.documents.urllib.request.build_opener')
    def test_restricted_thumb_drive_link_error_reporting(self, mock_opener):
        jpg_stream = BytesIO()
        Image.new('RGB', (132, 170), 'white').save(jpg_stream, format='JPEG')
        jpg_bytes = jpg_stream.getvalue()

        def make_resp(req, *args, **kwargs):
            r = MagicMock()
            r.status = 200
            if '1ThumbDeniedId' in req.full_url:
                r.headers = {'Content-Type': 'text/html; charset=utf-8'}
                r.read.return_value = b'<html><body>Access denied</body></html>'
            else:
                r.headers = {'Content-Type': 'image/jpeg'}
                r.read.return_value = jpg_bytes
            r.__enter__.return_value = r
            return r

        mock_opener.return_value.open.side_effect = make_resp

        with TemporaryDirectory() as tmp:
            with override_settings(MEDIA_ROOT=tmp):
                data = dict(self.valid_data)
                data['photo'] = 'https://drive.google.com/open?id=1GoodPhotoId123'
                data['signature'] = 'https://drive.google.com/open?id=1GoodSignId1234'
                data['thumb'] = 'https://drive.google.com/open?id=1ThumbDeniedId12'
                applicant = self._create_applicant(data=data, attach_docs=False, status='Ready')

                res = sync_candidate_drive_documents(applicant)
                self.assertIn('thumb', res['errors'])
                self.assertIn('Thumb Drive link is restricted', res['errors']['thumb'])
                self.assertIn('photo', res['files'])
                self.assertIn('signature', res['files'])

                applicant.refresh_from_db()
                issues = validate(applicant.data, applicant.documents.values_list('kind', flat=True))
                self.assertTrue(any('Thumb Drive link is restricted' in i for i in issues))

    @patch('registration.documents.urllib.request.build_opener')
    def test_import_batch_auto_syncs_drive_documents(self, mock_opener):
        from django.core.files.base import ContentFile
        from .importer import import_batch

        png_stream = BytesIO()
        Image.new('RGB', (180, 180), (60, 80, 100)).save(png_stream, format='PNG')
        png_bytes = png_stream.getvalue()

        def make_resp(*args, **kwargs):
            r = MagicMock()
            r.status = 200
            r.headers = {'Content-Type': 'image/png'}
            r.read.return_value = png_bytes
            r.__enter__.return_value = r
            return r

        mock_opener.return_value.open.side_effect = make_resp

        wb = Workbook()
        ws = wb.active
        ws.title = 'Applicants'
        ws.append([
            'Applicant Full Name', "Father's Name", "Mother's Name", 'Gender', 'Date of Birth',
            'Category', 'Religion', 'Applicant Mobile Number', 'Parent Mobile Number',
            'Email Id', 'Complete Address', 'State', 'District', 'Pincode',
            'Applicant Aadhar Card Number', 'Applicant Apaar  ID(ABC ID)',
            'Applying Qualification', 'Name of Educational Institution', 'Name of the program opting',
            'Passport Size Photo', 'Signature', 'Left Thumb impression',
        ])
        ws.append([
            'Drive Imported Student', 'Father Name', 'Mother Name', 'Female', '2004-05-10',
            'General', 'Hinduism', '9876543210', '9876543211',
            'drive@example.com', 'House 12 Main Road', 'Andhra Pradesh', 'Kakinada', '533437',
            '234567890123', '123456789012',
            '12th or equivalent', 'Pragati University', 'AIDA',
            'https://drive.google.com/open?id=1ImportPhotoABC1',
            'https://drive.google.com/open?id=1ImportSignABC12',
            'https://drive.google.com/open?id=1ImportThumbABC1',
        ])
        stream = BytesIO()
        wb.save(stream)

        with TemporaryDirectory() as tmp, override_settings(MEDIA_ROOT=tmp):
            batch = ImportBatch.objects.create(
                filename='drive_import.xlsx',
                workbook=ContentFile(stream.getvalue(), name='drive_import.xlsx'),
            )
            report = import_batch(batch, 'Applicants')
            self.assertEqual(report['imported'], 1)
            self.assertEqual(report['ready'], 1)
            imported = Applicant.objects.get(batch=batch)
            self.assertEqual(imported.status, 'Ready')
            self.assertEqual(set(imported.documents.values_list('kind', flat=True)), {'photo', 'signature', 'thumb'})

    def test_cascading_modal_dismissal_flow(self):
        events = []
        centre_options = ['--Select One--']
        modal_state = {'visible': False}

        mock_frame = MagicMock()
        mock_frame.url = 'https://student.nielit.gov.in/CAND/NielitRegistration.aspx'

        state_el = MagicMock()
        state_el.is_enabled.return_value = True
        state_el.is_visible.return_value = True
        state_el.get_attribute.side_effect = lambda a: "__doPostBack('DdlAccState','')" if a == 'onchange' else ''
        state_el.evaluate.side_effect = lambda expr: 'select' if 'tagName' in expr else '--Select One--'
        state_opts = MagicMock()
        state_opts.all_text_contents.return_value = ['--Select One--', 'Tamil Nadu']
        state_el.locator.return_value = state_opts

        centre_el = MagicMock()
        centre_el.is_enabled.return_value = True
        centre_el.is_visible.return_value = True
        centre_el.get_attribute.side_effect = lambda a: "__doPostBack('DdlAccCentre','')" if a == 'onchange' else ''
        centre_el.evaluate.side_effect = lambda expr: 'select' if 'tagName' in expr else '--Select One--'
        centre_opts = MagicMock()
        centre_opts.all_text_contents.side_effect = lambda: list(centre_options)
        centre_el.locator.return_value = centre_opts

        def show_modal(*args, **kwargs):
            modal_state['visible'] = True
            events.append('select_centre')

        centre_el.select_option.side_effect = show_modal

        def populate_centre(*args, **kwargs):
            centre_options.append('IT/2026/00141-9 - NIELIT CHENNAI, CHENNAI')
            events.append('wait_dependent')

        mock_frame.wait_for_function.side_effect = populate_centre

        modal_loc = MagicMock()
        modal_loc.count.side_effect = lambda: 1 if modal_state['visible'] else 0
        modal_loc.first = modal_loc

        close_btn = MagicMock()
        close_btn.is_visible.side_effect = lambda: modal_state['visible']
        close_btn.get_attribute.side_effect = lambda a: 'submit' if a == 'type' else "WebForm_DoPostBackWithOptions('CancleBtn')"

        def click_close(*args, **kwargs):
            modal_state['visible'] = False
            events.append('close_modal')

        close_btn.click.side_effect = click_close
        close_loc = MagicMock()
        close_loc.count.side_effect = lambda: 1 if modal_state['visible'] else 0
        close_loc.first = close_btn

        name_el = MagicMock()
        name_el.is_enabled.return_value = True
        name_el.is_visible.return_value = True
        name_el.is_editable.return_value = True
        name_el.get_attribute.side_effect = lambda a: 'text' if a == 'type' else ('60' if a == 'maxlength' else '')
        name_el.evaluate.return_value = 'input'
        name_el.input_value.side_effect = ['', 'SAMPLE']
        name_el.fill.side_effect = lambda *a, **kw: events.append('fill_name')

        def loc_factory(sel):
            m = MagicMock()
            if sel == '#DdlAccState':
                m.count.return_value = 1
                m.nth.return_value = state_el
                return m
            if sel == '#DdlAccCentre':
                m.count.return_value = 1
                m.nth.return_value = centre_el
                return m
            if sel == '#txtAppName':
                m.count.return_value = 1
                m.nth.return_value = name_el
                return m
            if 'PopUpPanel' in sel or 'already enrolled' in sel:
                return modal_loc
            if sel == '#CancleBtn':
                return close_loc
            m.count.return_value = 0
            return m

        mock_frame.locator.side_effect = loc_factory
        mock_page = MagicMock()
        mock_page.url = 'https://student.nielit.gov.in/'
        mock_page.frames = [mock_frame]

        mapping = {
            'centre_state': {'selector': '#DdlAccState', 'wait_for_dependent': '#DdlAccCentre'},
            'centre': {'selector': '#DdlAccCentre', 'dismiss_modal': True},
            'name': {'selector': '#txtAppName'},
        }
        c, pend = fill_fields(
            mock_page,
            {'centre_state': 'Tamil Nadu', 'centre': 'IT/2026/00141-9', 'name': 'SAMPLE'},
            {},
            mapping,
        )
        self.assertEqual(c, ['centre_state', 'centre', 'name'])
        self.assertEqual(pend, [])
        self.assertFalse(modal_state['visible'])
        self.assertEqual(events, ['wait_dependent', 'select_centre', 'close_modal', 'fill_name'])
        modal_loc.wait_for.assert_any_call(state='hidden', timeout=5000)

    @patch('registration.documents.urllib.request.build_opener')
    def test_short_portal_filenames_strictly_under_13_chars(self, mock_opener):
        png_stream = BytesIO()
        Image.new('RGB', (180, 180), (10, 50, 90)).save(png_stream, format='PNG')
        png_bytes = png_stream.getvalue()

        def make_resp(*args, **kwargs):
            r = MagicMock()
            r.status = 200
            r.headers = {'Content-Type': 'image/png'}
            r.read.return_value = png_bytes
            r.__enter__.return_value = r
            return r

        mock_opener.return_value.open.side_effect = make_resp

        with TemporaryDirectory() as tmp:
            with override_settings(MEDIA_ROOT=tmp):
                # 1. Manually uploaded files with very long filenames (> 13 chars)
                manual_applicant = self._create_applicant(attach_docs=False, status='Ready')
                long_names = {
                    'photo': 'very_long_passport_photo_filename_2026.jpg',
                    'signature': 'my_very_long_signature_document_final.png',
                    'thumb': 'left_thumb_impression_very_long_scan_name.jpg',
                }
                for kind, long_name in long_names.items():
                    Document.objects.create(
                        applicant=manual_applicant,
                        kind=kind,
                        file=ContentFile(b'dummy-bytes', name=long_name),
                    )
                manual_resolved = prepare_portal_images(manual_applicant)
                self.assertEqual(set(manual_resolved.keys()), {'photo', 'signature', 'thumb'})
                for kind, path_str in manual_resolved.items():
                    base = Path(path_str).name
                    self.assertLess(len(base), 13)
                    self.assertEqual(base, SHORT_PORTAL_FILENAMES[kind])
                    self.assertIn(f'c_{manual_applicant.pk}', path_str)

                # 2. Drive-synced files also enforce < 13 char filenames
                drive_data = dict(self.valid_data)
                drive_data['aadhaar'] = '345678901234'
                drive_data['photo'] = 'https://drive.google.com/open?id=1ShortNamePhoto1'
                drive_data['signature'] = 'https://drive.google.com/open?id=1ShortNameSign12'
                drive_data['thumb'] = 'https://drive.google.com/open?id=1ShortNameThumb1'
                drive_applicant = self._create_applicant(data=drive_data, attach_docs=False, status='Ready')
                drive_resolved = prepare_portal_images(drive_applicant)
                for kind, path_str in drive_resolved.items():
                    base = Path(path_str).name
                    self.assertLess(len(base), 13)
                    self.assertEqual(base, SHORT_PORTAL_FILENAMES[kind])
                    self.assertIn(f'c_{drive_applicant.pk}', path_str)

    def test_static_url_dom_prerequisite_flow(self):
        # URL stays static across all DOM transitions
        stage = {'step': 'home'}
        prereqs = {
            'apply_online_selectors': ["input[value='Apply Online']"],
            'declaration_checkbox_selectors': ['#chk1'],
            'agree_button_selectors': ['#btnSave'],
            'course_selectors': ['#DDLRegForCourse'],
            'course_text': 'AI Development Associate',
            'proceed_button_selectors': ['#btnProceed'],
            'form_anchor_selector': '#DdlAccState',
        }

        apply_el = MagicMock()
        apply_el.is_visible.side_effect = lambda: stage['step'] == 'home'
        apply_el.click.side_effect = lambda **kw: stage.__setitem__('step', 'declaration')

        chk_el = MagicMock()
        chk_el.is_visible.side_effect = lambda: stage['step'] == 'declaration'
        chk_el.is_checked.return_value = False

        agree_el = MagicMock()
        agree_el.is_visible.side_effect = lambda: stage['step'] == 'declaration'
        agree_el.is_enabled.return_value = True
        agree_el.click.side_effect = lambda **kw: stage.__setitem__('step', 'course')

        course_el = MagicMock()
        course_el.is_visible.side_effect = lambda: stage['step'] == 'course'
        course_el.evaluate.return_value = 'select'
        course_opts = MagicMock()
        course_opts.all_text_contents.return_value = ['--Select--', 'AI Development Associate']
        course_el.locator.return_value = course_opts

        proceed_el = MagicMock()
        proceed_el.is_visible.side_effect = lambda: stage['step'] == 'course'
        proceed_el.click.side_effect = lambda **kw: stage.__setitem__('step', 'form')

        anchor_el = MagicMock()
        anchor_el.is_visible.side_effect = lambda: stage['step'] == 'form'
        anchor_el.evaluate.side_effect = lambda expr: 'select' if 'tagName' in expr else '--Select One--'

        def make_loc(el):
            loc = MagicMock()
            loc.count.side_effect = lambda: 1 if el.is_visible() else 0
            loc.nth.return_value = el
            loc.first = el
            return loc

        mapping_els = {
            "input[value='Apply Online']": apply_el,
            '#chk1': chk_el,
            '#btnSave': agree_el,
            '#DDLRegForCourse': course_el,
            '#btnProceed': proceed_el,
            '#DdlAccState': anchor_el,
        }
        mock_frame = MagicMock()
        mock_frame.url = 'https://student.nielit.gov.in/'
        empty = MagicMock()
        empty.count.return_value = 0
        mock_frame.locator.side_effect = lambda sel: make_loc(mapping_els[sel]) if sel in mapping_els else empty

        mock_page = MagicMock()
        mock_page.url = 'https://student.nielit.gov.in/'
        mock_page.main_frame = mock_frame
        mock_page.frames = [mock_frame]

        state, err = _run_static_url_prerequisites(mock_page, 'https://student.nielit.gov.in/', prereqs, timeout_ms=5000)
        self.assertEqual(state, 'READY_ON_FORM')
        self.assertEqual(err, '')
        self.assertEqual(stage['step'], 'form')
        apply_el.click.assert_called_once()
        chk_el.check.assert_called_once()
        agree_el.click.assert_called_once()
        course_el.select_option.assert_called_once_with(label='AI Development Associate', timeout=3000)
        proceed_el.click.assert_called_once()
        mock_page.wait_for_url.assert_not_called()

    def test_already_on_blank_form_skips_prerequisites(self):
        anchor_el = MagicMock()
        anchor_el.is_visible.return_value = True
        anchor_el.evaluate.side_effect = lambda expr: 'select' if 'tagName' in expr else '--Select One--'

        name_el = MagicMock()
        name_el.is_visible.return_value = True
        name_el.input_value.return_value = ''

        apply_el = MagicMock()
        apply_el.is_visible.return_value = True

        def loc_factory(sel):
            m = MagicMock()
            if sel == '#DdlAccState':
                m.count.return_value = 1
                m.nth.return_value = anchor_el
                m.first = anchor_el
            elif sel == '#txtAppName':
                m.count.return_value = 1
                m.first = name_el
            else:
                m.count.return_value = 0
            return m

        mock_frame = MagicMock()
        mock_frame.url = 'https://student.nielit.gov.in/'
        mock_frame.locator.side_effect = loc_factory
        mock_page = MagicMock()
        mock_page.url = 'https://student.nielit.gov.in/'
        mock_page.main_frame = mock_frame
        mock_page.frames = [mock_frame]

        state, err = _run_static_url_prerequisites(
            mock_page,
            'https://student.nielit.gov.in/',
            {'form_anchor_selector': '#DdlAccState'},
        )
        self.assertEqual(state, 'READY_ON_FORM')
        self.assertEqual(err, '')
        mock_page.goto.assert_not_called()
        apply_el.click.assert_not_called()

    @patch('registration.automation_session._run_static_url_prerequisites', return_value=('READY_ON_FORM', ''))
    @patch('registration.automation_session.fill_fields')
    @patch('registration.automation_session.sync_playwright')
    def test_single_browser_reuse_across_candidates(self, mock_playwright, mock_fill, mock_prereq):
        mock_p = MagicMock()
        mock_browser = MagicMock()
        mock_context = MagicMock()
        mock_page = MagicMock()
        mock_page.url = 'https://student.nielit.gov.in/'
        mock_page.frames = []
        mock_browser.is_connected.return_value = True
        mock_context.pages = [mock_page]
        mock_context.new_page.return_value = mock_page
        mock_browser.new_context.return_value = mock_context
        mock_p.chromium.launch.return_value = mock_browser
        mock_playwright.return_value.__enter__.return_value = mock_p

        seen_filled_sets = []

        def fake_fill(page, data, files, mapping, uploaded_files=None, filled_fields=None, force=False):
            seen_filled_sets.append((data['name'], set(filled_fields)))
            filled_fields.add('name')
            return (['name'], [])

        mock_fill.side_effect = fake_fill

        worker = PersistentPortalWorker()
        try:
            res1 = worker.submit_command(
                'PREPARE_AND_FILL', 101, {'name': 'CANDIDATE ONE'}, {}, {'name': {}},
                'https://student.nielit.gov.in/', prerequisites={}, screen_width=1920, screen_height=1080,
            )
            self.assertEqual(res1['status'], 'Filled')

            res2 = worker.submit_command(
                'PREPARE_AND_FILL', 102, {'name': 'CANDIDATE TWO'}, {}, {'name': {}},
                'https://student.nielit.gov.in/', prerequisites={}, screen_width=1920, screen_height=1080,
            )
            self.assertEqual(res2['status'], 'Filled')

            # Chromium must launch ONLY ONCE across multiple candidates
            mock_p.chromium.launch.assert_called_once()
            # Candidate 2 starts with a fresh empty filled_fields set (no leak from Candidate 1)
            self.assertEqual(seen_filled_sets[0], ('CANDIDATE ONE', set()))
            self.assertEqual(seen_filled_sets[1], ('CANDIDATE TWO', set()))
            self.assertEqual(worker.get_snapshot()['current_candidate_id'], 102)
        finally:
            worker.stop()

    @patch('registration.views.threading.Thread')
    @patch('registration.views.automate_single_candidate')
    @patch('registration.views.portal_worker')
    def test_missing_data_pause_and_save_fill_resume(self, mock_worker, mock_automate, mock_thread):
        def run_sync(*args, **kwargs):
            target = kwargs.get('target') or args[0]
            t_args = kwargs.get('args', ())
            t_obj = MagicMock()
            t_obj.start.side_effect = lambda: target(*t_args)
            return t_obj

        mock_thread.side_effect = run_sync
        mock_worker.get_snapshot.return_value = {
            'browser_open': True,
            'current_candidate_id': 1,
            'form_state': 'FILLED',
            'is_filling': False,
            'filled_fields': ['name'],
            'last_error': '',
            'last_summary': {},
        }

        with TemporaryDirectory() as tmp:
            with override_settings(MEDIA_ROOT=tmp):
                incomplete_data = dict(self.valid_data)
                incomplete_data['mother'] = ''
                applicant = self._create_applicant(data=incomplete_data, attach_docs=True, status='Review')

                # 1. Opening detail page keeps shared browser status visible and highlights missing mother field
                page_res = self.client.get(reverse('detail', args=[applicant.pk]))
                self.assertEqual(page_res.status_code, 200)
                self.assertContains(page_res, 'Browser Ready (Shared Session)')
                self.assertContains(page_res, 'field-missing')

                # 2. Attempting fill-now while mother is missing must reject (400) and NOT launch/close browser
                blocked = self.client.post(
                    reverse('save_and_fill_portal', args=[applicant.pk]),
                    {'verified_checkbox': 'on'},
                    HTTP_ACCEPT='application/json',
                )
                self.assertEqual(blocked.status_code, 400)
                self.assertIn('mother', blocked.json()['error'].lower())
                mock_automate.assert_not_called()
                mock_worker.stop.assert_not_called()

                # 3. Operator supplies missing mother inline + clicks Save & Fill Portal Form Now
                def fake_automate(cid, **kwargs):
                    Applicant.objects.filter(pk=cid).update(status='Filled')
                    return {'status': 'Filled'}

                mock_automate.side_effect = fake_automate
                resumed = self.client.post(
                    reverse('save_and_fill_portal', args=[applicant.pk]),
                    {'verified_checkbox': 'on', 'mother': 'Updated Mother Name'},
                    HTTP_ACCEPT='application/json',
                )
                self.assertEqual(resumed.status_code, 200)
                self.assertTrue(resumed.json()['ok'])
                mock_automate.assert_called_once()
                applicant.refresh_from_db()
                self.assertEqual(applicant.data['mother'], 'Updated Mother Name')
                self.assertEqual(applicant.status, 'Filled')


class PortalAsyncSafetyTests(TransactionTestCase):
    def _create_ready_applicant(self):
        batch = ImportBatch.objects.create(filename='async.xlsx', sheet='Sheet1')
        data = normalize(
            {
                'name': 'Async Applicant',
                'father': 'Async Father',
                'mother': 'Async Mother',
                'gender': 'Male',
                'dob': '2003-08-15',
                'category': 'General',
                'religion': 'Hindu',
                'mobile': '9876500001',
                'guardian_mobile': '9876500002',
                'email': 'async@example.com',
                'address': 'Flat 42 Lake View Road Sector Two',
                'state': 'Andhra Pradesh',
                'district': 'East Godavari',
                'pincode': '533437',
                'aadhaar': '987654321098',
                'apaar': '987654321012',
                'qualification': 'B.Tech',
                'college': 'Pragati University',
                'course': 'AIDA',
                **DEFAULTS,
            }
        )
        applicant = Applicant.objects.create(
            batch=batch,
            source_sheet='Sheet1',
            source_row=2,
            identity=identity(data),
            name=data['name'],
            college=data['college'],
            data=data,
            issues=[],
            status='Ready',
        )
        for kind in ('photo', 'signature', 'thumb'):
            Document.objects.create(
                applicant=applicant,
                kind=kind,
                file=ContentFile(b'test-doc-bytes', name=f'{kind}.jpg'),
            )
        return applicant

    @patch('registration.management.commands.portal.fill_fields')
    @patch('registration.management.commands.portal.sync_playwright')
    def test_automate_inside_active_asyncio_loop_succeeds(self, mock_playwright, mock_fill):
        mock_p = MagicMock()
        mock_browser = MagicMock()
        mock_context = MagicMock()
        mock_page = MagicMock()
        mock_page.url = 'https://student.nielit.gov.in/'
        mock_browser.new_context.return_value = mock_context
        mock_context.new_page.return_value = mock_page
        mock_p.chromium.launch.return_value = mock_browser
        mock_playwright.return_value.__enter__.return_value = mock_p
        mock_fill.return_value = (['name', 'photo'], [])

        with TemporaryDirectory() as tmp:
            with override_settings(MEDIA_ROOT=tmp):
                applicant = self._create_ready_applicant()

                async def invoke_in_loop():
                    return automate_single_candidate(
                        applicant.pk,
                        interactive=False,
                        screen_width=1920,
                        screen_height=1080,
                        wait_until_closed=False,
                    )

                result = asyncio.run(invoke_in_loop())

                self.assertEqual(result['status'], 'Filled')
                mock_fill.assert_called_once()
                _, passed_data, passed_files, _ = mock_fill.call_args.args
                self.assertEqual(passed_data['name'], 'Async Applicant')
                self.assertEqual(passed_data['address1'], 'Flat 42 Lake View Road Sector')
                self.assertEqual(set(passed_files.keys()), {'photo', 'signature', 'thumb'})
                for path in passed_files.values():
                    self.assertTrue(path.startswith(tmp))

                applicant.refresh_from_db()
                self.assertEqual(applicant.status, 'Filled')
                self.assertTrue(Activity.objects.filter(applicant=applicant, event='Portal fill attempted').exists())

    @patch('registration.management.commands.portal.sync_playwright')
    def test_automate_inside_active_asyncio_loop_failure_records_failed(self, mock_playwright):
        from playwright.sync_api import Error as BrowserError

        mock_p = MagicMock()
        mock_p.chromium.launch.side_effect = BrowserError('Simulated browser launch failure')
        mock_playwright.return_value.__enter__.return_value = mock_p

        with TemporaryDirectory() as tmp:
            with override_settings(MEDIA_ROOT=tmp):
                applicant = self._create_ready_applicant()

                async def invoke_in_loop():
                    return automate_single_candidate(
                        applicant.pk,
                        interactive=False,
                        wait_until_closed=False,
                    )

                result = asyncio.run(invoke_in_loop())
                self.assertEqual(result['status'], 'Failed')
                self.assertIn('Simulated browser launch failure', result['error'])

                applicant.refresh_from_db()
                self.assertEqual(applicant.status, 'Failed')
                failure = Activity.objects.filter(applicant=applicant, event='Portal automation failed').first()
                self.assertIsNotNone(failure)
                self.assertIn('Simulated browser launch failure', failure.detail)

    @patch('registration.documents.urllib.request.build_opener')
    @patch('registration.management.commands.portal.fill_fields')
    @patch('registration.management.commands.portal.sync_playwright')
    def test_drive_prepare_plus_automate_async_orm_isolation(
        self, mock_playwright, mock_fill, mock_opener
    ):
        jpg_stream = BytesIO()
        Image.new('RGB', (132, 170), (200, 100, 50)).save(jpg_stream, format='JPEG')
        jpg_bytes = jpg_stream.getvalue()

        def make_resp(*args, **kwargs):
            r = MagicMock()
            r.status = 200
            r.headers = {'Content-Type': 'image/jpeg'}
            r.read.return_value = jpg_bytes
            r.__enter__.return_value = r
            return r

        mock_opener.return_value.open.side_effect = make_resp

        mock_p = MagicMock()
        mock_browser = MagicMock()
        mock_context = MagicMock()
        mock_page = MagicMock()
        mock_page.url = 'https://student.nielit.gov.in/'
        mock_browser.new_context.return_value = mock_context
        mock_context.new_page.return_value = mock_page
        mock_p.chromium.launch.return_value = mock_browser
        mock_playwright.return_value.__enter__.return_value = mock_p
        mock_fill.return_value = (['photo', 'signature', 'thumb'], [])

        with TemporaryDirectory() as tmp:
            with override_settings(MEDIA_ROOT=tmp):
                applicant = self._create_ready_applicant()
                # Force fallback to Google Drive URLs while keeping Document kinds attached for validation.
                applicant.documents.update(file='documents/not-on-disk.jpg')
                applicant.data['photo'] = 'https://drive.google.com/open?id=1AsyncPhotoABCDEF'
                applicant.data['signature'] = 'https://drive.google.com/open?id=1AsyncSignABCDEF'
                applicant.data['thumb'] = 'https://drive.google.com/open?id=1AsyncThumbABCDEF'
                applicant.save()

                prepared = prepare_portal_images(applicant)

                async def run_playwright_part():
                    return automate_single_candidate(
                        applicant.pk,
                        interactive=False,
                        wait_until_closed=False,
                        preloaded_files=prepared,
                    )

                result = asyncio.run(run_playwright_part())
                self.assertEqual(result['status'], 'Filled')
                _, _, passed_files, _ = mock_fill.call_args.args
                self.assertEqual(set(passed_files.keys()), {'photo', 'signature', 'thumb'})
                for kind, path in passed_files.items():
                    self.assertTrue(path.startswith(tmp))

    @patch('registration.automation_session._run_static_url_prerequisites', return_value=('READY_ON_FORM', ''))
    @patch('registration.automation_session.fill_fields', return_value=(['name'], []))
    @patch('registration.automation_session.sync_playwright')
    def test_persistent_worker_async_orm_isolation(self, mock_playwright, mock_fill, mock_prereq):
        mock_p = MagicMock()
        mock_browser = MagicMock()
        mock_context = MagicMock()
        mock_page = MagicMock()
        mock_page.url = 'https://student.nielit.gov.in/'
        mock_page.frames = []
        mock_browser.is_connected.return_value = True
        mock_context.pages = [mock_page]
        mock_context.new_page.return_value = mock_page
        mock_browser.new_context.return_value = mock_context
        mock_p.chromium.launch.return_value = mock_browser
        mock_playwright.return_value.__enter__.return_value = mock_p

        with TemporaryDirectory() as tmp:
            with override_settings(MEDIA_ROOT=tmp):
                applicant = self._create_ready_applicant()
                with patch('registration.automation_session.portal_worker', PersistentPortalWorker()) as test_worker:
                    try:
                        async def run_in_loop():
                            return automate_single_candidate(
                                applicant.pk,
                                interactive=False,
                                wait_until_closed=False,
                                use_shared_session=True,
                            )

                        res = asyncio.run(run_in_loop())
                        self.assertEqual(res['status'], 'Filled')
                        applicant.refresh_from_db()
                        self.assertEqual(applicant.status, 'Filled')
                    finally:
                        test_worker.stop()


class GuardianOptionalAndSameAddressTests(TestCase):
    def _base_valid_fields(self):
        return {
            'name': 'Test Candidate',
            'father': 'Test Father',
            'mother': 'Test Mother',
            'gender': 'Female',
            'dob': '2003-08-15',
            'category': 'General',
            'religion': 'Hindu',
            'mobile': '9876500001',
            'email': 'candidate@example.com',
            'address': '12 Main Road, Surampalem',
            'state': 'Andhra Pradesh',
            'district': 'East Godavari',
            'pincode': '533437',
            'aadhaar': '987654321098',
            'apaar': '987654321012',
            'qualification': 'B.Tech',
            'college': 'Pragati University',
            'course': 'O Level',
            'photo': 'https://drive.google.com/open?id=1AbCdeFgHiJkLmNoPqRsTuVwXyZ123456',
            'signature': 'https://drive.google.com/open?id=2AbCdeFgHiJkLmNoPqRsTuVwXyZ123456',
            'thumb': 'https://drive.google.com/open?id=3AbCdeFgHiJkLmNoPqRsTuVwXyZ123456',
        }

    def test_guardian_mobile_optional_validation(self):
        blank_data = normalize({**self._base_valid_fields(), 'guardian_mobile': ''})
        self.assertEqual(validate(blank_data), [])

        none_data = normalize({**self._base_valid_fields(), 'guardian_mobile': None})
        self.assertEqual(validate(none_data), [])

        valid_data = normalize({**self._base_valid_fields(), 'guardian_mobile': '9876500002'})
        self.assertEqual(validate(valid_data), [])

        invalid_data = normalize({**self._base_valid_fields(), 'guardian_mobile': '12345'})
        self.assertEqual(validate(invalid_data), ['Invalid format: guardian_mobile'])

    def test_stale_guardian_mobile_issue_cleared_on_detail_get(self):
        from django.contrib.auth.models import User
        from django.core.files.base import ContentFile

        user = User.objects.create_user(username='staff_guard', password='pw', is_staff=True)
        self.client.force_login(user)
        batch = ImportBatch.objects.create(filename='stale.xlsx', sheet='Sheet1')
        data = normalize({**self._base_valid_fields(), 'guardian_mobile': ''})
        data['_drive_file_ids'] = {
            'photo': '1AbCdeFgHiJkLmNoPqRsTuVwXyZ123456',
            'signature': '2AbCdeFgHiJkLmNoPqRsTuVwXyZ123456',
            'thumb': '3AbCdeFgHiJkLmNoPqRsTuVwXyZ123456',
        }
        with TemporaryDirectory() as tmp:
            with override_settings(MEDIA_ROOT=tmp):
                applicant = Applicant.objects.create(
                    batch=batch,
                    source_sheet='Sheet1',
                    source_row=1,
                    identity='stale-guard-1',
                    name=data['name'],
                    college=data['college'],
                    admission='Yes',
                    data=data,
                    issues=['Missing: guardian mobile'],
                    status='Review',
                )
                for kind in ('photo', 'signature', 'thumb'):
                    doc = Document(applicant=applicant, kind=kind)
                    doc.file.save(f'{kind}.jpg', ContentFile(b'imgdata'))
                    doc.save()

                res = self.client.get(reverse('detail', args=[applicant.pk]))
                self.assertEqual(res.status_code, 200)
                self.assertNotContains(res, 'Missing: guardian mobile')
                applicant.refresh_from_db()
                self.assertEqual(applicant.issues, [])
                self.assertEqual(applicant.status, 'Ready')

    def test_same_as_permanent_address_checkbox_automation(self):
        from registration.management.commands.portal import fill_fields

        full_mapping = json.loads((settings.BASE_DIR / 'portal_mapping.json').read_text(encoding='utf-8'))['fields']
        sub_mapping = {
            'pincode': full_mapping['pincode'],
            'same_as_permanent_address': full_mapping['same_as_permanent_address'],
        }

        call_log = []
        checkbox_state = {'checked': False}

        pin_el = MagicMock()
        pin_el.is_editable.return_value = True
        pin_el.input_value.side_effect = ['', '533437', '533437']
        pin_el.get_attribute.side_effect = lambda attr: {
            'type': 'text',
            'maxlength': '6',
            'onchange': '',
        }.get(attr, '')

        def pin_eval(expr):
            if 'tagName' in expr:
                return 'input'
            if 'dispatchEvent' in expr:
                call_log.append(('pincode_events', expr))
            return None

        pin_el.evaluate.side_effect = pin_eval
        pin_el.fill.side_effect = lambda val, **kw: call_log.append(('pincode_fill', val))

        chk_el = MagicMock()
        chk_el.is_checked.side_effect = lambda: checkbox_state['checked']
        chk_el.get_attribute.side_effect = lambda attr: {
            'type': 'checkbox',
            'onclick': '',
            'onchange': '',
        }.get(attr, '')

        def chk_scroll(**kw):
            call_log.append(('chk_scroll', None))

        def chk_check(**kw):
            checkbox_state['checked'] = True
            call_log.append(('chk_check', True))

        def chk_uncheck(**kw):
            checkbox_state['checked'] = False
            call_log.append(('chk_uncheck', False))

        def chk_eval(expr):
            if 'tagName' in expr:
                return 'input'
            if 'dispatchEvent' in expr:
                call_log.append(('chk_events', expr))
            return None

        chk_el.scroll_into_view_if_needed.side_effect = chk_scroll
        chk_el.check.side_effect = chk_check
        chk_el.uncheck.side_effect = chk_uncheck
        chk_el.evaluate.side_effect = chk_eval

        frame = MagicMock()
        frame.url = 'https://student.nielit.gov.in/CAND/NielitRegistration.aspx'

        def frame_locator(sel):
            if sel == '#TxtPpincode':
                loc = MagicMock()
                loc.count.return_value = 1
                sub = MagicMock()
                sub.is_visible.return_value = True
                sub.is_enabled.return_value = True
                sub._el = pin_el
                loc.nth.return_value = sub
                pin_el.is_visible.return_value = True
                pin_el.is_enabled.return_value = True
                loc.nth.return_value = pin_el
                return loc
            if sel == '#chkSame':
                loc = MagicMock()
                loc.count.return_value = 1
                chk_el.is_visible.return_value = True
                chk_el.is_enabled.return_value = True
                loc.nth.return_value = chk_el
                return loc
            empty = MagicMock()
            empty.count.return_value = 0
            return empty

        frame.locator.side_effect = frame_locator
        page = MagicMock()
        page.url = 'https://student.nielit.gov.in/CAND/NielitRegistration.aspx'
        page.frames = [frame]

        filled_fields = set()
        completed, pending = fill_fields(
            page,
            {'pincode': '533437'},
            {},
            mapping=sub_mapping,
            filled_fields=filled_fields,
        )
        self.assertEqual(completed, ['pincode', 'same_as_permanent_address'])
        self.assertEqual(pending, [])
        self.assertTrue(checkbox_state['checked'])
        self.assertIn('same_as_permanent_address', filled_fields)

        # Ordering: pincode filled before same_as_permanent_address scrolled and checked
        event_names = [name for name, _ in call_log]
        self.assertLess(event_names.index('pincode_fill'), event_names.index('chk_scroll'))
        self.assertLess(event_names.index('chk_scroll'), event_names.index('chk_check'))
        self.assertTrue(any(name == 'chk_events' and 'change' in expr and 'input' in expr for name, expr in call_log))

        # Idempotent re-run must not uncheck or re-click #chkSame
        call_log.clear()
        completed2, pending2 = fill_fields(
            page,
            {'pincode': '533437'},
            {},
            mapping=sub_mapping,
            filled_fields=filled_fields,
        )
        self.assertEqual(completed2, ['pincode', 'same_as_permanent_address'])
        self.assertEqual(pending2, [])
        self.assertTrue(checkbox_state['checked'])
        self.assertEqual(chk_el.uncheck.call_count, 0)
        self.assertEqual(chk_el.check.call_count, 1)
        self.assertEqual(chk_el.click.call_count, 0)


class PerformanceOptimizationTests(TransactionTestCase):
    def test_batched_plain_text_fill_dispatches_events_and_preserves_cascades_and_files(self):
        from registration.management.commands.portal import fill_fields

        with TemporaryDirectory() as tmp:
            photo_path = Path(tmp) / 'photo.jpg'
            photo_path.write_bytes(b'\xff\xd8\xff\xe0photo')

            frame = MagicMock()
            frame.url = 'https://student.nielit.gov.in/CAND/NielitRegistration.aspx'

            centre_options = ['--Select One--']
            modal_visible = {'v': False}

            state_el = MagicMock()
            state_el.is_enabled.return_value = True
            state_el.is_visible.return_value = True
            state_el.get_attribute.side_effect = lambda a: "__doPostBack('DdlAccState','')" if a == 'onchange' else ''
            state_el.evaluate.side_effect = lambda expr: 'select' if 'tagName' in expr else '--Select One--'
            state_opts = MagicMock()
            state_opts.all_text_contents.return_value = ['--Select One--', 'Tamil Nadu']
            state_el.locator.return_value = state_opts

            centre_el = MagicMock()
            centre_el.is_enabled.return_value = True
            centre_el.is_visible.return_value = True
            centre_el.get_attribute.side_effect = lambda a: "__doPostBack('DdlAccCentre','')" if a == 'onchange' else ''
            centre_el.evaluate.side_effect = lambda expr: 'select' if 'tagName' in expr else '--Select One--'
            centre_opts = MagicMock()
            centre_opts.all_text_contents.side_effect = lambda: list(centre_options)
            centre_el.locator.return_value = centre_opts
            centre_el.select_option.side_effect = lambda **kw: modal_visible.__setitem__('v', True)

            frame.wait_for_function.side_effect = lambda *a, **kw: centre_options.append(
                'IT/2026/00141-9 - NIELIT CHENNAI, CHENNAI'
            )

            modal_loc = MagicMock()
            modal_loc.count.side_effect = lambda: 1 if modal_visible['v'] else 0
            modal_loc.first = modal_loc

            close_btn = MagicMock()
            close_btn.is_visible.side_effect = lambda: modal_visible['v']
            close_btn.get_attribute.return_value = 'submit'
            close_btn.click.side_effect = lambda **kw: modal_visible.__setitem__('v', False)
            close_loc = MagicMock()
            close_loc.count.side_effect = lambda: 1 if modal_visible['v'] else 0
            close_loc.first = close_btn

            file_el = MagicMock()
            file_el.is_enabled.return_value = True
            file_el.is_visible.return_value = False
            file_el.get_attribute.side_effect = lambda a: 'file' if a == 'type' else ''
            file_el.evaluate.side_effect = lambda expr: 'input' if 'tagName' in expr else False

            captcha_el = MagicMock()
            captcha_el.is_visible.return_value = True
            captcha_el.is_enabled.return_value = True

            def make_loc(el):
                m = MagicMock()
                m.count.return_value = 1
                m.nth.return_value = el
                m.first = el
                return m

            def loc_factory(sel):
                if sel == '#DdlAccState':
                    return make_loc(state_el)
                if sel == '#DdlAccCentre':
                    return make_loc(centre_el)
                if sel == '#ImgUpload':
                    return make_loc(file_el)
                if sel == '#txtcode':
                    return make_loc(captcha_el)
                if 'PopUpPanel' in sel or 'already enrolled' in sel:
                    return modal_loc
                if sel == '#CancleBtn':
                    return close_loc
                empty = MagicMock()
                empty.count.return_value = 0
                return empty

            frame.locator.side_effect = loc_factory

            batch_calls = []

            def fake_page_eval(js_code, items=None):
                batch_calls.append((js_code, list(items or [])))
                return {item['field']: 'filled' for item in (items or [])}

            page = MagicMock()
            page.url = 'https://student.nielit.gov.in/CAND/NielitRegistration.aspx'
            page.frames = [frame]
            page.locator.side_effect = loc_factory
            page.evaluate.side_effect = fake_page_eval

            mapping = {
                'centre_state': {'selector': '#DdlAccState', 'wait_for_dependent': '#DdlAccCentre'},
                'centre': {'selector': '#DdlAccCentre', 'dismiss_modal': True},
                'name': {'selector': '#txtAppName'},
                'father': {'selector': '#txtFatherName'},
                'mother': {'selector': '#txtMotherName'},
                'mobile': {'selector': '#txtCorMobileNo'},
                'email': {'selector': '#txtEmailId'},
                'address1': {'selector': '#TxtPerAddressLine1'},
                'pincode': {'selector': '#TxtPpincode'},
                'photo': {'selector': '#ImgUpload', 'type': 'file'},
            }
            data = {
                'centre_state': 'Tamil Nadu',
                'centre': 'IT/2026/00141-9',
                'name': 'ANJALI DEVI',
                'father': 'RAO FATHER',
                'mother': 'DEVI MOTHER',
                'mobile': '9876543210',
                'email': 'anjali@example.com',
                'address1': '12 Main Road',
                'pincode': '533437',
            }

            completed, pending = fill_fields(page, data, {'photo': str(photo_path)}, mapping=mapping)
            self.assertEqual(pending, [])
            self.assertEqual(
                completed,
                ['centre_state', 'centre', 'name', 'father', 'mother', 'mobile', 'email', 'address1', 'pincode', 'photo'],
            )
            # Single batched page.evaluate() call for all 7 plain-text fields
            self.assertEqual(len(batch_calls), 1)
            js_source, sent_items = batch_calls[0]
            self.assertEqual(
                [it['field'] for it in sent_items],
                ['name', 'father', 'mother', 'mobile', 'email', 'address1', 'pincode'],
            )
            self.assertIn("new Event('input', { bubbles: true })", js_source)
            self.assertIn("new Event('change', { bubbles: true })", js_source)
            self.assertIn("new Event('blur', { bubbles: true })", js_source)
            # Cascading selects & file input remain sequential and never rely on networkidle
            state_el.select_option.assert_called_once()
            centre_el.select_option.assert_called_once()
            file_el.set_input_files.assert_called_once_with(str(photo_path), timeout=3000)
            load_states = [call.args[0] for call in frame.wait_for_load_state.call_args_list]
            self.assertNotIn('networkidle', load_states)
            self.assertIn('domcontentloaded', load_states)
            file_el.wait_for.assert_called_with(state='attached', timeout=10000)
            # CAPTCHA scrolled into view and focused at completion
            captcha_el.scroll_into_view_if_needed.assert_called_once_with(timeout=2000)
            captcha_el.focus.assert_called_once_with(timeout=2000)

    @patch('registration.documents.urllib.request.build_opener')
    def test_background_drive_prewarm_does_not_block_detail_and_avoids_db_lock(self, mock_opener):
        import time
        from django.contrib.auth.models import User
        from .documents import is_portal_cache_warm, wait_for_drive_prewarm

        jpg_stream = BytesIO()
        Image.new('RGB', (200, 200), (40, 100, 160)).save(jpg_stream, format='JPEG')
        jpg_bytes = jpg_stream.getvalue()

        def slow_resp(*args, **kwargs):
            time.sleep(0.35)
            r = MagicMock()
            r.status = 200
            r.headers = {'Content-Type': 'image/jpeg'}
            r.read.return_value = jpg_bytes
            r.__enter__.return_value = r
            return r

        mock_opener.return_value.open.side_effect = slow_resp

        user = User.objects.create_user(username='prewarm_staff', password='pw', is_staff=True)
        self.client.force_login(user)
        batch = ImportBatch.objects.create(filename='prewarm.xlsx', sheet='Sheet1')
        data = normalize(
            {
                'name': 'Prewarm Candidate',
                'father': 'Prewarm Father',
                'mother': 'Prewarm Mother',
                'gender': 'Female',
                'dob': '2003-08-15',
                'category': 'General',
                'religion': 'Hindu',
                'mobile': '9876500001',
                'email': 'prewarm@example.com',
                'address': '12 Main Road',
                'state': 'Andhra Pradesh',
                'district': 'East Godavari',
                'pincode': '533437',
                'aadhaar': '987654321098',
                'apaar': '987654321012',
                'qualification': 'B.Tech',
                'college': 'Pragati University',
                'course': 'O Level',
                'photo': 'https://drive.google.com/open?id=1PrewarmPhotoId11',
                'signature': 'https://drive.google.com/open?id=2PrewarmSignId11',
                'thumb': 'https://drive.google.com/open?id=3PrewarmThumbId11',
            }
        )
        with TemporaryDirectory() as tmp:
            with override_settings(MEDIA_ROOT=tmp):
                applicant = Applicant.objects.create(
                    batch=batch,
                    source_sheet='Sheet1',
                    source_row=1,
                    identity='prewarm-id-1',
                    name=data['name'],
                    college=data['college'],
                    admission='Yes',
                    data=data,
                    issues=[],
                    status='Ready',
                )
                start = time.monotonic()
                res = self.client.get(reverse('detail', args=[applicant.pk]))
                elapsed = time.monotonic() - start
                self.assertEqual(res.status_code, 200)
                # Page must return immediately instead of waiting on 350ms+ Drive downloads
                self.assertLess(elapsed, 0.3)

                self.assertTrue(wait_for_drive_prewarm(applicant.pk, timeout=10))
                applicant.refresh_from_db()
                self.assertTrue(is_portal_cache_warm(applicant))
                self.assertEqual(applicant.documents.count(), 3)
                cache_dir = Path(tmp) / 'portal_cache' / f'c_{applicant.pk}'
                for fname in ('photo.jpg', 'sign.jpg', 'thumb.jpg'):
                    self.assertTrue((cache_dir / fname).is_file())
                    self.assertGreater((cache_dir / fname).stat().st_size, 0)

                # Subsequent GET hits warm cache and performs zero additional Drive calls
                calls_before = mock_opener.return_value.open.call_count
                res2 = self.client.get(reverse('detail', args=[applicant.pk]))
                self.assertEqual(res2.status_code, 200)
                self.assertContains(res2, 'Auto-fetched from Drive')
                self.assertEqual(mock_opener.return_value.open.call_count, calls_before)


class DeploymentReadinessTests(TestCase):
    def test_collectstatic_and_whitenoise_resolution(self):
        from django.contrib.staticfiles import finders

        self.assertIn('whitenoise.middleware.WhiteNoiseMiddleware', settings.MIDDLEWARE)
        sec_idx = settings.MIDDLEWARE.index('django.middleware.security.SecurityMiddleware')
        wn_idx = settings.MIDDLEWARE.index('whitenoise.middleware.WhiteNoiseMiddleware')
        self.assertEqual(wn_idx, sec_idx + 1)
        self.assertIsNotNone(finders.find('desk.css'))

        with TemporaryDirectory() as tmp:
            with override_settings(STATIC_ROOT=tmp):
                call_command('collectstatic', '--noinput', verbosity=0)
                self.assertTrue((Path(tmp) / 'desk.css').is_file())

    def test_screen_geometry_headless_linux_fallback(self):
        import builtins
        import os
        from registration.management.commands import portal as portal_mod

        real_import = builtins.__import__

        def blocked_tk(name, *args, **kwargs):
            if name == 'tkinter':
                raise ImportError('No tkinter in headless Linux')
            return real_import(name, *args, **kwargs)

        with patch.object(os, 'name', 'posix'):
            with patch('builtins.__import__', side_effect=blocked_tk):
                with patch.dict(os.environ, {}, clear=False):
                    os.environ.pop('PORTAL_SCREEN_WIDTH', None)
                    os.environ.pop('PORTAL_SCREEN_HEIGHT', None)
                    geom = portal_mod.get_screen_geometry()
                    self.assertEqual(geom['screen_width'], 1920)
                    self.assertEqual(geom['screen_height'], 1080)
                    self.assertEqual(geom['right'], {'x': 960, 'y': 0, 'width': 960, 'height': 1080})

                with patch.dict(os.environ, {'PORTAL_SCREEN_WIDTH': '1440', 'PORTAL_SCREEN_HEIGHT': '900'}):
                    geom_env = portal_mod.get_screen_geometry()
                    self.assertEqual(geom_env['right'], {'x': 720, 'y': 0, 'width': 720, 'height': 900})

    def test_resolve_portal_headless_display_modes(self):
        import os
        from registration.management.commands.portal import resolve_portal_headless

        with patch.dict(os.environ, {'PORTAL_DISPLAY_MODE': 'headless', 'PORTAL_HEADLESS': ''}):
            self.assertTrue(resolve_portal_headless())

        with patch.dict(os.environ, {'PORTAL_DISPLAY_MODE': 'headed', 'PORTAL_HEADLESS': 'true'}):
            self.assertTrue(resolve_portal_headless())

        with patch.object(os, 'name', 'posix'):
            env_no_display = {k: v for k, v in os.environ.items() if k not in ('DISPLAY', 'WAYLAND_DISPLAY')}
            env_no_display.update({'PORTAL_DISPLAY_MODE': 'headed', 'PORTAL_HEADLESS': 'false'})
            with patch.dict(os.environ, env_no_display, clear=True):
                self.assertTrue(resolve_portal_headless())

            with patch.dict(os.environ, {**env_no_display, 'DISPLAY': ':99'}, clear=True):
                self.assertFalse(resolve_portal_headless())

    @patch('registration.documents.urllib.request.build_opener')
    def test_media_and_portal_cache_auto_creation_on_fresh_dir(self, mock_opener):
        jpg_stream = BytesIO()
        Image.new('RGB', (180, 180), (50, 90, 130)).save(jpg_stream, format='JPEG')
        jpg_bytes = jpg_stream.getvalue()

        def make_resp(*args, **kwargs):
            r = MagicMock()
            r.status = 200
            r.headers = {'Content-Type': 'image/jpeg'}
            r.read.return_value = jpg_bytes
            r.__enter__.return_value = r
            return r

        mock_opener.return_value.open.side_effect = make_resp

        batch = ImportBatch.objects.create(filename='fresh.xlsx', sheet='Sheet1')
        data = normalize(
            {
                'name': 'Deploy Candidate',
                'father': 'Deploy Father',
                'mother': 'Deploy Mother',
                'gender': 'Male',
                'dob': '2003-08-15',
                'category': 'General',
                'religion': 'Hindu',
                'mobile': '9876500001',
                'email': 'deploy@example.com',
                'address': '12 Main Road',
                'state': 'Andhra Pradesh',
                'district': 'East Godavari',
                'pincode': '533437',
                'aadhaar': '987654321098',
                'apaar': '987654321012',
                'qualification': 'B.Tech',
                'college': 'Pragati University',
                'course': 'O Level',
                'photo': 'https://drive.google.com/open?id=1DeployPhotoId111',
                'signature': 'https://drive.google.com/open?id=2DeploySignId111',
                'thumb': 'https://drive.google.com/open?id=3DeployThumbId111',
            }
        )
        applicant = Applicant.objects.create(
            batch=batch,
            source_sheet='Sheet1',
            source_row=1,
            identity='deploy-fresh-1',
            name=data['name'],
            college=data['college'],
            admission='Yes',
            data=data,
            issues=[],
            status='Ready',
        )
        with TemporaryDirectory() as tmp:
            fresh_media = Path(tmp) / 'fresh_media'
            with override_settings(MEDIA_ROOT=fresh_media):
                result = sync_candidate_drive_documents(applicant)
                self.assertEqual(result['errors'], {})
                for kind, expected_name in (('photo', 'photo.jpg'), ('signature', 'sign.jpg'), ('thumb', 'thumb.jpg')):
                    fpath = Path(result['files'][kind])
                    self.assertTrue(fpath.is_file())
                    self.assertEqual(fpath.name, expected_name)
                    self.assertLess(len(fpath.name), 13)
                    self.assertTrue(str(fpath).startswith(str(fresh_media / 'portal_cache' / f'c_{applicant.pk}')))


class ImporterLockSafetyTests(TransactionTestCase):
    @patch('registration.importer.sync_candidate_drive_documents')
    def test_import_batch_syncs_outside_atomic_and_defers_bulk(self, mock_sync):
        from django.core.files.base import ContentFile
        from django.db import connection
        from .importer import import_batch

        in_atomic_when_syncing = []

        def check_sync(applicant, *args, **kwargs):
            in_atomic_when_syncing.append(connection.in_atomic_block)
            return {'synced': [], 'cached': [], 'errors': {}, 'files': {}}

        mock_sync.side_effect = check_sync

        headers = [
            'Applicant Full Name', "Father's Name", "Mother's Name", 'Gender', 'Date of Birth',
            'Category', 'Religion', 'Applicant Mobile Number',
            'Email Id', 'Complete Address', 'State', 'District', 'Pincode',
            'Applicant Aadhar Card Number', 'Applicant Apaar  ID(ABC ID)',
            'Applying Qualification', 'Name of Educational Institution', 'Name of the program opting',
            'Passport Size Photo', 'Signature', 'Left Thumb impression',
        ]

        def make_wb(row_count, seed):
            wb = Workbook()
            ws = wb.active
            ws.title = 'Applicants'
            ws.append(headers)
            for idx in range(row_count):
                aadhaar = f'2{seed}{idx:010d}'[:12]
                apaar = f'1{seed}{idx:010d}'[:12]
                ws.append([
                    f'Student {seed}_{idx}', 'Father Name', 'Mother Name', 'Female', '2004-05-10',
                    'General', 'Hinduism', '9876543210',
                    f's{seed}_{idx}@example.com', 'House 12 Main Road', 'Andhra Pradesh', 'Kakinada', '533437',
                    aadhaar, apaar,
                    '12th or equivalent', 'Pragati University', 'AIDA',
                    f'https://drive.google.com/open?id=1Photo{seed}{idx:04d}',
                    f'https://drive.google.com/open?id=2Sign{seed}{idx:04d}',
                    f'https://drive.google.com/open?id=3Thumb{seed}{idx:04d}',
                ])
            buf = BytesIO()
            wb.save(buf)
            return buf.getvalue()

        with TemporaryDirectory() as tmp, override_settings(MEDIA_ROOT=tmp):
            # 1. Small batch (2 rows): sync runs outside transaction.atomic() so SQLite lock is already released
            small_batch = ImportBatch.objects.create(
                filename='small.xlsx',
                workbook=ContentFile(make_wb(2, 1), name='small.xlsx'),
            )
            rep_small = import_batch(small_batch, 'Applicants')
            self.assertEqual(rep_small['imported'], 2)
            self.assertEqual(mock_sync.call_count, 2)
            self.assertEqual(in_atomic_when_syncing, [False, False])

            # 2. Bulk batch (12 rows): commits DB immediately and defers Drive downloads to detail pre-warm
            mock_sync.reset_mock()
            bulk_batch = ImportBatch.objects.create(
                filename='bulk.xlsx',
                workbook=ContentFile(make_wb(12, 2), name='bulk.xlsx'),
            )
            rep_bulk = import_batch(bulk_batch, 'Applicants')
            self.assertEqual(rep_bulk['imported'], 12)
            mock_sync.assert_not_called()


class ChromeExtensionBridgeTests(TestCase):
    def setUp(self):
        from django.contrib.auth.models import User

        self.user = User.objects.create_user(username='ext_staff', password='pw', is_staff=True)
        self.client.force_login(self.user)
        self.batch = ImportBatch.objects.create(filename='ext.xlsx', sheet='Sheet1')

    def _create_ready_candidate(self, status='Ready'):
        from django.core.files.base import ContentFile

        data = normalize(
            {
                'name': 'Extension Applicant',
                'father': 'Extension Father',
                'mother': 'Extension Mother',
                'gender': 'Female',
                'dob': '2003-08-15',
                'category': 'General',
                'religion': 'Hindu',
                'mobile': '9876500001',
                'email': 'ext@example.com',
                'address': '12 Main Road',
                'state': 'Andhra Pradesh',
                'district': 'East Godavari',
                'pincode': '533437',
                'aadhaar': '987654321098',
                'apaar': '987654321012',
                'qualification': 'B.Tech',
                'college': 'Pragati University',
                'course': 'O Level',
            }
        )
        applicant = Applicant.objects.create(
            batch=self.batch,
            source_sheet='Sheet1',
            source_row=1,
            identity='ext-cand-1',
            name=data['name'],
            college=data['college'],
            admission='Yes',
            data=data,
            issues=[],
            status=status,
        )
        jpg_stream = BytesIO()
        Image.new('RGB', (140, 140), (30, 70, 120)).save(jpg_stream, format='JPEG')
        jpg_bytes = jpg_stream.getvalue()
        for kind in ('photo', 'signature', 'thumb'):
            doc = Document(applicant=applicant, kind=kind)
            doc.file.save(f'very_long_original_{kind}_filename.jpg', ContentFile(jpg_bytes))
            doc.save()
        return applicant

    def test_extension_manifest_and_download_zip(self):
        from zipfile import ZipFile

        manifest_path = settings.BASE_DIR / 'nielit_extension' / 'manifest.json'
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        self.assertEqual(manifest['manifest_version'], 3)
        self.assertEqual(manifest['background']['service_worker'], 'background.js')
        for perm in ('tabs', 'storage', 'scripting', 'webNavigation'):
            self.assertIn(perm, manifest['permissions'])

        res = self.client.get(reverse('download_extension'))
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res['Content-Type'], 'application/zip')
        with ZipFile(BytesIO(res.content)) as zf:
            names = set(zf.namelist())
            self.assertIn('nielit_extension/manifest.json', names)
            self.assertIn('nielit_extension/background.js', names)
            self.assertIn('nielit_extension/desk_bridge.js', names)
            self.assertIn('nielit_extension/portal_filler.js', names)

    def test_extension_payload_validation_gate_and_short_file_encoding(self):
        import base64

        with TemporaryDirectory() as tmp, override_settings(MEDIA_ROOT=tmp):
            applicant = self._create_ready_candidate()

            # Missing verified checkbox -> 400
            bad_chk = self.client.post(
                reverse('extension_payload', args=[applicant.pk]),
                {'mode': 'launch'},
            )
            self.assertEqual(bad_chk.status_code, 400)

            # Missing required mother -> 400
            bad_data = self.client.post(
                reverse('extension_payload', args=[applicant.pk]),
                {'mode': 'launch', 'verified_checkbox': 'on', 'mother': ''},
            )
            self.assertEqual(bad_data.status_code, 400)
            self.assertIn('mother', bad_data.json()['error'].lower())

            # Restore mother + valid request -> 200 with short basenames and base64 bytes
            ok_res = self.client.post(
                reverse('extension_payload', args=[applicant.pk]),
                {'mode': 'launch', 'verified_checkbox': 'on', 'mother': 'RESTORED MOTHER'},
            )
            self.assertEqual(ok_res.status_code, 200)
            payload = ok_res.json()
            self.assertTrue(payload['ok'])
            self.assertEqual(payload['status'], 'In progress')
            self.assertEqual(payload['data']['mother'], 'RESTORED MOTHER')
            self.assertIn('same_as_permanent_address', payload['mapping'])
            for kind, expected_name in (('photo', 'photo.jpg'), ('signature', 'sign.jpg'), ('thumb', 'thumb.jpg')):
                finfo = payload['files'][kind]
                self.assertEqual(finfo['filename'], expected_name)
                self.assertLess(len(finfo['filename']), 13)
                self.assertGreater(len(base64.b64decode(finfo['base64'])), 100)

            # Submitted applicant -> 409
            applicant.status = 'Submitted'
            applicant.save(update_fields=['status'])
            sub_res = self.client.post(
                reverse('extension_payload', args=[applicant.pk]),
                {'mode': 'launch', 'verified_checkbox': 'on'},
            )
            self.assertEqual(sub_res.status_code, 409)

    def test_extension_complete_records_filled_and_failure(self):
        with TemporaryDirectory() as tmp, override_settings(MEDIA_ROOT=tmp):
            applicant = self._create_ready_candidate(status='In progress')

            res_ok = self.client.post(
                reverse('extension_complete', args=[applicant.pk]),
                data=json.dumps({'ok': True, 'completed': ['name', 'photo'], 'pending': []}),
                content_type='application/json',
            )
            self.assertEqual(res_ok.status_code, 200)
            applicant.refresh_from_db()
            self.assertEqual(applicant.status, 'Filled')
            self.assertTrue(Activity.objects.filter(applicant=applicant, event='Portal fill attempted').exists())

            res_fail = self.client.post(
                reverse('extension_complete', args=[applicant.pk]),
                data=json.dumps({'ok': False, 'error': 'Extension timeout'}),
                content_type='application/json',
            )
            self.assertEqual(res_fail.status_code, 200)
            applicant.refresh_from_db()
            self.assertEqual(applicant.status, 'Failed')
            self.assertTrue(Activity.objects.filter(applicant=applicant, event='Portal automation failed').exists())

    def test_extension_scripts_safe_iframe_and_selectors(self):
        ext_dir = settings.BASE_DIR / 'nielit_extension'
        filler_src = (ext_dir / 'portal_filler.js').read_text(encoding='utf-8')
        bg_src = (ext_dir / 'background.js').read_text(encoding='utf-8')

        # Hostname check must never include 'https://' against window.location.hostname
        self.assertNotIn(r'/^https:\/\/([a-z0-9-]+\.)*nielit', filler_src)
        self.assertIn('window.location.protocol !== \'https:\'', filler_src)
        # Child iframes (Home.aspx, allCourses.aspx, RulesForOnlineRegistration.aspx) must run prerequisites
        self.assertNotIn('if (!isTopWindow) return;', filler_src)
        # Safe selector translation for Playwright :has-text() pseudo-selectors
        self.assertIn('querySelectorSafe', filler_src)
        self.assertIn('chrome.webNavigation.onCompleted', bg_src)
        self.assertIn('chrome.tabs.onUpdated', bg_src)

    def test_nielit_error_page_recovery_and_postback_serialization(self):
        from .automation_session import _is_filled_or_confirmation_page

        err_page = MagicMock()
        err_page.frames = []
        err_page.inner_text.return_value = (
            'Error! Error occured during the execution of last request:Please go to home page and try again. '
            'Return to the Home Page'
        )
        self.assertTrue(_is_filled_or_confirmation_page(err_page, '#DdlAccState'))

        filler_src = (settings.BASE_DIR / 'nielit_extension' / 'portal_filler.js').read_text(encoding='utf-8')
        self.assertIn('error occured during the execution', filler_src)
        self.assertIn('please go to home page and try again', filler_src)
        self.assertIn('waitForPageSettled', filler_src)
        self.assertIn('isAlreadyPopulatedInDom', filler_src)

    def test_extension_preserves_mapping_order_and_input_postback_guards(self):
        ext_dir = settings.BASE_DIR / 'nielit_extension'
        bg_src = (ext_dir / 'background.js').read_text(encoding='utf-8')
        filler_src = (ext_dir / 'portal_filler.js').read_text(encoding='utf-8')

        self.assertIn('const mappingList = Object.entries(p.mapping || {})', bg_src)
        self.assertIn('mappingList,', bg_src)
        self.assertIn('Array.isArray(run.mappingList)', filler_src)
        self.assertIn('for (const [field, spec] of mappingEntries)', filler_src)
        self.assertIn('hasInputPostback', filler_src)
        self.assertIn('!el.isConnected', filler_src)
        self.assertIn("val === null || val === ''", filler_src)
        # Never falsely abort for reload if dismiss_modal select settled without unloading
        self.assertNotIn(
            'if (!(cBtn && isVisible(cBtn)) && !(pPanel && isVisible(pPanel))) {\n              window.__nielitAbortedForReload = true;',
            filler_src,
        )

    def test_dynamic_course_selection_district_fuzzy_and_cross_course_centre(self):
        from .management.commands.portal import (
            _courses_match,
            _match_select_option,
            _score_course_candidate,
        )

        portal_courses = [
            'Courses',
            'O LEVEL (O)',
            'Course on Computer Concepts (CCC)',
            'Digital Village Project for CCC (DVP-CCC)',
            'AI Development Associate (IT/2026/00141)',
            'Artificial Intelligence Associate (IT/A0019)',
            'Embedded & SoC Designer (EL/04921)',
            'Full Stack Development Associate (IT/04172)',
            'Internet of Things (IoT) Associate (EL/A0027)',
        ]

        def best_course(query):
            ranked = sorted(
                ((_score_course_candidate(c, query), c) for c in portal_courses if c != 'Courses'),
                reverse=True,
            )
            return ranked[0][1]

        self.assertEqual(best_course('Embedded and SoC Designer (VL201-2)'), 'Embedded & SoC Designer (EL/04921)')
        self.assertEqual(best_course('AI Development Associate'), 'AI Development Associate (IT/2026/00141)')
        self.assertEqual(best_course('AIDA'), 'AI Development Associate (IT/2026/00141)')
        self.assertEqual(best_course('O Level'), 'O LEVEL (O)')
        self.assertEqual(best_course('CCC'), 'Course on Computer Concepts (CCC)')
        self.assertEqual(best_course('Full Stack Development Associate (IT/04172)'), 'Full Stack Development Associate (IT/04172)')

        self.assertTrue(_courses_match('Embedded & SoC Designer', 'Embedded and SoC Designer (VL201-2)'))
        self.assertFalse(_courses_match('AI Development Associate', 'Embedded and SoC Designer (VL201-2)'))

        ap_districts = [
            '--Select One--', 'Anantapur', 'Ananthapuramu', 'Chittoor', 'East Godavari',
            'Guntur', 'Kadapa district', 'Kurnool', 'NTR', 'Sri Potti Sri Ramulu Nellore',
            'Vishakhapatnam', 'Vizianagaram', 'Y.S.R.',
        ]
        self.assertEqual(_match_select_option(ap_districts, 'Visakhapatnam', field='district'), 'Vishakhapatnam')
        self.assertEqual(_match_select_option(ap_districts, 'SPSR Nellore', field='district'), 'Sri Potti Sri Ramulu Nellore')
        self.assertEqual(_match_select_option(ap_districts, 'Nellore', field='district'), 'Sri Potti Sri Ramulu Nellore')
        self.assertEqual(_match_select_option(ap_districts, 'Kadapa', field='district'), 'Kadapa district')
        self.assertEqual(_match_select_option(ap_districts, 'Anantapuramu', field='district'), 'Ananthapuramu')
        self.assertEqual(_match_select_option(ap_districts, 'NTR', field='district'), 'NTR')
        self.assertEqual(
            _match_select_option(['--Select One--', 'Tiruvallur', 'Tiruppur'], 'Thiruvallur', field='district'),
            'Tiruvallur',
        )

        # Cross-course accreditation code prefix difference still matches NIELIT CHENNAI
        self.assertEqual(
            _match_select_option(
                ['--Select One--', 'EL/04921-9 - NIELIT CHENNAI, CHENNAI'],
                'IT/2026/00141-9 – NIELIT CHENNAI',
                field='centre',
            ),
            'EL/04921-9 - NIELIT CHENNAI, CHENNAI',
        )

    def test_course_mismatch_on_open_form_triggers_base_navigation(self):
        ext_dir = settings.BASE_DIR / 'nielit_extension'
        bg_src = (ext_dir / 'background.js').read_text(encoding='utf-8')
        filler_src = (ext_dir / 'portal_filler.js').read_text(encoding='utf-8')

        self.assertIn('findCourseLinkOnPage', filler_src)
        self.assertIn('coursesMatch(openCourse, targetCourse)', filler_src)
        self.assertIn('isCourseReset: true', filler_src)
        self.assertIn('levenshteinSimilarity', filler_src)
        self.assertIn('depPrevEl', filler_src)
        self.assertIn('if (msg.isCourseReset) state.activeRun.courseResetDone = true', bg_src)

        mock_page = MagicMock()
        mock_page.main_frame = mock_page
        mock_page.url = 'https://student.nielit.gov.in/CAND/NielitRegistration.aspx?ID=1369'
        mock_page.frames = []
        mock_page.inner_text.return_value = 'REGISTRATION APPLICATION FORM FOR COURSE – AI Development Associate'
        navigated = {'done': False}

        def _goto(*args, **kwargs):
            navigated['done'] = True
            mock_page.url = 'https://student.nielit.gov.in/'
            mock_page.inner_text.return_value = 'NIELIT Home'

        mock_page.goto.side_effect = _goto

        anchor = MagicMock()
        anchor.is_visible.return_value = True
        anchor.evaluate.return_value = 'select'

        def loc_factory(sel):
            m = MagicMock()
            if sel == '#DdlAccState' and not navigated['done']:
                m.count.return_value = 1
                m.nth.return_value = anchor
            else:
                m.count.return_value = 0
            return m

        mock_page.locator.side_effect = loc_factory
        state, _ = _run_static_url_prerequisites(
            mock_page,
            'https://student.nielit.gov.in/',
            {'form_anchor_selector': '#DdlAccState', 'course_text': 'AI Development Associate'},
            timeout_ms=500,
            target_course='Embedded and SoC Designer (VL201-2)',
        )
        mock_page.goto.assert_called_once_with('https://student.nielit.gov.in/', wait_until='domcontentloaded', timeout=45000)
        self.assertEqual(state, 'AWAITING_PREREQUISITES')






