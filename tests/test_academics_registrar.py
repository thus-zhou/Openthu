"""Registrar page parsing and the production academics entry (offline).

Pages here are small synthetic copies of the registrar markup shapes; no live
request is made and no real student data is used.
"""
from __future__ import annotations

import pytest

from thu_assistant.academics import AcademicsError, production_query
from thu_assistant.academics import registrar
from thu_assistant.academics.registrar import (
    parse_exam_date, parse_exams, parse_grades, parse_timetable, parse_week_text,
)

SEMESTER = '2026-2027-1'


def _entry(cell, teacher, attribute, weeks, room, pid, title):
    parts = ''.join(f'strHTML1 += "；{part}";\n' for part in (teacher, attribute, weeks) if part)
    parts += f'strHTML1 +="；{room}"\n' if room else ''
    return (
        'strHTML="";\n  strHTML1 = "";\n' + parts +
        'if(strHTML1 != "") { strHTML1 = "(" + strHTML1.substr(1) + ")"; }\n'
        f"strHTML += \"<a class='mainHref' href='js.vjsKcbBs.do?m=showToXs&p_id={pid}' target='_blank'>\";\n"
        'strHTML += "<span onmouseover=\\"return overlib(\'" + strHTML1 + "\');\\" '
        f'onmouseout=\\"return nd();\\">{title}";\n'
        'strHTML += "</span>";\n'
        f"document.getElementById('{cell}').innerHTML += strHTML+\"<br>\";\n"
    )


TIMETABLE = (
    '<p>一级课表</p><a href="portal3rd.do?m=bks_ejkbSearch">二级课表</a><script>\n'
    + _entry('a1_5', '王老师', '任选', '全周', '六教6A101', '1000000001;00000001', '示例课程甲')
    + _entry('a3_2', '李老师', '必修', '前八周', '四教4101', '1000000002;00000002', '示例课程乙')
    + _entry('a6_7', '赵老师', '', '第3-5周', '', '1000000003;00000003', '示例课程丙')
    + '</script>'
)

EXAMS = (
    '<table><tr><th>开课系</th><th>课程号</th><th>课序号</th><th>课程名</th><th>课程分类</th>'
    '<th>教师</th><th>人数</th><th>考试日期</th><th>考场</th></tr>'
    '<tr><td>某系</td><td>00000001</td><td>0</td><td>示例课程甲</td><td>本科</td><td>王老师</td>'
    '<td>30</td><td>01.14四 下午</td><td>六教6A201</td></tr>'
    '<tr><td>某系</td><td>00000002</td><td>1</td><td>示例课程乙</td><td>本科</td><td>李老师</td>'
    '<td>80</td><td>01.10日 上午</td><td>六教6A202</td></tr>'
    '<tr><td>某系</td><td>00000002</td><td>2</td><td>示例课程乙</td><td>本科</td><td>李老师</td>'
    '<td>80</td><td>01.10日 上午</td><td>六教6A203</td></tr>'
    '<tr><td>某系</td><td>00000002</td><td>3</td><td>示例课程乙</td><td>本科</td><td>别的老师</td>'
    '<td>80</td><td>01.11一 晚上</td><td>六教6A204</td></tr>'
    '<tr><td>某系</td><td>99999999</td><td>0</td><td>别人的课</td><td>本科</td><td>某老师</td>'
    '<td>10</td><td>01.12二 上午</td><td>一教101</td></tr>'
    '</table>'
)

GRADE_HEADER = ''.join(f'<th>{name}</th>' for name in registrar.GRADE_HEADER)


def _grade(number, index, title, credits, grade, points, attribute, term):
    cells = [number, index, title, credits, '32', grade, points, '', attribute, '', term, '']
    return '<tr>' + ''.join(f'<td>{cell}</td>' for cell in cells) + '</tr>'


GRADES = (
    '<table><tr>' + GRADE_HEADER + '</tr>'
    + _grade('00000001', '0', '示例课程甲', '2', 'A-', '3.7',
             '必修 <script>vpn_eval((function(){ return 1; }))</script>', '2025-2026-1')
    + _grade('00000002', '1', '示例课程乙', '1', 'P', 'N/A', '任选', '2025-2026-1')
    + _grade('00000003', '0', '示例课程丙', '3', '92', '4.0', '限选', '2025-2026-2')
    + _grade('00000004', '0', '示例课程丁', '2', 'W', 'N/A', '任选', '2025-2026-2')
    + _grade('00000005', '0', '示例课程戊', '2', '', '', '必修', '2025-2026-2')
    + '</table>'
)


# ---------------------------------------------------------------- week text

@pytest.mark.parametrize('text,weeks,parity', [
    ('全周', list(range(1, 17)), 'ALL'),
    ('前八周', list(range(1, 9)), 'ALL'),
    ('后八周', list(range(9, 17)), 'ALL'),
    ('单周', list(range(1, 17, 2)), 'ODD'),
    ('双周', list(range(2, 17, 2)), 'EVEN'),
    ('第3-5周', [3, 4, 5], 'ALL'),
    ('第1-2,7周', [1, 2, 7], 'ALL'),
])
def test_week_text_is_expanded_only_for_known_shapes(text, weeks, parity):
    assert parse_week_text(text) == (weeks, parity, [])


def test_unknown_week_text_keeps_no_weeks():
    assert parse_week_text('另行通知') == ([], 'ALL', ['WEEK_TEXT_UNRECOGNISED'])


# ---------------------------------------------------------------- timetable

def test_timetable_reads_cell_teacher_weeks_room_and_course_number():
    rows = parse_timetable(TIMETABLE, SEMESTER)
    assert [row['title'] for row in rows] == ['示例课程甲', '示例课程乙', '示例课程丙']
    first, second, third = rows
    assert (first['weekday'], first['periods']) == (5, [1])
    assert first['course_number'] == '00000001'
    assert first['teacher_names'] == ['王老师'] and first['location'] == '六教6A101'
    assert first['course_attribute'] == '任选'
    assert first['period_times'] == {'start': '08:00', 'end': '09:35', 'source': 'TSINGHUA_PERIOD_TABLE'}
    assert second['weeks'] == list(range(1, 9)) and (second['weekday'], second['periods']) == (2, [3])
    assert third['location'] is None and third['weeks'] == [3, 4, 5]
    assert len({row['entry_id'] for row in rows}) == 3


def test_a_page_without_the_timetable_marker_is_a_shape_change():
    with pytest.raises(AcademicsError) as caught:
        parse_timetable('<html>登录</html>', SEMESTER)
    assert caught.value.code == 'ACADEMICS_SOURCE_SHAPE_CHANGED'


# ---------------------------------------------------------------- exams

@pytest.mark.parametrize('text,semester,expected', [
    ('01.14四 下午', '2026-2027-1', ('2027-01-14', 'AFTERNOON')),
    ('12.28一 上午', '2026-2027-1', ('2026-12-28', 'MORNING')),
    ('06.20六 晚上', '2026-2027-2', ('2027-06-20', 'EVENING')),
    ('待定', '2026-2027-1', (None, None)),
])
def test_exam_dates_take_the_year_from_the_semester(text, semester, expected):
    assert parse_exam_date(text, semester) == expected


def test_exams_keep_only_the_students_courses_and_sections():
    courses = {'00000001': {'王老师'}, '00000002': {'李老师'}}
    rows, upstream = parse_exams(EXAMS, SEMESTER, courses)
    assert upstream == 5
    assert [row['course_number'] for row in rows] == ['00000001', '00000002']
    first, second = rows
    assert (first['date'], first['time_slot'], first['location']) == ('2027-01-14', 'AFTERNOON', '六教6A201')
    assert first['parse_warnings'] == []
    # Two sections of the same teacher share one sitting in two rooms; the
    # other teacher's section is not the student's.
    assert second['course_indexes'] == ['1', '2'] and second['rooms'] == ['六教6A202', '六教6A203']
    assert 'EXAM_ROOM_UNRESOLVED' in second['parse_warnings']
    assert 'EXAM_SECTION_UNRESOLVED' in second['parse_warnings']
    assert all(':' in row['exam_id'] and ' ' not in row['exam_id'] for row in rows)


def test_exam_page_without_the_header_is_a_shape_change():
    with pytest.raises(AcademicsError) as caught:
        parse_exams('<table><tr><td>x</td></tr></table>', SEMESTER, {})
    assert caught.value.code == 'ACADEMICS_SOURCE_SHAPE_CHANGED'


# ---------------------------------------------------------------- grades

def test_grades_map_scales_and_never_invent_a_value():
    rows = {row['course_number']: row for row in parse_grades(GRADES)}
    assert rows['00000001']['grade_text'] == 'A-' and rows['00000001']['grade_scale'] == 'grade_level'
    assert rows['00000001']['grade_points'] == 3.7
    assert rows['00000001']['course_attribute'] == '必修'
    assert rows['00000002']['grade_scale'] == 'pass_fail' and rows['00000002']['grade_points'] is None
    assert rows['00000003']['grade_value'] == 92.0 and rows['00000003']['grade_scale'] == 'numeric_100'
    assert rows['00000004']['grade_text'] == 'W' and 'grade_scale' not in rows['00000004']
    assert rows['00000005'].get('unpublished') is True and 'grade_value' not in rows['00000005']


# ---------------------------------------------------------------- facade entry

class FakeTransport:
    production = True
    synthetic = False

    def __init__(self):
        self.calls = []

    def read(self, capability, parameters):
        self.calls.append((capability, dict(parameters)))
        timetable = parse_timetable(TIMETABLE, SEMESTER)
        if capability == 'timetable':
            rows, coverage, warnings = timetable, {'declared': True, 'complete': True}, []
        elif capability == 'exams':
            enrolled = {}
            for row in timetable:
                enrolled.setdefault(row['course_number'], set()).update(row['teacher_names'])
            rows, _ = parse_exams(EXAMS, SEMESTER, enrolled)
            coverage, warnings = {'declared': True, 'complete': False}, ['EXAM_COVERAGE_REGISTRAR_ARRANGED_ONLY']
        else:
            rows, coverage, warnings = parse_grades(GRADES), {'declared': True, 'complete': True}, []
        semesters = [{'semester_id': SEMESTER, 'title': SEMESTER, 'current': True}]
        if capability == 'grades':
            semesters += [{'semester_id': term, 'title': term, 'current': False}
                          for term in ('2025-2026-1', '2025-2026-2')]
        return {'production': True, 'pages': [{'number': 1, 'rows': rows}],
                'semesters': semesters, 'courses': [], 'coverage': coverage,
                'warnings': warnings, 'url': 'https://zhjw.cic.tsinghua.edu.cn/x',
                'checked_at': '2026-12-10T12:00:00+08:00', 'upstream_total': len(rows),
                'all_semesters': capability == 'grades' and parameters.get('semester') == 'ALL'}


def test_timetable_query_returns_live_records_with_extra_fields():
    result = production_query(None, 'timetable', {}, transport=FakeTransport())
    assert result['status'] == 'OK' and result['synthetic'] is False
    assert result['implementation_state'] == 'AVAILABLE'
    assert result['verification_level'] == 'BUSINESS_READ'
    assert 'rehearsal' not in result
    item = result['items'][0]
    assert item['course_number'] == '00000001' and item['identity_state'] == 'STABLE'
    assert item['period_times']['start'] == '08:00'


def test_exam_query_is_partial_and_says_why():
    result = production_query(None, 'exams', {}, transport=FakeTransport())
    assert result['status'] == 'PARTIAL'
    assert 'EXAM_COVERAGE_REGISTRAR_ARRANGED_ONLY' in result['warnings']
    assert [item['date'] for item in result['items']] == ['2027-01-14', '2027-01-10']
    assert all(item['identity_state'] == 'STABLE' for item in result['items'])


def test_grade_query_requires_the_users_request():
    transport = FakeTransport()
    with pytest.raises(AcademicsError) as caught:
        production_query(None, 'grades', {}, transport=transport)
    assert caught.value.code == 'ACADEMICS_SENSITIVE_REQUEST_REQUIRED'
    with pytest.raises(AcademicsError):
        production_query(None, 'grades', {'user_requested_grades': False}, transport=transport)
    assert transport.calls == []


def test_grade_query_reads_every_semester_on_request():
    result = production_query(None, 'grades', {'semester': 'ALL', 'user_requested_grades': True},
                              transport=FakeTransport())
    assert result['status'] == 'OK' and len(result['items']) == 5
    assert {item['semester_id'] for item in result['items']} == {'2025-2026-1', '2025-2026-2'}
    assert all(item['identity_state'] == 'STABLE' for item in result['items'])


def test_production_query_rejects_unregistered_parameters():
    for parameters in ({'url': 'https://example.invalid/'}, {'user_requested_grades': True}):
        with pytest.raises(AcademicsError) as caught:
            production_query(None, 'timetable', parameters, transport=FakeTransport())
        assert caught.value.code == 'ACADEMICS_INVALID_ARGUMENTS'
    with pytest.raises(AcademicsError):
        production_query(None, 'exams', {'semester': 'ALL'}, transport=FakeTransport())


def test_transport_errors_keep_only_a_code():
    class Owner:
        def bridge(self, *args, **kwargs):
            raise RuntimeError('https://zhjw.cic.tsinghua.edu.cn/secret?ticket=abc')

    with pytest.raises(AcademicsError) as caught:
        registrar.RegistrarTransport(Owner())._page(registrar.TIMETABLE)
    assert caught.value.code == 'ACADEMICS_SOURCE_UNAVAILABLE'
    assert 'ticket' not in str(caught.value.as_error())


def test_one_course_twice_in_a_cell_keeps_both_halves_apart():
    markup = ('<p>一级课表</p><script>\n'
              + _entry('a1_5', '王老师', '任选', '前八周', '六教6A101', '1000000001;00000001', '示例课程甲')
              + _entry('a1_5', '王老师', '任选', '后八周', '六教6A202', '1000000001;00000001', '示例课程甲')
              + '</script>')

    class Transport(FakeTransport):
        def read(self, capability, parameters):
            return {**super().read(capability, parameters),
                    'pages': [{'number': 1, 'rows': parse_timetable(markup, SEMESTER)}]}

    result = production_query(None, 'timetable', {}, transport=Transport())
    assert {row['week_text']: row['location'] for row in result['items']} == {
        '前八周': '六教6A101', '后八周': '六教6A202'}
    assert 'SOURCE_RECORD_CONFLICT' not in result['warnings']
