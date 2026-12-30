"""Read-only isolation boundary for personal timetable, exams and grades.

All three capabilities are ``BLOCKED_SOURCE_EVIDENCE`` in
``contracts/v0.2/sources/adapter-readiness.json``: no verified source or field
mapping exists.  The public ``AcademicsReader.read`` therefore returns an
explicit blocked result — status ``UNKNOWN`` with error ``ADAPTER_REQUIRED``,
``implementation_state=BLOCKED`` and an empty item list — and never a simulated
grade, exam or timetable.

The normalisation, week expansion and privacy rules are implemented and
exercised through ``read_synthetic``: a named engineering rehearsal that only
accepts a transport declaring ``synthetic=True`` and a registered synthetic
purpose.  That path labels every result ``SYNTHETIC_TRANSPORT`` and keeps
``implementation_state=BLOCKED``; it cannot be mistaken for a production read.

No transport is created here, no URL/header/cookie parameter is accepted and
no MCP/query registration is modified (6.1 owns that wiring).
"""
from __future__ import annotations

import re

from .. import domain_models, source_state
from . import events, models, rules, sensitivity
from .errors import AcademicsError

VERSION = 'academics-read-v1'
ENABLEMENT_VERSION = 'academics-enablement-v1'

_SEMESTER = re.compile(r'^[A-Za-z0-9_.-]{1,80}$')
_TEXT = re.compile(r'^[^\x00-\x1f]{0,240}$')

CAPABILITIES = {
    'timetable': {
        'source_id': 'academics.timetable',
        'operation': 'timetable',
        'sensitive': False,
        'start_conclusion': 'CONTRACT_READY_WITH_LIMITS',
        'implementation_state': 'AVAILABLE',
        'runtime_availability': 'AVAILABLE',
        'evidence_level': 'BUSINESS_READ',
        'blocked_scope': ['semesters other than the current one',
                          'irregular week text beyond whole/half/odd/even/ranged weeks'],
        'required_evidence': [],
        'source': 'registrar 一级课表 portal3rd.do?m=bks_yjkbSearch (WebVPN, portal roaming)',
        'reason': 'Read from the registrar personal timetable: weekday/period cell, course number, teacher, week text and room per entry.',
    },
    'exams': {
        'source_id': 'academics.exams',
        'operation': 'exams',
        'sensitive': False,
        'start_conclusion': 'CONTRACT_READY_WITH_LIMITS',
        'implementation_state': 'AVAILABLE',
        'runtime_availability': 'AVAILABLE',
        'evidence_level': 'BUSINESS_READ',
        'blocked_scope': ['exams not arranged by the registrar (in-class, department-run)',
                          'clock times: the source gives a half-day slot only',
                          'the student\'s own room when one sitting spans several rooms'],
        'required_evidence': [],
        'source': 'registrar 考试安排 jxmh.do?m=bks_ksSearch, filtered by the personal timetable',
        'reason': 'Read from the school-wide registrar exam list and matched to the student\'s timetable courses by course number and teacher.',
    },
    'grades': {
        'source_id': 'academics.grades',
        'operation': 'grades',
        'sensitive': True,
        'start_conclusion': 'CONTRACT_READY_WITH_LIMITS',
        'implementation_state': 'AVAILABLE',
        'runtime_availability': 'AVAILABLE',
        'evidence_level': 'BUSINESS_READ',
        'blocked_scope': ['grades not yet published to the registrar transcript page'],
        'required_evidence': [],
        'source': 'registrar 全部成绩 cj.cjCjbAll.do?m=bks_yxkccj',
        'reason': 'Read from the registrar all-grades page: course number, term, credits, grade and grade points.',
    },
}

SCOPES = ('SEMESTER', 'COURSE')
ALL_SEMESTERS = 'ALL'  # grades only: every term the registrar lists
ALLOWED_PARAMETERS = {'semester', 'course', 'scope', 'limit'}
# The public query parameter that marks a grade read as asked for by the user.
SENSITIVE_CONFIRMATION = 'user_requested_grades'
COURSE_FIELDS = {'course_id', 'title', 'teaching_class_id'}


def _checked(value):
    return source_state.normalize_timestamp(value, source_state.now_iso())


def _course_matches(row, course):
    """Exact-match a row against the registered course fields (never fuzzy)."""
    fields = {
        'course_id': ('course_id', 'id_course'),
        'teaching_class_id': ('teaching_class_id', 'class_id'),
        'title': ('title', 'course_name'),
    }
    for key, aliases in fields.items():
        if key not in course:
            continue
        expected = str(course[key]).strip()
        actual = rules.first_value(row, *aliases)
        if actual is None or str(actual).strip() != expected:
            return False
    return True


def validate_parameters(capability, *, semester=None, course=None, scope='SEMESTER', limit=50):
    """Only registered business parameters are accepted.

    The schema deliberately has no field for a URL, request header, Cookie,
    upstream path or arbitrary JSON body: an academics read is not an internal
    network proxy.
    """
    if capability not in CAPABILITIES:
        raise AcademicsError('ACADEMICS_UNKNOWN_CAPABILITY', str(capability))
    if semester is not None and (not isinstance(semester, str) or not _SEMESTER.fullmatch(semester)):
        raise AcademicsError('ACADEMICS_INVALID_ARGUMENTS', 'semester')
    if course is not None:
        if not isinstance(course, dict) or set(course) - COURSE_FIELDS:
            raise AcademicsError('ACADEMICS_INVALID_ARGUMENTS', 'course')
        if not course:
            raise AcademicsError('ACADEMICS_INVALID_ARGUMENTS', 'course')
        for key, value in course.items():
            if not isinstance(value, str) or not _TEXT.fullmatch(value):
                raise AcademicsError('ACADEMICS_INVALID_ARGUMENTS', 'course.' + key)
    if scope not in SCOPES:
        raise AcademicsError('ACADEMICS_INVALID_ARGUMENTS', 'scope')
    if scope == 'COURSE' and course is None:
        raise AcademicsError('ACADEMICS_INVALID_ARGUMENTS', 'course_required_for_scope')
    if scope != 'COURSE' and course is not None:
        raise AcademicsError('ACADEMICS_INVALID_ARGUMENTS', 'course_requires_course_scope')
    if type(limit) is not int or not 1 <= limit <= 200:
        raise AcademicsError('ACADEMICS_INVALID_ARGUMENTS', 'limit')
    return {'semester': semester, 'course': course, 'scope': scope, 'limit': limit}


def operation_schemas():
    """Parameter schemas for the future public registration (6.1)."""
    text = {'type': 'string', 'maxLength': 240}
    course = {'type': 'object', 'properties': {
        key: {'type': 'string', 'maxLength': 240} for key in sorted(COURSE_FIELDS)},
        'additionalProperties': False}
    common = {'semester': {'type': 'string', 'pattern': r'^[A-Za-z0-9_.-]{1,80}$'},
              'course': course,
              'scope': {'type': 'string', 'enum': list(SCOPES)},
              'limit': {'type': 'integer', 'minimum': 1, 'maximum': 200}}
    schemas = {}
    for name, spec in CAPABILITIES.items():
        properties = dict(common)
        if spec['sensitive']:
            properties['semester'] = {'type': 'string', 'pattern': r'^[A-Za-z0-9_.-]{1,80}$',
                                      'description': "学期编号，或 'ALL' 表示全部学期"}
            properties[SENSITIVE_CONFIRMATION] = {
                'type': 'boolean', 'const': True,
                'description': '仅当用户本次明确要求查看成绩时传 true'}
        schemas[name] = {'type': 'object', 'properties': properties, 'additionalProperties': False,
                         'required': [SENSITIVE_CONFIRMATION] if spec['sensitive'] else [],
                         'category': 'read', 'sensitive': spec['sensitive'],
                         'implementation_state': spec['implementation_state']}
    return schemas


def capability_report():
    return {'version': ENABLEMENT_VERSION,
            'capabilities': {name: {key: value for key, value in spec.items()
                                    if key in ('source_id', 'operation', 'sensitive',
                                               'start_conclusion', 'implementation_state',
                                               'runtime_availability', 'evidence_level',
                                               'blocked_scope', 'required_evidence', 'source', 'reason')}
                             for name, spec in CAPABILITIES.items()}}


def describe():
    return {
        'service_id': 'academics',
        'version': VERSION,
        'enablement_version': ENABLEMENT_VERSION,
        'capabilities': capability_report()['capabilities'],
        'operations': operation_schemas(),
        'rules': {
            'week_expansion': rules.EXPANSION_RULE,
            'calendar': rules.CALENDAR_VERSION,
            'period_table': rules.PERIOD_TABLE_VERSION,
            'exam_event': events.EXAM_RULE,
            'timetable_event': events.TIMETABLE_RULE,
            'models': models.VERSION,
        },
        'grade_privacy': sensitivity.describe(),
        'registration': 'Registered with the business facade (query_service, service academics); no MCP tool is added.',
        'live_reads_enabled': True,
    }


def blocked_result(capability, *, checked_at=None):
    """The explicit blocked result; never EMPTY and never a simulated record."""
    spec = CAPABILITIES[capability]
    checked = _checked(checked_at)
    result = {
        'status': 'UNKNOWN',
        'source': {'service_id': spec['source_id'], 'operation': spec['operation'],
                   'url': None, 'adapter_version': VERSION},
        'checked_at': checked,
        'verification_level': 'NONE',
        'source_complete': False,
        'complete': False,
        'snapshot_complete': False,
        'next_cursor': None,
        'warnings': ['SOURCE_CONTRACT_BLOCKED'],
        'missing_pages': [],
        'partial_reasons': ['SOURCE_CONTRACT_BLOCKED'],
        'source_state': 'UNKNOWN',
        'query_time': checked,
        'implementation_state': 'BLOCKED',
        'runtime_availability': 'UNAVAILABLE',
        'evidence_level': 'NONE',
        'capability': capability,
        'blocked_scope': list(spec['blocked_scope']),
        'items': [],
        'data': None,
        'total_items': 0,
        'error': source_state.public_error('ADAPTER_REQUIRED'),
    }
    return result


def collect_pages(pages, *, missing_pages=(), errors=(), expected_pages=None):
    """Collect source pages without turning a gap into a complete read.

    Page numbers are contiguous by contract.  A missing middle page (for
    example pages 1 and 3 without page 2) is recorded as a gap instead of being
    treated as a complete list.
    """
    rows, read, missing, problems = [], [], set(), set()
    declared = 0
    for page in pages or ():
        if not isinstance(page, dict) or type(page.get('number')) is not int or page['number'] < 1:
            problems.add('ACADEMICS_INVALID_ARGUMENTS')
            continue
        declared += 1
        if page['number'] in read:
            problems.add('DUPLICATE_SOURCE_PAGE')
            continue
        if page.get('failed') is True or not isinstance(page.get('rows'), list):
            missing.add(page['number'])
            continue
        read.append(page['number'])
        rows.extend(row for row in page['rows'] if isinstance(row, dict))
        skipped = len([row for row in page['rows'] if not isinstance(row, dict)])
        if skipped:
            problems.add('ACADEMICS_INVALID_ARGUMENTS')
    for number in missing_pages or ():
        if type(number) is int and number >= 1:
            missing.add(number)
        else:
            problems.add('ACADEMICS_INVALID_ARGUMENTS')
    for error in errors or ():
        code = error.get('code') if isinstance(error, dict) else error
        if isinstance(code, str) and re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{2,80}', code):
            problems.add(code)
        elif code not in (None, ''):
            problems.add('SOURCE_ERROR')
    if expected_pages is not None:
        if type(expected_pages) is not int or expected_pages < 1:
            problems.add('ACADEMICS_INVALID_ARGUMENTS')
        else:
            missing |= set(range(1, expected_pages + 1)) - set(read)
    expected = max([declared, *sorted(missing), *read,
                    expected_pages if type(expected_pages) is int else 0]) \
        if declared or missing or expected_pages else None
    if expected:
        missing |= set(range(1, expected + 1)) - set(read)
    source_complete = bool(declared) and not missing and not problems
    return {
        'rows': rows,
        'pages_read': len(read),
        'expected_pages': expected,
        'missing_pages': sorted(missing),
        'source_errors': sorted(problems),
        'source_complete': source_complete,
        'upstream_total': None,
    }


def _call_transport(transport, capability, parameters):
    """Call a synthetic transport; never let its exception text escape."""
    try:
        if hasattr(transport, 'read'):
            return transport.read(capability, parameters)
        return transport(capability, parameters)
    except AcademicsError:
        raise
    except Exception:  # noqa: BLE001 - normalized to a stable module error
        raise AcademicsError('ACADEMICS_ERROR', 'transport') from None


def _declared_synthetic(transport):
    return getattr(transport, 'synthetic', False) is True


class AcademicsReader:
    """Entry point: a production transport reads, no transport returns blocked."""

    def __init__(self, *, account_scope='CAMPUS', clock=None):
        self.account_scope = account_scope
        self.clock = clock or source_state.now_iso

    def now(self):
        return _checked(self.clock())

    def read(self, capability, *, semester=None, course=None, scope='SEMESTER',
             limit=50, explicit_sensitive=False, purpose=None, transport=None):
        validate_parameters(capability, semester=semester, course=course, scope=scope, limit=limit)
        if semester == ALL_SEMESTERS and capability != 'grades':
            raise AcademicsError('ACADEMICS_INVALID_ARGUMENTS', 'semester')
        spec = CAPABILITIES[capability]
        if spec['sensitive'] and not explicit_sensitive:
            raise AcademicsError('ACADEMICS_SENSITIVE_REQUEST_REQUIRED', 'grades')
        if spec['sensitive'] and purpose not in sensitivity.PURPOSES - {'SYNTHETIC_FIXTURE'}:
            raise AcademicsError('ACADEMICS_SENSITIVE_REQUEST_REQUIRED', 'purpose')
        if transport is None:
            # Without a live source the result stays the explicit blocked
            # shape: never EMPTY and never a simulated record.
            return blocked_result(capability, checked_at=self.now())
        if getattr(transport, 'production', False) is not True or _declared_synthetic(transport):
            raise AcademicsError('ACADEMICS_PRODUCTION_TRANSPORT_BLOCKED', 'production')
        parameters = {'semester': semester, 'course': course, 'scope': scope, 'limit': limit}
        raw = _call_transport(transport, capability, parameters)
        if not isinstance(raw, dict) or raw.get('production') is not True or raw.get('synthetic') is True:
            raise AcademicsError('ACADEMICS_PRODUCTION_TRANSPORT_BLOCKED', 'production')
        return self._finish(capability, raw, parameters, synthetic=False)

    def read_synthetic(self, capability, transport, *, semester=None, course=None,
                       scope='SEMESTER', limit=50, explicit_sensitive=False,
                       purpose='SYNTHETIC_FIXTURE'):
        """Engineering rehearsal with a transport that declares itself synthetic."""
        if not _declared_synthetic(transport):
            raise AcademicsError('ACADEMICS_PRODUCTION_TRANSPORT_BLOCKED', 'synthetic')
        if purpose != 'SYNTHETIC_FIXTURE':
            raise AcademicsError('ACADEMICS_SENSITIVE_REQUEST_REQUIRED', 'purpose')
        parameters = validate_parameters(capability, semester=semester, course=course,
                                         scope=scope, limit=limit)
        if CAPABILITIES[capability]['sensitive'] and not explicit_sensitive:
            raise AcademicsError('ACADEMICS_SENSITIVE_REQUEST_REQUIRED', 'grades')
        raw = _call_transport(transport, capability, parameters)
        if not isinstance(raw, dict) or raw.get('synthetic') is not True:
            raise AcademicsError('ACADEMICS_PRODUCTION_TRANSPORT_BLOCKED', 'synthetic')
        return self._finish(capability, raw, parameters)

    # -- normalisation -------------------------------------------------
    def _finish(self, capability, raw, parameters, *, synthetic=True):
        spec = CAPABILITIES[capability]
        all_semesters = (not synthetic and capability == 'grades'
                         and raw.get('all_semesters') is True)
        checked = _checked(raw.get('checked_at') or self.now())
        collected = collect_pages(raw.get('pages') or (), missing_pages=raw.get('missing_pages') or (),
                                  errors=raw.get('errors') or ())
        coverage = raw.get('coverage') if isinstance(raw.get('coverage'), dict) else {}
        coverage_declared = coverage.get('declared') is True
        coverage_complete = coverage.get('complete') is True
        warnings = set(collected['source_errors'])
        if not synthetic:
            warnings |= {w for w in raw.get('warnings') or () if isinstance(w, str)
                         and re.fullmatch(r'[A-Z][A-Z0-9_:]{2,80}', w)}
        warnings |= {'SOURCE_COVERAGE_UNDECLARED'} if not coverage_declared else set()
        warnings |= {'SOURCE_COVERAGE_INCOMPLETE'} if coverage_declared and not coverage_complete else set()
        if not coverage_declared and capability == 'exams':
            warnings.add('EXAM_COVERAGE_NOT_DECLARED')

        semester_selection = None
        semester_id = parameters['semester']
        semester_rejected = 0
        if all_semesters:
            semester_id = None
            semester_selection = {'state': 'ALL', 'basis': 'ALL_SEMESTERS', 'semester': None,
                                  'candidates': [], 'warnings': []}
        elif capability in ('timetable', 'exams', 'grades'):
            semester_rows = []
            for row in raw.get('semesters') or ():
                if not isinstance(row, dict):
                    semester_rejected += 1
                    continue
                try:
                    semester_rows.append(models.normalize_semester(row, synthetic=synthetic))
                except domain_models.RecordError:
                    semester_rejected += 1
            if semester_rejected:
                warnings.add('SEMESTER_ROWS_REJECTED')
            semester_selection = models.select_semester(semester_rows, semester_id)
            if semester_selection['state'] != 'SELECTED':
                raise AcademicsError('ACADEMICS_INVALID_SEMESTER', semester_selection['state'])
            semester_id = semester_selection['semester']['semester_id']
            warnings |= set(semester_selection['warnings'])
            kept, foreign = [], 0
            for row in collected['rows']:
                declared = row.get('semester') or row.get('semester_id')
                if declared not in (None, '') and str(declared) != semester_id:
                    foreign += 1
                    continue
                kept.append(row)
            if foreign:
                warnings.add('ROWS_OUTSIDE_SELECTED_SEMESTER')
            collected['rows'] = kept
        index = models.CourseIndex(
            raw.get('courses') or (), source_id=raw.get('course_source_id') or 'learn.courses',
            observed_at=checked, source_evidence_id=raw.get('course_source_id') or 'learn.courses',
            account_scope=self.account_scope, synthetic=synthetic)
        if index.rejected:
            warnings.add('COURSE_INDEX_INCOMPLETE')
        course_filter = parameters.get('course')
        if course_filter:
            collected['rows'] = [row for row in collected['rows']
                                 if _course_matches(row, course_filter)]

        records, rejected, record_warnings = [], [], set()
        if capability == 'timetable':
            outcome = models.normalize_rows(
                collected['rows'], models.normalize_timetable_entry,
                semester_id=semester_id, observed_at=checked,
                source_evidence_id=spec['source_id'], account_scope=self.account_scope,
                course_index=index, source_id=spec['source_id'], synthetic=synthetic)
            merged = models.merge_records(outcome['records'])
            records = merged['records']
            rejected = outcome['rejected']
            record_warnings |= set(outcome['warnings']) | set(merged['warnings'])
        elif capability == 'exams':
            outcome = models.normalize_rows(
                collected['rows'], models.normalize_exam,
                semester_id=semester_id, observed_at=checked,
                source_evidence_id=spec['source_id'], account_scope=self.account_scope,
                course_index=index, source_id=spec['source_id'], synthetic=synthetic)
            merged = models.merge_records(outcome['records'])
            records = merged['records']
            rejected = outcome['rejected']
            record_warnings |= set(outcome['warnings']) | set(merged['warnings'])
        else:
            outcome = models.normalize_rows(
                collected['rows'], models.normalize_grade,
                semester_id=semester_id, observed_at=checked,
                source_evidence_id=spec['source_id'], account_scope=self.account_scope,
                course_index=index, source_id=spec['source_id'], synthetic=synthetic)
            merged = domain_models.deduplicate(outcome['records'])
            records = merged['records']
            rejected = outcome['rejected']
            record_warnings |= set(outcome['warnings']) | set(merged['warnings'])
        if not synthetic:
            records = _enrich(capability, records, collected['rows'])
        warnings |= record_warnings
        support_ok = semester_rejected == 0 and not index.rejected
        matched_total = len(records)
        truncated = matched_total > parameters['limit']
        items = records[:parameters['limit']]
        if truncated:
            warnings.add('RESULT_LIMIT_REACHED')

        source_complete = (collected['source_complete'] and coverage_declared
                           and coverage_complete and support_ok)
        failure = bool(collected['missing_pages'] or collected['source_errors']
                       or rejected or not support_ok)
        if failure:
            status = 'PARTIAL'
        elif not coverage_declared or not coverage_complete:
            status = 'PARTIAL' if capability == 'exams' else ('OK' if items else 'UNKNOWN')
        elif items:
            status = 'OK'
        else:
            # An empty list is EMPTY only when the source was actually read and
            # declared complete; otherwise the outcome is unknown.
            status = 'EMPTY' if source_complete else 'UNKNOWN'
        flags = source_state.completeness(status, source_complete, True,
                                          collected['missing_pages'],
                                          collected['source_errors'], warnings)
        # An object list that exists but cannot be recorded as a complete
        # business result must not claim completeness.
        if status == 'OK' and not flags['complete']:
            status = 'PARTIAL'
            flags = source_state.completeness(status, source_complete, True,
                                              collected['missing_pages'],
                                              collected['source_errors'], warnings)
        if truncated:
            flags['complete'] = False
            flags['partial_reasons'] = sorted(set(flags['partial_reasons']) | {'RESULT_LIMIT_REACHED'})
        scope = source_state.read_scope(
            'WINDOW' if truncated or parameters['scope'] == 'COURSE' else 'FULL_LIST',
            offset=0, limit=parameters['limit'] if truncated else max(1, len(items)),
            pages_read=collected['pages_read'],
            expected_pages=collected['expected_pages'], query_time=checked, window=None)
        evidence = source_state.source_evidence(
            source_id=spec['source_id'], service=spec['source_id'],
            operation=spec['operation'], adapter_version=raw.get('adapter_version') or VERSION,
            checked_at=checked, state=status, scope=scope, row_count=len(items),
            upstream_total=raw.get('upstream_total'),
            deduplicated_entries=max(0, len(collected['rows']) - matched_total),
            source_complete=source_complete, complete=flags['complete'],
            missing_pages=collected['missing_pages'], warnings=sorted(flags['warnings']),
            verification_level='NONE' if synthetic else 'BUSINESS_READ', synthetic=synthetic,
            url=raw.get('url'), http_status=raw.get('http_status'),
            auth_state='UNKNOWN' if synthetic else 'AUTHENTICATED',
            rows=None if capability == 'grades' else items)
        result = {
            'status': status,
            'source': {'service_id': spec['source_id'], 'operation': spec['operation'],
                       'url': source_state.sanitize_url(raw.get('url')), 'adapter_version': VERSION},
            'checked_at': checked,
            'verification_level': 'NONE' if synthetic else 'BUSINESS_READ',
            'source_complete': flags['source_complete'],
            'snapshot_complete': True,
            'complete': flags['complete'],
            'next_cursor': None,
            'warnings': flags['warnings'],
            'missing_pages': flags['missing_pages'],
            'partial_reasons': flags['partial_reasons'],
            'source_state': source_state.evidence_state(status),
            'query_time': checked,
            'read_scope': scope,
            'source_evidence': evidence,
            'capability': capability,
            'implementation_state': 'BLOCKED' if synthetic else 'AVAILABLE',
            'runtime_availability': 'UNAVAILABLE' if synthetic else 'AVAILABLE',
            'evidence_level': 'SYNTHETIC_TRANSPORT' if synthetic else 'BUSINESS_READ',
            'synthetic': synthetic,
            **({'rehearsal': {'synthetic': True, 'purpose': 'SYNTHETIC_FIXTURE',
                              'production_blocked': True}} if synthetic else {}),
            'items': items,
            'total_items': len(items),
            'matched_items': matched_total,
            'truncated': truncated,
            'rejected': rejected,
            'semester_selection': (None if semester_selection is None else
                                   {'state': semester_selection['state'],
                                    'basis': semester_selection['basis'],
                                    'semester_id': (semester_selection['semester'] or {}).get('semester_id'),
                                    'candidates': semester_selection['candidates']}),
        }
        if flags['source_errors']:
            result['source_errors'] = flags['source_errors']
        if status in source_state.ERROR_OBJECT_STATUSES:
            result['error'] = source_state.public_error(status)
        if capability == 'grades':
            result['audit'] = sensitivity.audit_record(
                semester_id=semester_id, records=items, checked_at=checked,
                source_id=spec['source_id'], explicit_request=True)
        return result


# Source fields the academics models do not carry but a reader needs (course
# number, grade points, exam half-day slot, class times).  Copied by record id.
_EXTRA_FIELDS = {
    'timetable': ('course_number', 'course_attribute', 'week_text', 'period_times'),
    'exams': ('course_number', 'course_indexes', 'teacher', 'time_slot', 'date_text',
              'rooms', 'department'),
    'grades': ('title', 'course_number', 'course_index', 'grade_points',
               'course_attribute', 'special_flag'),
}
_ROW_ID = {'timetable': 'entry_id', 'exams': 'exam_id', 'grades': 'grade_id'}


def _enrich(capability, records, rows):
    by_id = {str(row.get(_ROW_ID[capability])): row for row in rows if isinstance(row, dict)}
    out = []
    for record in records:
        row = by_id.get(str(record.get('source_record_id')))
        if row is None:
            out.append(record)
            continue
        extra = {key: row[key] for key in _EXTRA_FIELDS[capability] if row.get(key) not in (None, '', [])}
        notes = [w for w in row.get('parse_warnings') or () if isinstance(w, str)]
        out.append({**record, **extra,
                    'warnings': sorted(set(record.get('warnings') or ()) | set(notes))})
    return out


def read_synthetic(capability, transport, **options):
    """Convenience wrapper around ``AcademicsReader.read_synthetic``."""
    return AcademicsReader().read_synthetic(capability, transport, **options)


__all__ = [
    'ALLOWED_PARAMETERS', 'AcademicsReader', 'CAPABILITIES', 'COURSE_FIELDS',
    'ENABLEMENT_VERSION', 'SCOPES', 'VERSION', 'blocked_result',
    'capability_report', 'collect_pages', 'describe', 'operation_schemas',
    'read_synthetic', 'validate_parameters',
]


def production_query(owner, operation, parameters, *, reader=None, transport=None):
    """One public academics read through the registrar transport.

    ``parameters`` are the public query parameters.  A grade read needs
    ``user_requested_grades: true`` for that call; nothing else unlocks it.
    """
    if not isinstance(parameters, dict):
        raise AcademicsError('ACADEMICS_INVALID_ARGUMENTS', 'parameters')
    if operation not in CAPABILITIES:
        raise AcademicsError('ACADEMICS_UNKNOWN_CAPABILITY', 'operation')
    spec = CAPABILITIES[operation]
    allowed = ALLOWED_PARAMETERS | ({SENSITIVE_CONFIRMATION} if spec['sensitive'] else set())
    unknown = sorted(set(parameters) - allowed)
    if unknown:
        raise AcademicsError('ACADEMICS_INVALID_ARGUMENTS', 'unknown_parameter')
    confirmed = parameters.get(SENSITIVE_CONFIRMATION)
    if confirmed not in (None, True):
        raise AcademicsError('ACADEMICS_INVALID_ARGUMENTS', SENSITIVE_CONFIRMATION)
    if transport is None:
        from .registrar import RegistrarTransport
        transport = RegistrarTransport(owner)
    reader = reader or AcademicsReader()
    return reader.read(operation, semester=parameters.get('semester'),
                       course=parameters.get('course'),
                       scope=parameters.get('scope', 'COURSE' if parameters.get('course') else 'SEMESTER'),
                       limit=parameters.get('limit', 200 if spec['sensitive'] else 50),
                       explicit_sensitive=confirmed is True,
                       purpose='USER_REQUESTED_GRADE_READ' if confirmed is True else None,
                       transport=transport)
