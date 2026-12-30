"""Campus-life reads (offline): parsers, parameter checks and routing."""
from __future__ import annotations

import pytest

from thu_assistant import life
from thu_assistant.bridge import CampusError

ELECTRICITY = ('<html><body><span>当前学号：</span>[REDACTED] <span>当前楼号：</span>一号楼 '
               '<span>当前房间：</span>101 <span>剩余电量：</span> 12.50 度 '
               '<span>抄表时间：</span>2026/12/10 7:24:39</body></html>')

NETWORK = (
    '<table><tr><th>IP地址</th><th>IPv6地址</th><th>上线时间</th><th>访问权限</th><th>MAC地址</th><th>操作</th></tr>'
    '<tr><td>192.0.2.1</td><td>2001:db8::1</td><td>2026-12-01 00:20:12</td><td>有线</td>'
    '<td>00-11-22-33-44-55</td><td>下线</td></tr></table>'
    '<table><tr><th>计费组名称</th><th>已用流量</th><th>已用时长</th><th>计费组余额</th><th>结算日期</th></tr>'
    '<tr><td>学生</td><td>2.5G</td><td>10时</td><td>0.00</td><td>2027-01-01</td></tr></table>'
)


class Owner:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def bridge(self, command, **arguments):
        self.calls.append((command, arguments))
        return self.responses[command]


def test_electricity_reads_the_remaining_kwh_without_personal_ids():
    reading = life.parse_electricity(ELECTRICITY)
    assert reading == {'remaining_kwh': 12.5, 'meter_read_at': '2026/12/10 7:24:39',
                       'building': '一号楼', 'room': '101'}


def test_network_reads_devices_and_usage():
    parsed = life.parse_network(NETWORK)
    assert parsed['devices'][0]['ipv4'] == '192.0.2.1'
    assert parsed['usage']['used_traffic'] == '2.5G' and parsed['usage']['balance_yuan'] == 0.0


def test_news_keeps_title_time_publisher_and_absolute_url():
    items = life.parse_news({'object': {'dataList': [
        {'xxid': 'abc', 'bt': '通知', 'time': '2026-12-10 10:00', 'dwmc': '教务处',
         'lmmc': '教务通知', 'url': '/f/info/x?xxid=abc'}]}})
    assert items == [{'id': 'abc', 'title': '通知', 'published_at': '2026-12-10 10:00',
                      'publisher': '教务处', 'column': '教务通知',
                      'url': 'https://info.tsinghua.edu.cn/f/info/x?xxid=abc'}]


@pytest.mark.parametrize('parser,value', [
    (life.parse_electricity, '<html>登录</html>'),
    (life.parse_network, '<html></html>'),
    (life.parse_news, {'object': {}}),
    (life.parse_cloud_repos, {}),
    (life.parse_cloud_dir, []),
])
def test_unexpected_pages_are_shape_changes(parser, value):
    with pytest.raises(CampusError) as caught:
        parser(value)
    assert caught.value.code == 'LIFE_SOURCE_SHAPE_CHANGED'


@pytest.mark.parametrize('operation,parameters', [
    ('news', {'url': 'https://example.invalid/'}),
    ('news', {'column': 'secret'}),
    ('news', {'limit': 0}),
    ('card_transactions', {'start': '2026/12/01'}),
    ('card_transactions', {'end': '2026-02-30'}),
    ('card_transactions', {'start': '2026-13-01', 'end': '2026-12-01'}),
    ('card_transactions', {'start': '2026-12-02', 'end': '2026-12-01'}),
    ('cloud_files', {}),
    ('cloud_files', {'library_id': '../etc'}),
    ('recharge', {}),
])
def test_unregistered_parameters_and_operations_are_rejected(operation, parameters):
    owner = Owner({})
    with pytest.raises(CampusError):
        life.query(owner, operation, parameters)
    assert owner.calls == []


def test_cloud_path_cannot_climb_out_of_the_library():
    owner = Owner({})
    with pytest.raises(CampusError):
        life.query(owner, 'cloud_files', {'library_id': '00000000-0000-0000-0000-000000000000',
                                          'path': '/a/../../b'})
    assert owner.calls == []


def test_card_transactions_are_limited_and_newest_first():
    rows = [{'id': str(n), 'time': f'2026-12-{n:02d} 12:00:00', 'amount_yuan': -1.0} for n in range(1, 6)]
    owner = Owner({'card': {'status': 'CARD_READ_VERIFIED', 'items': rows}})
    result = life.query(owner, 'card_transactions', {'start': '2026-12-01', 'end': '2026-12-10', 'limit': 2})
    assert [row['id'] for row in result['items']] == ['5', '4']
    assert result['complete'] is False and 'RESULT_LIMIT_REACHED' in result['warnings']
    assert owner.calls == [('card', {'operation': 'transactions', 'start': '2026-12-01', 'end': '2026-12-10'})]


def test_card_transactions_the_card_system_withheld_are_not_called_complete():
    owner = Owner({'card': {'status': 'CARD_READ_VERIFIED', 'items': [{'id': '1'}], 'total': 50}})
    result = life.query(owner, 'card_transactions', {'start': '2026-12-01', 'end': '2026-12-10'})
    assert result['data']['total'] == 50
    assert result['complete'] is False and 'RESULT_LIMIT_REACHED' in result['warnings']


def test_card_balance_uses_only_the_read_command():
    owner = Owner({'card': {'status': 'CARD_READ_VERIFIED', 'balance_yuan': 10.5, 'card_status': '1'}})
    result = life.query(owner, 'card_balance', {})
    assert result['data']['balance_yuan'] == 10.5
    assert owner.calls == [('card', {'operation': 'info'})]


def test_every_operation_is_registered_read_only():
    from thu_assistant import queries
    from thu_assistant.facade import registry

    entries, _ = registry.registrations(registry.Providers(), service_ids=[],
                                        describe=queries.describe, env={})
    entries = [entry for entry in entries if entry.service_id == life.SERVICE]
    assert {entry.operation for entry in entries} == set(life.OPERATIONS)
    assert all(entry.kind == 'READ' and entry.executable and not entry.prepare_allowed for entry in entries)
