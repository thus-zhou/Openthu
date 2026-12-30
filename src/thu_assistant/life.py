"""Campus-life reads: news, dorm electricity, campus network, card, cloud drive.

Every operation is a read through the gateway: page reads (``read``), the
campus card's three read-only JSON endpoints (``card``) and the cloud drive's
library/directory listing API.  Nothing here recharges, pays, reports a card
lost, takes a device offline or writes a file.

Results follow the usual query shape (status, source, checked_at, items,
complete, warnings) so they pass through ``query_service`` like other reads.
Personal identifiers on the pages (student number, name, phone) are not
copied into results.
"""
from __future__ import annotations

from datetime import date, timedelta
import html as html_lib
import re
from urllib.parse import quote

from . import source_state
from .bridge import CampusError

VERSION = 'campus-life-read-v1'
SERVICE = 'life'

NEWS_COLUMNS = {
    'all': 'all',
    'academic': 'LM_JWGG',     # 教务通知
    'office': 'LM_BGTG',       # 办公通知
    'important': 'LM_ZYGG',    # 重要公告
}
NEWS_URL = ('https://info.tsinghua.edu.cn/b/info/xxfb_fg/xnzx/template/more'
            '?oType=xs&lydw=&lmid={column}&currentPage={page}&length={length}')
ELECTRICITY_URL = 'http://myhome.tsinghua.edu.cn/Netweb_List/Netweb_Home_electricity_Detail.aspx'
NETWORK_PORTAL_ID = '66D157166A3E5EEB3C558B66803B2929'
CLOUD_REPOS_URL = 'https://cloud.tsinghua.edu.cn/api/v2.1/repos/?type=mine'
CLOUD_DIR_URL = 'https://cloud.tsinghua.edu.cn/api/v2.1/repos/{repo}/dir/?p={path}'

_TAG = re.compile(r'<[^>]+>')
_SPACE = re.compile(r'\s+')
_SCRIPT = re.compile(r'<(script|style)\b.*?</\1>', re.S | re.I)
_REPO_ID = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')


def _schema(properties=None, required=()):
    return {'type': 'object', 'properties': dict(properties or {}),
            'required': list(required), 'additionalProperties': False}


OPERATIONS = {
    'news': {
        'title': '校内新闻与通知（info 门户）',
        'schema': _schema({
            'column': {'type': 'string', 'enum': sorted(NEWS_COLUMNS),
                       'description': 'all 全部 / academic 教务通知 / office 办公通知 / important 重要公告'},
            'page': {'type': 'integer', 'minimum': 1, 'maximum': 50},
            'limit': {'type': 'integer', 'minimum': 1, 'maximum': 50}}),
    },
    'electricity': {
        'title': '宿舍剩余电量（学生社区）',
        'schema': _schema(),
    },
    'network': {
        'title': '校园网账号：在线设备与本月流量（usereg 自服务）',
        'schema': _schema(),
    },
    'card_balance': {
        'title': '校园卡余额与状态',
        'schema': _schema(),
    },
    'card_transactions': {
        'title': '校园卡交易记录',
        'schema': _schema({
            'start': {'type': 'string', 'pattern': r'^\d{4}-\d{2}-\d{2}$'},
            'end': {'type': 'string', 'pattern': r'^\d{4}-\d{2}-\d{2}$'},
            'limit': {'type': 'integer', 'minimum': 1, 'maximum': 500}}),
    },
    'cloud_libraries': {
        'title': '清华云盘：我的资料库',
        'schema': _schema(),
    },
    'cloud_files': {
        'title': '清华云盘：资料库目录列表',
        'schema': _schema({
            'library_id': {'type': 'string', 'pattern': _REPO_ID.pattern},
            'path': {'type': 'string', 'maxLength': 500}}, required=('library_id',)),
    },
}


def operation_schemas():
    return {name: dict(spec['schema']) for name, spec in OPERATIONS.items()}


# -- parsing (pure) -----------------------------------------------------------
def _text(fragment):
    value = _TAG.sub(' ', _SCRIPT.sub(' ', fragment or ''))
    return _SPACE.sub(' ', html_lib.unescape(value)).strip()


def _rows(markup):
    for row in re.findall(r'<tr\b[^>]*>(.*?)</tr>', markup or '', re.S | re.I):
        yield [_text(cell) for cell in re.findall(r'<t[dh]\b[^>]*>(.*?)</t[dh]>', row, re.S | re.I)]


def _number(value):
    match = re.search(r'-?\d+(?:\.\d+)?', str(value or ''))
    return float(match.group(0)) if match else None


def parse_news(payload):
    data = payload.get('object') if isinstance(payload, dict) else None
    rows = data.get('dataList') if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise CampusError('LIFE_SOURCE_SHAPE_CHANGED')
    items = []
    for row in rows:
        if not isinstance(row, dict) or not row.get('xxid'):
            continue
        link = str(row.get('url') or '')
        items.append({
            'id': str(row['xxid'])[:80],
            'title': str(row.get('bt_show') or row.get('bt') or '')[:300],
            'published_at': str(row.get('time') or '')[:20] or None,
            'publisher': str(row.get('dwmc_show') or row.get('dwmc') or '')[:120] or None,
            'column': str(row.get('lmmc_show') or row.get('lmmc') or '')[:60] or None,
            'url': ('https://info.tsinghua.edu.cn' + link) if link.startswith('/') else None,
        })
    return items


def parse_electricity(markup):
    text = _text(markup)
    remaining = re.search(r'剩余电量\s*[：:]\s*(-?\d+(?:\.\d+)?)\s*度', text)
    if not remaining:
        raise CampusError('LIFE_SOURCE_SHAPE_CHANGED')
    read_at = re.search(r'抄表时间\s*[：:]\s*(\d{4}/\d{1,2}/\d{1,2}\s+\d{1,2}:\d{2}(?::\d{2})?)', text)
    building = re.search(r'当前楼号\s*[：:]\s*(\S+)', text)
    room = re.search(r'当前房间\s*[：:]\s*(\S+)', text)
    return {
        'remaining_kwh': float(remaining.group(1)),
        'meter_read_at': read_at.group(1) if read_at else None,
        'building': building.group(1) if building else None,
        'room': room.group(1) if room else None,
    }


def parse_network(markup):
    rows = list(_rows(markup))
    devices, usage = [], None
    for index, row in enumerate(rows):
        if row[:2] == ['IP地址', 'IPv6地址']:
            header = row
            for data in rows[index + 1:]:
                if len(data) < 5 or not re.fullmatch(r'[\d.]+', data[0] or ''):
                    break
                cell = dict(zip(header, data))
                devices.append({'ipv4': cell.get('IP地址'), 'ipv6': cell.get('IPv6地址') or None,
                                'online_since': cell.get('上线时间') or None,
                                'access_policy': cell.get('访问权限') or None,
                                'mac': cell.get('MAC地址') or None})
        if row[:2] == ['计费组名称', '已用流量'] and index + 1 < len(rows):
            cell = dict(zip(row, rows[index + 1]))
            usage = {'billing_group': cell.get('计费组名称') or None,
                     'used_traffic': cell.get('已用流量') or None,
                     'used_time': cell.get('已用时长') or None,
                     'balance_yuan': _number(cell.get('计费组余额')),
                     'settlement_date': cell.get('结算日期') or None}
    if usage is None and not devices:
        raise CampusError('LIFE_SOURCE_SHAPE_CHANGED')
    return {'devices': devices, 'usage': usage}


def parse_cloud_repos(payload):
    repos = payload.get('repos') if isinstance(payload, dict) else None
    if not isinstance(repos, list):
        raise CampusError('LIFE_SOURCE_SHAPE_CHANGED')
    return [{'library_id': str(r.get('repo_id') or ''), 'name': str(r.get('repo_name') or '')[:300],
             'size_bytes': r.get('size') if isinstance(r.get('size'), int) else None,
             'modified_at': str(r.get('last_modified') or '')[:40] or None,
             'encrypted': bool(r.get('encrypted')), 'permission': str(r.get('permission') or '') or None}
            for r in repos if isinstance(r, dict) and r.get('repo_id')]


def parse_cloud_dir(payload):
    rows = payload.get('dirent_list') if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise CampusError('LIFE_SOURCE_SHAPE_CHANGED')
    out = []
    for row in rows:
        if not isinstance(row, dict) or not row.get('name'):
            continue
        out.append({'name': str(row['name'])[:300], 'kind': 'folder' if row.get('type') == 'dir' else 'file',
                    'size_bytes': row.get('size') if isinstance(row.get('size'), int) else None,
                    'modified_at': row.get('mtime') if isinstance(row.get('mtime'), (int, str)) else None,
                    'path': str(row.get('parent_dir') or '/') + str(row['name'])})
    return out


# -- reads ----------------------------------------------------------------------
def _result(operation, url, items, *, data=None, warnings=(), complete=True, checked=None):
    checked = checked or source_state.now_iso()
    return {
        'status': 'OK' if items or data else 'EMPTY',
        'source': {'service_id': SERVICE, 'operation': operation, 'url': url,
                   'adapter_version': VERSION},
        'checked_at': checked,
        'query_time': checked,
        'verification_level': 'BUSINESS_READ',
        'source_complete': complete,
        'complete': complete,
        'snapshot_complete': True,
        'next_cursor': None,
        'items': items,
        'data': data,
        'total_items': len(items),
        'warnings': list(warnings),
        'missing_pages': [],
    }


def _validate(operation, parameters):
    if operation not in OPERATIONS:
        raise CampusError('UNREGISTERED_QUERY_OPERATION')
    if not isinstance(parameters, dict):
        raise CampusError('INVALID_ARGUMENTS')
    schema = OPERATIONS[operation]['schema']
    if set(parameters) - set(schema['properties']):
        raise CampusError('INVALID_ARGUMENTS')
    for key in schema['required']:
        if key not in parameters:
            raise CampusError('INVALID_ARGUMENTS')
    for key, value in parameters.items():
        rule = schema['properties'][key]
        if rule['type'] == 'integer':
            if type(value) is not int or not rule['minimum'] <= value <= rule['maximum']:
                raise CampusError('INVALID_ARGUMENTS')
        elif not isinstance(value, str) or len(value) > rule.get('maxLength', 200):
            raise CampusError('INVALID_ARGUMENTS')
        elif 'enum' in rule and value not in rule['enum']:
            raise CampusError('INVALID_ARGUMENTS')
        elif 'pattern' in rule and not re.fullmatch(rule['pattern'], value):
            raise CampusError('INVALID_ARGUMENTS')


def _page(owner, **arguments):
    result = owner.bridge('read', html=True, **arguments)
    status = result.get('status')
    if status == 'AUTH_REQUIRED':
        raise CampusError('AUTH_REQUIRED')
    if status not in ('PAGE_READ_VERIFIED', 'JSON_READ_VERIFIED'):
        raise CampusError('LIFE_SOURCE_UNAVAILABLE')
    return result


def query(owner, operation, parameters=None):
    parameters = {} if parameters is None else parameters
    _validate(operation, parameters)
    if operation == 'news':
        column = NEWS_COLUMNS[parameters.get('column', 'all')]
        url = NEWS_URL.format(column=column, page=parameters.get('page', 1),
                              length=parameters.get('limit', 20))
        items = parse_news(_page(owner, url=url).get('data'))
        return _result('news', url.split('?')[0], items,
                       warnings=['NEWS_WINDOW_ONLY'], complete=False)
    if operation == 'electricity':
        reading = parse_electricity(_page(owner, url=ELECTRICITY_URL).get('html') or '')
        return _result('electricity', ELECTRICITY_URL, [], data=reading)
    if operation == 'network':
        page = _page(owner, roaming_id=NETWORK_PORTAL_ID)
        parsed = parse_network(page.get('html') or '')
        return _result('network', 'https://usereg.tsinghua.edu.cn/home', parsed['devices'],
                       data={'usage': parsed['usage'], 'online_devices': len(parsed['devices'])})
    if operation == 'card_balance':
        card = owner.bridge('card', operation='info')
        data = {key: card.get(key) for key in ('balance_yuan', 'card_status', 'last_transaction_at',
                                                'daily_limit_yuan', 'single_limit_yuan', 'valid_until')}
        return _result('card_balance', 'https://card.tsinghua.edu.cn/', [], data=data)
    if operation == 'card_transactions':
        try:
            last = date.fromisoformat(parameters.get('end') or date.today().isoformat())
            first = (date.fromisoformat(parameters['start']) if parameters.get('start')
                     else last - timedelta(days=30))
        except (ValueError, OverflowError):
            raise CampusError('INVALID_ARGUMENTS') from None
        if not 0 <= (last - first).days <= 366:
            raise CampusError('CARD_INVALID_RANGE')
        start, end = first.isoformat(), last.isoformat()
        card = owner.bridge('card', operation='transactions', start=start, end=end)
        rows = [row for row in card.get('items') or () if isinstance(row, dict)]
        rows.sort(key=lambda row: str(row.get('time') or ''), reverse=True)
        limit = parameters.get('limit', 100)
        # The card system may hold more records than it returned.
        reported = card.get('total')
        total = max(len(rows), reported) if type(reported) is int else len(rows)
        result = _result('card_transactions', 'https://card.tsinghua.edu.cn/', rows[:limit],
                         data={'start': start, 'end': end, 'total': total},
                         warnings=['RESULT_LIMIT_REACHED'] if total > len(rows[:limit]) else [],
                         complete=total <= len(rows[:limit]))
        return result
    if operation == 'cloud_libraries':
        items = parse_cloud_repos(_page(owner, url=CLOUD_REPOS_URL).get('data'))
        return _result('cloud_libraries', CLOUD_REPOS_URL.split('?')[0], items)
    # cloud_files
    path = parameters.get('path') or '/'
    if not path.startswith('/') or '..' in path.split('/'):
        raise CampusError('INVALID_ARGUMENTS')
    url = CLOUD_DIR_URL.format(repo=parameters['library_id'], path=quote(path, safe='/'))
    items = parse_cloud_dir(_page(owner, url=url).get('data'))
    return _result('cloud_files', url.split('?')[0], items)


__all__ = ['OPERATIONS', 'SERVICE', 'VERSION', 'operation_schemas', 'parse_cloud_dir',
           'parse_cloud_repos', 'parse_electricity', 'parse_network', 'parse_news', 'query']
