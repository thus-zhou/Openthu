"""Off-campus sites: what may be opened, and which may use the campus identity.

Any public HTTPS site can be opened.  Two rules keep the campus account safe:

* An ordinary off-campus site gets an empty browser context: no campus cookie
  is loaded into it and no sign-in is attempted on its behalf.
* Only a site registered in ``SSO_SITES`` may trigger the unified sign-in, and
  only through its own fixed institutional entry.  Otherwise any page could
  redirect to id.tsinghua.edu.cn and be handed the user's identity.

The campus HTTP gateway stays Tsinghua-only; the password is still submitted to
id.tsinghua.edu.cn and nowhere else.
"""
from __future__ import annotations

import re
from urllib.parse import parse_qsl, unquote, urlsplit

from .gateway_client import CampusError
from .netguard import public_address

IDP_ORIGIN = 'https://idp.tsinghua.edu.cn'
IDP_BOOTSTRAP = IDP_ORIGIN + '/idp/shibboleth'
SSO_SITES = {
    'cnki': {
        'name': '中国知网',
        'domain': 'cnki.net',
        # Its search host refuses windowless browsers (HTTP 403).  The browser is
        # not disguised: the site is simply opened in an ordinary visible window.
        'window': True,
        'home': 'https://www.cnki.net/',
        'entry': ('https://fsso.cnki.net/Shibboleth.sso/Login?entityID=https://idp.tsinghua.edu.cn/idp/shibboleth'
                  '&target=https%3A%2F%2Ffsso.cnki.net%2Fsecure%2Fdefault.aspx'),
        # The site header once the institution is recognised.  The personal
        # login link must follow: papers mention the university by name too.
        'signed_in': re.compile(r'清华大学图书馆\s*个人登录'),
    },
}
AUTH_HOSTS = ('id.tsinghua.edu.cn', 'idp.tsinghua.edu.cn')
DOWNLOAD = re.compile(r'下载|download', re.I)
SEARCH = re.compile(r'^\s*(?:检索|搜索|查询|查找|search|go)\s*$', re.I)
# A control that says it writes.  Titles may merely mention such a word, so the
# verb has to open a short label.
WRITE_LABEL = re.compile(
    r'^\s*(?:(?:确认|立即|马上|一键|同意并?)?(?:提交|发布|发表|发送|发帖|回复|评论|注册|登录|订阅|购买|下单|支付|付款|充值|同意|接受|授权|上传|删除|保存|关注)'
    r'|(?:submit|post|publish|send|reply|comment|register|sign\s?up|sign\s?in|log\s?in|subscribe|buy|order|pay|checkout'
    r'|agree|accept|authorize|upload|delete|save|follow)\b).{0,12}$', re.I)
# What a click on an element really does, including a <button> whose type is
# omitted (it submits its form) and a label or icon inside the real control.
CONTROL = '''e => {
  const label = e.closest('label');
  const c = (label && label.control) || e.closest('a,button,input') || e;
  const field = c.matches('button,input') ? c : null;
  const text = (e.innerText || c.innerText || (field && field.value) || e.getAttribute('aria-label') ||
                c.getAttribute('aria-label') || c.getAttribute('title') || e.getAttribute('title') || '').trim();
  return {text, link: c.matches('a') && /^https?:/.test(c.href || ''),
          submit: !!(field && field.form && ['submit', 'image'].includes(field.type)),
          hints: [c.getAttribute('href'), c.className, e.className, c.hasAttribute('download') ? 'download' : '']
            .filter(v => typeof v === 'string').join(' ')};
}'''
LOCAL_SUFFIXES = ('.localhost', '.local', '.internal', '.lan', '.home.arpa',
                  '.ts.net')  # Private tailnet names carry valid certificates.


def campus_host(host: str | None) -> bool:
    host = (host or '').lower()
    return host == 'tsinghua.edu.cn' or host.endswith('.tsinghua.edu.cn')


def public_host(host: str | None) -> bool:
    """A named public host or public IP; never this machine or its network."""
    host = (host or '').lower().rstrip('.')
    if not host or host == 'localhost' or host.endswith(LOCAL_SUFFIXES):
        return False
    try:
        return public_address(host)
    except ValueError:
        # Numeric spellings such as 127.1 or 0x7f000001 are also addresses.
        return '.' in host and not re.fullmatch(r'(?:0x[0-9a-f]+|\d+)', host.rsplit('.', 1)[-1])


def validate_external(url: str):
    try:
        u = urlsplit(url)
        if u.scheme != 'https' or u.port not in (None, 443) or u.username or u.password or not public_host(u.hostname):
            raise ValueError()
    except ValueError:
        raise CampusError('NON_PUBLIC_HTTPS_URL') from None
    return u


def site_for(url: str) -> str | None:
    host = (urlsplit(url).hostname or '').lower()
    for site_id, site in SSO_SITES.items():
        if host == site['domain'] or host.endswith('.' + site['domain']):
            return site_id
    return None


def resolve(service_id=None, url=None):
    """``(site_id or None, url)`` for an off-campus target, else ``None``."""
    if service_id and not url and service_id in SSO_SITES:
        return service_id, SSO_SITES[service_id]['home']
    if service_id or not url:
        return None
    try:
        host = urlsplit(url).hostname
    except ValueError:
        return None
    if campus_host(host):
        return None
    validate_external(url)
    return site_for(url), url


def click_refusal(control) -> str | None:
    """Why this control may not be clicked on an off-campus page, if so."""
    from .browser import WRITE
    text = control['text']
    if DOWNLOAD.search(control['hints']) or len(text) <= 14 and DOWNLOAD.search(text):
        return 'EXTERNAL_DOWNLOAD_NOT_SUPPORTED'
    if SEARCH.match(text):
        return None
    if control['submit'] or WRITE_LABEL.match(text) or not control['link'] and WRITE.search(text):
        return 'PREPARE_CONCRETE_ACTION_BEFORE_SUBMIT'
    return None


def host_allowed(session, host) -> bool:
    """Which hosts an off-campus session may connect to right now.

    While a registered site signs in, the browser holds identity cookies, so it
    may reach only that site and the sign-in hosts.  Afterwards, and for every
    ordinary site, campus hosts are out of reach.
    """
    if session.get('signing'):
        return host in AUTH_HOSTS or site_for('https://%s/' % host) == session.get('site')
    return public_host(host) and not campus_host(host)


def external_request_allowed(url, method='GET', data=None) -> bool:
    """Reading and searching an off-campus page; not writing to it."""
    from .browser import MUTATION_PATH
    u = urlsplit(url)
    if u.scheme in ('data', 'blob'):
        return method == 'GET'
    if u.scheme not in ('https', 'wss') or not public_host(u.hostname):
        return False
    if method in ('GET', 'HEAD', 'OPTIONS') and re.search(
            r'\.(?:js|css|png|jpe?g|gif|svg|ico|woff2?|ttf|map)$', u.path, re.I):
        return True
    if any(MUTATION_PATH.fullmatch(part) for part in re.split(r'[/;.!]', unquote(u.path))):
        return False
    if any(key.lower() in ('action', 'method', 'op', 'operation', 'do') and MUTATION_PATH.fullmatch(value)
           for key, value in parse_qsl(u.query)):
        return False
    if method in ('GET', 'HEAD', 'OPTIONS'):
        return True
    # Search pages post their query, so a POST is allowed unless it says it writes.
    return method == 'POST' and not (data and re.search(
        r'"(?:action|operation|method)"\s*:\s*"(?:save|submit|delete|cancel|pay|create|update)', data, re.I))
