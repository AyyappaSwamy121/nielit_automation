import re
import hashlib
from datetime import date, datetime

# Header aliases are ordered by preference. Punctuation and spacing are ignored.
FIELDS = {
    'name': ['Applicant Full Name', 'Name (as per Aadhaar)', 'Name'],
    'father': ["Father's Name", 'Father Name ( Please mention as per SSC Marksheet records)'],
    'mother': ["Mother's Name", 'Mother Name ( Please mention as per SSC Marksheet records)'],
    'gender': ['Gender'], 'dob': ['Date of Birth', 'DateofBirth', 'DOB'],
    'marital': ['Marital Status'], 'category': ['Category', 'Community'],
    'disability': ['Hadicapped', 'Physically Handicapped'], 'ex_service': ['Ex-Service Man'],
    'ews': ['EWS'], 'religion': ['Religion'], 'mobile': ['Applicant Mobile Number', 'MobileNumber', 'Mobile No'],
    'guardian_mobile': ['Parent Mobile Number', 'Guardian Mobile Number', 'Parent/Guardian Mobile Number'],
    'alternate_mobile': ['Alternative Mobile', 'Alternative Mobile Number'],
    'email': ['Email Id', 'Email Address', 'E Mail'],
    'address': ['Complete Address', 'Full Address'], 'city': ['City'], 'state': ['State'],
    'district': ['District'], 'pincode': ['Pincode'], 'passing_year': ['Year of Passing'],
    'experience': ['Experience in Years'], 'aadhaar': ['Applicant Aadhar Card Number', 'AadhaarNumber', 'AADHAR Number', 'Aadhaar', 'Aadhar Number'],
    'apaar': ['Applicant Apaar  ID(ABC ID)', 'ABCID(ApaarID)', 'ABC ID (Appar ID)', 'Apaar id'],
    'consent_place': ['Consent Place'], 'mark': ['Visible Distinguishing Mark', 'Distinguishing Mark'],
    'course': ['Name of the program opting', 'Course Name'],
    'college': ['Name of Educational Institution', 'Name of Educational Institution ( Please write it as per records)', 'Name of The College'],
    'year_of_study': ['Year of Study'], 'qualification': ['Applying Qualification', 'Highest Educational Qualification'],
    'qualification_mode': ['Mode of Qualification'], 'stream': ['Stream of Qualification'],
    'completion': ['Completion Status'], 'percentage': ['Percentage (%)'], 'occupation': ['Occupation'],
    'nationality': ['Nationality'], 'country': ['Country'], 'income': ['Annual Income'],
    'hall_ticket': ['Hall Ticket Number', 'Hall ticket Number ( Please write it as per records)'],
    'registration': ['NVA Registration Number as per NIELIT Data', 'Registration Number'],
    'existing_nielit': ['NIELIT Registration Number', 'NIELITRegistrationNumber'],
    'admission': ['AdmissionGranted'], 'photo': ['Passport Size Photo', 'Upload Photo'],
    'signature': ['Signature', 'Upload Signature'], 'thumb': ['Left Thumb impression', 'Thumb Impression', 'Upload Left Hand Thumb Impression'],
    'aadhaar_document': ['Aadhaar Card', 'Aadhaar Document'], 'apaar_document': ['Applicant Apaar ID (ABC ID) upload here as screenshot/image.', 'Appari Id (ABC Id) upload here as screenshot/image.'],
    'community_document': ['Community Certificate'], 'guardian_signature': ["Father's/Guardian's Signature", "Upload Father's/Guardian's Signature"],
    'supporting_document': ['Supporting Documents', 'Additional Documents (Single PDF)'],
}
DOCS = ['photo', 'signature', 'thumb', 'aadhaar_document', 'apaar_document', 'community_document', 'guardian_signature', 'supporting_document']
REQUIRED = ['name', 'father', 'mother', 'gender', 'dob', 'category', 'religion', 'mobile', 'email', 'address', 'state', 'district', 'pincode', 'aadhaar', 'apaar', 'qualification', 'college', 'course']
DEFAULTS = {'applied_as': 'Through Institute', 'centre_state': 'Tamil Nadu', 'centre': 'IT/2026/00141-9 – NIELIT CHENNAI', 'cycle': 'December 2026'}


def key(value):
    return re.sub(r'[^a-z0-9]', '', str(value or '').lower())


def clean(value):
    if value is None or isinstance(value, bool):
        return '' if value is None else ('Yes' if value else 'No')
    if isinstance(value, (date, datetime)):
        return value.strftime('%Y-%m-%d')
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    result = str(value).strip()
    return '' if result.upper() in {'#N/A', '#NAME?', '#VALUE!', '#REF!', '#DIV/0!', '#NUM!', '#NULL!', 'NAN', 'NONE', 'N/A'} else result


def digits(value):
    return re.sub(r'[\s-]', '', clean(value))


def date_value(value):
    for fmt in ('%Y-%m-%d', '%d/%m/%Y', '%d-%m-%Y', '%d.%m.%Y'):
        try:
            return datetime.strptime(clean(value), fmt).date().isoformat()
        except ValueError:
            pass
    return clean(value)


def normalize_parent_name(value):
    return re.sub(r'\s+', ' ', clean(value)).strip().upper()


def normalize(data):
    data = {k: clean(v) for k, v in data.items()}
    if not data.get('father') and data.get('father_name'):
        data['father'] = data['father_name']
    if not data.get('mother') and data.get('mother_name'):
        data['mother'] = data['mother_name']
    if not data.get('centre_state') and data.get('institute_state'):
        data['centre_state'] = data['institute_state']
    for k in ('aadhaar', 'apaar', 'mobile', 'guardian_mobile', 'alternate_mobile', 'pincode'):
        data[k] = digits(data.get(k, ''))
    data['dob'] = date_value(data.get('dob', ''))
    data['email'] = data.get('email', '').lower()
    return data


def split_address(address, limits=(30, 30, 30)):
    words = clean(address).split()
    # Preserve every word; do not truncate or invent address components.
    def partition(start, i):
        if i == len(limits):
            return [] if start == len(words) else None
        for end in range(len(words), start-1, -1):
            part = ' '.join(words[start:end])
            if len(part) > limits[i] or (not part and start < len(words)):
                continue
            tail = partition(end, i+1)
            if tail is not None:
                return [part] + tail
        return None
    return partition(0, 0)


def identity(data):
    a = data.get('aadhaar', '')
    if re.fullmatch(r'[2-9]\d{11}', a):
        return hashlib.sha256(('aadhaar:' + a).encode()).hexdigest()
    parts = [key(data.get('name')), data.get('dob', ''), data.get('email', ''), data.get('mobile', '')]
    if not parts[0] or not parts[1] or not any(parts[2:]):
        return None
    return hashlib.sha256(('fallback:' + '|'.join(parts)).encode()).hexdigest()


_DRIVE_URL_RE = re.compile(
    r'(?:https?://)?(?:drive|docs)\.google\.com/'
    r'(?:file/d/|open\?(?:[^#]*&)?id=|uc\?(?:[^#]*&)?id=|[^?#]*/d/)'
    r'([A-Za-z0-9_-]{10,})',
    re.IGNORECASE,
)


def has_drive_url(value):
    return bool(_DRIVE_URL_RE.search(str(value or '').strip()))


def validate(data, attached=()):
    issues = ['Missing: ' + k.replace('_', ' ') for k in REQUIRED if not data.get(k)]
    for k, pattern in [('aadhaar', r'[2-9]\d{11}'), ('apaar', r'\d{12}'), ('mobile', r'[6-9]\d{9}'), ('guardian_mobile', r'[6-9]\d{9}'), ('pincode', r'[1-9]\d{5}'), ('email', r'[^\s@]+@[^\s@]+\.[^\s@]+')]:
        if data.get(k) and not re.fullmatch(pattern, data[k]):
            issues.append('Invalid format: ' + k)
    try:
        if not date(1900, 1, 1) < date.fromisoformat(data.get('dob', '')) < date.today():
            raise ValueError
    except ValueError:
        if data.get('dob'):
            issues.append('Invalid date of birth')
    lines = split_address(data.get('address', ''))
    if data.get('address') and (not lines or not lines[0]):
        issues.append('Address exceeds three 30-character lines; review manually')
    drive_errors = data.get('_drive_errors') or {}
    for k in ('photo', 'signature', 'thumb'):
        if k in drive_errors and k not in attached:
            issues.append(drive_errors[k])
        elif k not in attached and not has_drive_url(data.get(k)):
            issues.append('Attach and verify: ' + k)
    if data.get('existing_nielit'):
        issues.append('Existing NIELIT number: verify before any new application')
    return issues
