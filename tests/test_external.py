from ipaddress import ip_address
from types import SimpleNamespace

import pytest

from thu_assistant import browser as browser_module
from thu_assistant import external
from thu_assistant.browser import BrowserManager, validate_url
from thu_assistant.gateway_client import CampusError

# First usable address of two RFC 1918 ranges, not anyone's real host.
PRIVATE = [f'https://{ip_address(n)}/' for n in (0xC0A80101, 0x0A000001)]


def test_public_https_sites_resolve_and_only_cnki_uses_the_campus_identity():
    assert external.resolve(url='https://example.com/a') == (None, 'https://example.com/a')
    assert external.resolve(url='https://kns.cnki.net/x') == ('cnki', 'https://kns.cnki.net/x')
    assert external.resolve(service_id='cnki') == ('cnki', 'https://www.cnki.net/')
    assert external.resolve(url='https://cnki.net.example.com/')[0] is None
    assert external.resolve(url='https://notcnki.net/')[0] is None


def test_campus_targets_keep_the_campus_path():
    assert external.resolve(url='https://learn.tsinghua.edu.cn/') is None
    assert external.resolve(url='http://zhjw.cic.tsinghua.edu.cn/') is None
    assert external.resolve(service_id='info') is None


@pytest.mark.parametrize('url', [
    'http://example.com/', 'https://localhost/', 'https://127.0.0.1/', 'https://127.1/', 'https://2130706433/',
    'https://0x7f000001/', *PRIVATE, 'https://169.254.169.254/', 'https://[::1]/',
    'https://router.lan/', 'https://intranet/', 'https://u:p@example.com/', 'https://example.com:8443/', 'file:///C:/x'])
def test_non_public_targets_are_refused(url):
    with pytest.raises(CampusError, match='NON_PUBLIC_HTTPS_URL'):
        external.resolve(url=url)


def test_external_requests_may_search_but_not_write_or_reach_the_local_network():
    allowed = external.external_request_allowed
    assert allowed('https://kns.cnki.net/kns8s/brief/grid', 'POST', 'QueryJson=x')
    assert not allowed('https://example.com/account/delete', 'POST', '')
    assert not allowed('https://example.com/api', 'POST', '{"action":"submit"}')
    assert not allowed('https://example.com/api', 'PUT', '')
    assert not allowed('https://127.0.0.1/admin')


def session(**values):
    policy = {'site': values.pop('site', None), 'signing': values.pop('signing', False)}
    return {'external': True, 'request_gate': None, 'policy': policy, **values}


def test_campus_rules_still_apply_to_campus_requests_from_an_external_page():
    request = SimpleNamespace(url='https://learn.tsinghua.edu.cn/b/something', method='POST', post_data='x=1')
    assert not BrowserManager.request_allowed(session(), request)
    with pytest.raises(CampusError, match='NON_TSINGHUA_HTTPS_URL'):
        validate_url('https://example.com/')  # campus sessions stay campus-only


def test_ordinary_external_site_gets_no_campus_state(monkeypatch):
    def no_gateway(*args, **kwargs):
        raise AssertionError('an ordinary site must not touch the campus session')
    monkeypatch.setattr(browser_module, 'gateway', no_gateway)
    manager, started = BrowserManager(actions=object()), {}

    def start(state, token, visible, external_site=False):
        started.update(state=state, token=token, site=external_site)
        return 'sid', session()
    monkeypatch.setattr(manager, '_start', start)
    monkeypatch.setattr(manager, '_goto_external', lambda *args: None)
    monkeypatch.setattr(manager, 'snapshot', lambda sid: {'session_id': sid})
    manager.open(url='https://example.com/')
    assert started['state']['cookies'] == [] and started['token'] is None and started['site'] is None


def test_clicks_in_an_external_session_never_start_a_sign_in(monkeypatch):
    def no_gateway(*args, **kwargs):
        raise AssertionError('no sign-in outside the registered entry')
    monkeypatch.setattr(browser_module, 'gateway', no_gateway)
    page = SimpleNamespace(url='https://id.tsinghua.edu.cn/do/off/ui/auth/login/form/x/0',
                           wait_for_load_state=lambda *args, **kwargs: None)
    BrowserManager(actions=object())._complete_sso(session(site='cnki', page=page, context=None))


class Element:
    def __init__(self, text, link=False, submit=False, hints=''):
        self.control, self.clicked = {'text': text, 'link': link, 'submit': submit, 'hints': hints}, False

    def evaluate(self, script):
        return self.control

    def click(self, timeout=None):
        self.clicked = True


DOWNLOAD, WRITE = 'EXTERNAL_DOWNLOAD_NOT_SUPPORTED', 'PREPARE_CONCRETE_ACTION_BEFORE_SUBMIT'


@pytest.mark.parametrize('element,code', [
    (Element('PDF下载', link=True), DOWNLOAD),
    (Element('', hints='https://bar.cnki.net/bar/download/order'), DOWNLOAD),
    (Element('OK', submit=True), WRITE),  # any other control that submits a form
    (Element('发表评论'), WRITE), (Element('Sign up', link=True), WRITE), (Element('立即购买'), WRITE),
    (Element('检索', submit=True), None), (Element('下一页', link=True), None),
    # Titles that merely mention a verb stay readable.
    (Element('移动支付对农户消费的影响研究', link=True), None),
    (Element('Posts about order statistics', link=True), None)])
def test_external_clicks_search_but_do_not_download_or_submit(monkeypatch, element, code):
    manager = BrowserManager(actions=object())
    manager.sessions['sid'] = session(revision=1, refs={'e': element})
    monkeypatch.setattr(manager, '_complete_sso', lambda s: None)
    monkeypatch.setattr(manager, 'snapshot', lambda sid: {'ok': True})
    if code:
        with pytest.raises(CampusError, match=code):
            manager.click('sid', 1, 'e')
        assert not element.clicked
    else:
        assert manager.click('sid', 1, 'e') == {'ok': True} and element.clicked


def test_a_page_cannot_post_a_form_unless_a_search_was_clicked():
    request = SimpleNamespace(url='https://example.com/find', method='POST', post_data='q=1', is_navigation_request=lambda: True)
    assert not BrowserManager.request_allowed(session(), request)
    assert BrowserManager.request_allowed(session(searching=True), request)


def test_campus_hosts_are_reachable_only_while_a_registered_site_signs_in():
    signing, done = {'site': 'cnki', 'signing': True}, {'site': 'cnki', 'signing': False}
    allowed = external.host_allowed
    assert allowed(signing, 'id.tsinghua.edu.cn') and allowed(signing, 'fsso.cnki.net')
    assert not allowed(signing, 'example.com') and not allowed(signing, 'learn.tsinghua.edu.cn')
    assert allowed(done, 'example.com') and not allowed(done, 'id.tsinghua.edu.cn')
    assert not allowed({'site': None, 'signing': False}, 'info.tsinghua.edu.cn')


def test_sign_in_cookies_leave_the_browser_once_the_site_is_signed_in(monkeypatch):
    cleared = []
    context = SimpleNamespace(cookies=lambda: [{'value': 'identity-secret'}], clear_cookies=lambda domain: cleared.append(domain))
    manager, value = BrowserManager(actions=object()), session(site='cnki', signing=True, context=context, secrets=[], sync_token='t')
    monkeypatch.setattr(manager, '_persist_context', lambda s: True)
    manager._end_sign_in(value)
    assert cleared[0].search('.tsinghua.edu.cn') and cleared[0].search('id.tsinghua.edu.cn')
    assert not cleared[0].search('nottsinghua.edu.cn') and not cleared[0].search('fsso.cnki.net')
    assert value['sync_token'] is None and not value['policy']['signing'] and 'identity-secret' in value['secrets']


def test_institution_marker_is_the_header_not_a_paper_that_names_the_university():
    marker = external.SSO_SITES['cnki']['signed_in']
    assert marker.search('帮助\n 清华大学图书馆 个人登录\n旧版入口')
    assert not marker.search('作者单位：清华大学水利系；清华大学图书馆')
