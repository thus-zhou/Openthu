"""Production source for personal timetable, exams and course grades.

The registrar (zhjw.cic, HTTP only) is reached through the gateway's WebVPN
``/http/`` tunnel after portal roaming, the same route OneTHU's info-lib uses.
Three official registrar pages are read:

* timetable — ``portal3rd.do?m=bks_yjkbSearch`` (一级课表): one script block
  per weekly entry with its cell ``a<period>_<weekday>``, teacher, course
  attribute, week text, room, ``p_id=<teacher id>;<course number>`` and title;
* exams — ``jxmh.do?m=bks_ksSearch`` (考试安排): the term's registrar-arranged
  exam list for the whole school.  It is filtered to the student's own
  timetable courses by course number (and teacher when one course number has
  several sections);
* grades — ``cj.cjCjbAll.do?m=bks_yxkccj`` (全部成绩): one row per graded
  course with term, credits, grade and grade points.

Only page reads happen here.  Nothing is submitted, and the raw markup never
leaves this module: rows carry the fields the academics models need.
"""
from __future__ import annotations

from collections import Counter
from datetime import date, timedelta
import hashlib
import html as html_lib
import re

from .. import source_state
from .errors import AcademicsError

VERSION = 'registrar-read-v1'

# Portal applications (info.tsinghua.edu.cn yyfwid) and their registrar pages.
TIMETABLE = {'roaming_id': '287C0C6D90ABB364CD5FDF1495199962',
             'landing_url': 'http://zhjw.cic.tsinghua.edu.cn/j_acegi_login.do?url=%2Fportal3rd.do&url=%2Fportal3rd.do&m=bks_yjkbSearch',
             'source_url': 'https://zhjw.cic.tsinghua.edu.cn/portal3rd.do?m=bks_yjkbSearch'}
EXAMS = {'roaming_id': '81008AA5A89C20D5BDBBDF719D5F0A94',
         'landing_url': 'http://zhjw.cic.tsinghua.edu.cn/j_acegi_login.do?url=%2Fjxmh.do&m=bks_ksSearch',
         'source_url': 'https://zhjw.cic.tsinghua.edu.cn/jxmh.do?m=bks_ksSearch'}
GRADES = {'roaming_id': '0A4DFABA3A5876334F71F94654FCC4A8',
          'landing_url': 'http://zhjw.cic.tsinghua.edu.cn/j_acegi_login.do?url=%2Fcj.cjCjbAll.do&m=bks_yxkccj',
          'source_url': 'https://zhjw.cic.tsinghua.edu.cn/cj.cjCjbAll.do?m=bks_yxkccj'}

# Tsinghua's published class-period times (大节).  They are the school's
# timetable convention, not a value the timetable page itself prints.
PERIOD_TIMES = {
    1: ('08:00', '09:35'), 2: ('09:50', '12:15'), 3: ('13:30', '15:05'),
    4: ('15:20', '16:55'), 5: ('17:05', '18:40'), 6: ('19:20', '21:45'),
}
TEACHING_WEEKS = 16
SLOTS = {'上午': 'MORNING', '下午': 'AFTERNOON', '晚上': 'EVENING'}

_TAG = re.compile(r'<[^>]+>')
_SPACE = re.compile(r'\s+')
_SCRIPT = re.compile(r'<script\b.*?</script>', re.S | re.I)
_COURSE_NO = re.compile(r'^[0-9A-Za-z]{5,12}$')


def _cell(fragment: str) -> str:
    text = _TAG.sub('', _SCRIPT.sub('', fragment or ''))
    text = _SPACE.sub(' ', html_lib.unescape(text)).strip()
    # Some registrar cells append scripted bookkeeping after the value.
    return re.sub(r'\s*vpn_eval\(.*$', '', text).strip()


def _table_rows(markup: str):
    for row in re.findall(r'<tr\b[^>]*>(.*?)</tr>', markup or '', re.S | re.I):
        yield [_cell(cell) for cell in re.findall(r'<t[dh]\b[^>]*>(.*?)</t[dh]>', row, re.S | re.I)]


def _require_header(markup, header, code):
    rows = list(_table_rows(markup))
    for index, row in enumerate(rows):
        if row[:len(header)] == list(header):
            return rows[index + 1:]
    raise AcademicsError('ACADEMICS_SOURCE_SHAPE_CHANGED', code)


# -- week text ---------------------------------------------------------------
def parse_week_text(text: str, teaching_weeks: int = TEACHING_WEEKS):
    """Registrar week text → (weeks, parity, warnings).  Unknown text → no weeks."""
    value = _SPACE.sub('', str(text or ''))
    every = list(range(1, teaching_weeks + 1))
    half = teaching_weeks // 2
    table = {
        '全周': (every, 'ALL'),
        '前八周': (list(range(1, half + 1)), 'ALL'),
        '后八周': (list(range(half + 1, teaching_weeks + 1)), 'ALL'),
        '单周': ([w for w in every if w % 2], 'ODD'),
        '双周': ([w for w in every if not w % 2], 'EVEN'),
    }
    if value in table:
        weeks, parity = table[value]
        return weeks, parity, []
    match = re.fullmatch(r'第?((?:\d{1,2}(?:-\d{1,2})?,?)+)周', value)
    if match:
        weeks = set()
        for part in filter(None, match.group(1).split(',')):
            start, _, end = part.partition('-')
            start, end = int(start), int(end or start)
            if not 1 <= start <= end <= 30:
                return [], 'ALL', ['WEEK_TEXT_UNRECOGNISED']
            weeks.update(range(start, end + 1))
        return sorted(weeks), 'ALL', []
    return [], 'ALL', ['WEEK_TEXT_UNRECOGNISED']


def _teaching_weeks(semester):
    """Teaching weeks: 16 in autumn/spring, the term length in summer."""
    sid = str((semester or {}).get('semester_id') or '')
    if not sid.endswith('-3'):
        return TEACHING_WEEKS
    try:
        start = date.fromisoformat(semester['starts_on'])
        end = date.fromisoformat(semester['ends_on'])
    except (KeyError, TypeError, ValueError):
        return TEACHING_WEEKS
    return max(1, min(TEACHING_WEEKS, (end - start).days // 7 + 1))


# -- timetable ---------------------------------------------------------------
_BLOCK_SPLIT = re.compile(r'strHTML\s*=\s*"";\s*strHTML1\s*=\s*"";')


def parse_timetable(markup: str, semester_id: str, teaching_weeks: int = TEACHING_WEEKS):
    """Weekly entries of the 一级课表 page (cells are filled by script blocks)."""
    if 'bks_ejkbSearch' not in (markup or '') and '一级课表' not in (markup or ''):
        raise AcademicsError('ACADEMICS_SOURCE_SHAPE_CHANGED', 'timetable')
    rows = []
    for block in _BLOCK_SPLIT.split(markup):
        cell = re.search(r"getElementById\('a(\d)_(\d)'\)", block)
        if not cell:
            continue
        period, weekday = int(cell.group(1)), int(cell.group(2))
        parts = [html_lib.unescape(p).strip() for p in re.findall(r'strHTML1\s*\+=\s*"；([^"]*)"', block)]
        title = re.search(r'nd\(\);\\">([^"<]*)', block)
        pid = re.search(r"p_id=([0-9A-Za-z]+);([0-9A-Za-z]+)", block)
        if not title or not 1 <= weekday <= 7 or period not in PERIOD_TIMES:
            raise AcademicsError('ACADEMICS_SOURCE_SHAPE_CHANGED', 'timetable.entry')
        attribute = next((p for p in parts if p in ('必修', '限选', '任选')), None)
        week_text = next((p for p in parts if p.endswith('周')), '')
        known = {attribute, week_text}
        others = [p for p in parts if p not in known]
        teacher = others[0] if others else None
        location = others[-1] if len(others) > 1 else None
        weeks, parity, warnings = parse_week_text(week_text, teaching_weeks)
        course_number = pid.group(2) if pid else None
        start, end = PERIOD_TIMES[period]
        rows.append({
            'entry_id': f'{semester_id}:{course_number or "x"}:{weekday}:{period}',
            'semester': semester_id,
            'title': html_lib.unescape(title.group(1)).strip(),
            'course_number': course_number,
            'teacher_names': [teacher] if teacher else [],
            'course_attribute': attribute,
            'weekday': weekday,
            'periods': [period],
            'weeks': weeks,
            'parity': parity,
            'week_text': week_text or None,
            'location': location,
            'period_times': {'start': start, 'end': end, 'source': 'TSINGHUA_PERIOD_TABLE'},
            'parse_warnings': warnings,
        })
    # One course may fill a cell twice (first and second half in different
    # rooms).  Those entries need their own ids, or they collide downstream.
    repeated = {key for key, count in Counter(row['entry_id'] for row in rows).items() if count > 1}
    for row in rows:
        if row['entry_id'] in repeated:
            row['entry_id'] += ':' + hashlib.sha256((row['week_text'] or '').encode('utf-8')).hexdigest()[:8]
    return rows


# -- exams -------------------------------------------------------------------
EXAM_HEADER = ('开课系', '课程号', '课序号', '课程名', '课程分类', '教师', '人数', '考试日期', '考场')


def _exam_year(semester_id: str, month: int) -> int | None:
    match = re.fullmatch(r'(\d{4})-(\d{4})-([123])', semester_id or '')
    if not match:
        return None
    first, second, term = int(match.group(1)), int(match.group(2)), match.group(3)
    if term == '1':
        return first if month >= 8 else second
    return second


def parse_exam_date(text: str, semester_id: str):
    """'01.14四 下午' → ('2027-01-14', 'AFTERNOON'); unknown shape → (None, None)."""
    match = re.match(r'^\s*(\d{1,2})\.(\d{1,2})\s*[一二三四五六日天]?\s*(上午|下午|晚上)?', text or '')
    if not match:
        return None, None
    month, day = int(match.group(1)), int(match.group(2))
    year = _exam_year(semester_id, month)
    try:
        value = date(year, month, day).isoformat() if year else None
    except ValueError:
        value = None
    return value, SLOTS.get(match.group(3) or '')


def parse_exams(markup: str, semester_id: str, courses):
    """The student's exams from the school-wide list.

    ``courses`` is the timetable: {course_number: set(teacher names)}.  A
    course number with several listed sections keeps only the sections whose
    teacher matches; if none match, every section is kept with a warning.
    """
    rows = [row for row in _require_header(markup, EXAM_HEADER, 'exams') if len(row) == len(EXAM_HEADER)]
    by_course = {}
    for row in rows:
        if row[1] in courses:
            by_course.setdefault(row[1], []).append(row)
    out = []
    for number, candidates in sorted(by_course.items()):
        teachers = courses[number]
        chosen = [row for row in candidates if teachers and any(t and t in row[5] for t in teachers)]
        warnings = []
        if not chosen:
            chosen = candidates
            if len(candidates) > 1:
                warnings.append('EXAM_SECTION_UNRESOLVED')
        # One sitting split over several rooms is listed once per room; the
        # page does not say which room is the student's.
        sittings = {}
        for row in chosen:
            sittings.setdefault(row[7], []).append(row)
        for when, group in sorted(sittings.items()):
            row = group[0]
            indexes = list(dict.fromkeys(r[2] for r in group if r[2]))
            index = '+'.join(indexes) or 'x'
            exam_date, slot = parse_exam_date(when, semester_id)
            rooms = [r[8] for r in group if r[8]]
            out.append({
                'exam_id': f'{semester_id}:{number}:{index}:{exam_date or "undated"}:{slot or "x"}',
                'semester': semester_id,
                'course_number': number,
                'course_index': indexes[0] if len(indexes) == 1 else None,
                'course_indexes': indexes,
                'title': row[3],
                'teacher': row[5] or None,
                'date': exam_date,
                'time_slot': slot,
                'date_text': when,
                'location': ' / '.join(dict.fromkeys(rooms)) or None,
                'rooms': list(dict.fromkeys(rooms)),
                'department': row[0] or None,
                'parse_warnings': warnings + ([] if exam_date else ['EXAM_DATE_UNPARSED'])
                                  + (['EXAM_ROOM_UNRESOLVED'] if len(set(rooms)) > 1 else [])
                                  + (['EXAM_SECTION_UNRESOLVED'] if len(indexes) > 1 and 'EXAM_SECTION_UNRESOLVED' not in warnings else []),
            })
    return out, len(rows)


# -- grades ------------------------------------------------------------------
GRADE_HEADER = ('课程号', '课序号', '课程名', '学分', '学时', '成绩', '绩点', '替代课程',
                '课程属性', '特殊课程标志', '学年学期', '考试时间')
_LETTER = re.compile(r'^(?:A\+|A-|A|B\+|B-|B|C\+|C-|C|D\+|D|F)$')


def _number(text):
    try:
        return float(text) if re.fullmatch(r'\d{1,3}(?:\.\d+)?', text or '') else None
    except ValueError:
        return None


def parse_grades(markup: str):
    rows = [row for row in _require_header(markup, GRADE_HEADER, 'grades') if len(row) == len(GRADE_HEADER)]
    out = []
    for row in rows:
        number, index, title, credits, hours, grade, points, _, attribute, special, semester, exam_time = row
        if not _COURSE_NO.fullmatch(number or ''):
            continue
        record = {
            'grade_id': f'{semester}:{number}:{index}',
            'semester': semester,
            'course_number': number,
            'course_index': index,
            'title': title,
            'credits': _number(credits),
            'grade_points': _number(points),
            'course_attribute': (attribute.split(' ')[0] or None) if attribute else None,
            'special_flag': special or None,
        }
        numeric = _number(grade)
        if numeric is not None:
            record.update(grade_value=numeric, grade_scale='numeric_100')
        elif grade in ('P', 'F') and _number(points) is None:
            record.update(grade_text=grade, grade_scale='pass_fail')
        elif _LETTER.fullmatch(grade or ''):
            record.update(grade_text=grade, grade_scale='grade_level')
        elif grade:
            record.update(grade_text=grade[:80])
        else:
            record['unpublished'] = True
        out.append(record)
    return out


# -- transport ---------------------------------------------------------------
_AUTH_CODES = {'AUTH_REQUIRED', 'LOGIN_REQUIRED', 'AuthenticationRequired', 'SESSION_EXPIRED',
               'TWO_FACTOR_REQUIRED', 'CREDENTIALS_REQUIRED'}


def _source_error(error):
    """Keep the error's code only; its message may quote a URL or a page."""
    if isinstance(error, AcademicsError):
        return error
    code = str(getattr(error, 'code', '') or type(error).__name__)
    detail = code if re.fullmatch(r'[A-Za-z0-9_]{1,60}', code) else 'source'
    if code in _AUTH_CODES:
        return AcademicsError('ACADEMICS_AUTH_REQUIRED', detail)
    return AcademicsError('ACADEMICS_SOURCE_UNAVAILABLE', detail)


class RegistrarTransport:
    """Live read of the three registrar pages for one signed-in account."""

    production = True
    synthetic = False

    def __init__(self, owner):
        self.owner = owner

    def _page(self, spec):
        try:
            result = self.owner.bridge('read', roaming_id=spec['roaming_id'],
                                       landing_url=spec['landing_url'], html=True)
        except Exception as error:  # noqa: BLE001 - only the code is kept
            raise _source_error(error) from None
        status = result.get('status')
        if status in ('AUTH_REQUIRED', 'LOGIN_REQUIRED'):
            raise AcademicsError('ACADEMICS_AUTH_REQUIRED', 'registrar')
        markup = result.get('html')
        if status != 'PAGE_READ_VERIFIED' or not isinstance(markup, str):
            raise AcademicsError('ACADEMICS_SOURCE_UNAVAILABLE', str(status or 'registrar'))
        return markup

    def _learn(self, name, args):
        try:
            return self.owner.learning_call(name, args)
        except Exception as error:  # noqa: BLE001 - only the code is kept
            raise _source_error(error) from None

    def semesters(self):
        raw = self._learn('query_learning', {'operation': 'semesters', 'parameters': {}})
        rows = []
        for item in raw.get('items') or ():
            if not isinstance(item, dict) or not item.get('id'):
                continue
            rows.append({'semester_id': item['id'], 'title': item.get('title') or item['id'],
                         'current': item.get('current') is True,
                         **({'starts_on': item['starts_on'], 'ends_on': item['ends_on']}
                            if item.get('starts_on') and item.get('ends_on') else {})})
        return rows

    def courses(self, semester_id):
        raw = self._learn('list_courses', {'semester': semester_id})
        return [{'course_id': c.get('id'), 'title': c.get('name')}
                for c in raw.get('courses') or () if isinstance(c, dict) and c.get('id') and c.get('name')]

    def read(self, capability, parameters):
        checked = source_state.now_iso()
        semesters = self.semesters()
        current = next((row for row in semesters if row.get('current')), None)
        requested = parameters.get('semester')
        all_terms = capability == 'grades' and requested == 'ALL'
        if capability in ('timetable', 'exams') and requested not in (None, (current or {}).get('semester_id')):
            # The registrar pages show the current term only.
            raise AcademicsError('ACADEMICS_INVALID_SEMESTER', 'CURRENT_TERM_ONLY')
        target = current if requested in (None, 'ALL') else next(
            (row for row in semesters if row['semester_id'] == requested), None)
        semester_id = (target or {}).get('semester_id') or requested
        courses = self.courses(semester_id) if semester_id and not all_terms else []
        warnings, coverage, upstream = [], {'declared': True, 'complete': True}, None
        if capability == 'timetable':
            rows = parse_timetable(self._page(TIMETABLE), semester_id, _teaching_weeks(target))
            url = TIMETABLE['source_url']
            upstream = len(rows)
        elif capability == 'exams':
            timetable = parse_timetable(self._page(TIMETABLE), semester_id, _teaching_weeks(target))
            enrolled = {}
            for row in timetable:
                if row.get('course_number'):
                    enrolled.setdefault(row['course_number'], set()).update(row['teacher_names'])
            rows, upstream = parse_exams(self._page(EXAMS), semester_id, enrolled)
            url = EXAMS['source_url']
            # Only registrar-arranged exams are listed; in-class or
            # department-run assessments are outside this source.
            coverage = {'declared': True, 'complete': False}
            warnings.append('EXAM_COVERAGE_REGISTRAR_ARRANGED_ONLY')
        else:
            rows = parse_grades(self._page(GRADES))
            url = GRADES['source_url']
            upstream = len(rows)
            if all_terms:
                for row in rows:
                    if row['semester'] and not any(s['semester_id'] == row['semester'] for s in semesters):
                        semesters.append({'semester_id': row['semester'], 'title': row['semester'], 'current': False})
        return {
            'production': True,
            'pages': [{'number': 1, 'rows': rows}],
            'semesters': semesters,
            'courses': courses,
            'course_source_id': 'learn.courses',
            'coverage': coverage,
            'warnings': warnings,
            'url': url,
            'checked_at': checked,
            'upstream_total': upstream,
            'adapter_version': VERSION,
            'all_semesters': all_terms,
        }


__all__ = ['RegistrarTransport', 'VERSION', 'parse_exam_date', 'parse_exams',
           'parse_grades', 'parse_timetable', 'parse_week_text']
