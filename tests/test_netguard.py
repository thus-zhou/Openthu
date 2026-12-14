import socket
import threading
from ipaddress import ip_address

import pytest

from thu_assistant import netguard
from thu_assistant.netguard import NetGuard, public_address

PRIVATE = str(ip_address(0xC0A80101))


@pytest.fixture
def guard(monkeypatch):
    monkeypatch.setattr(netguard, 'upstream_for', lambda host: None)
    monkeypatch.setattr(netguard, 'resolve', lambda host: ['93.184.215.14'])
    value = NetGuard(lambda host: host != 'blocked.example')
    yield value
    value.close()


def ask(guard, line):
    with socket.create_connection(guard._server.server_address, timeout=5) as s:
        s.sendall((line + ' HTTP/1.1\r\nHost: x\r\n\r\n').encode())
        s.shutdown(socket.SHUT_WR)
        data = b''
        while part := s.recv(4096):
            data += part
        return data


@pytest.fixture
def connections(monkeypatch):
    """Records where the guard would connect; only its own listener is real."""
    real, made = socket.create_connection, []

    def connect(address, *args, **kwargs):
        if threading.current_thread() is threading.main_thread():
            return real(address, *args, **kwargs)
        made.append(address)
        raise OSError('recorded')
    monkeypatch.setattr(netguard.socket, 'create_connection', connect)
    return made


@pytest.mark.parametrize('value,public', [
    ('93.184.215.14', True), ('2606:4700::1111', True), ('127.0.0.1', False), (PRIVATE, False),
    ('169.254.169.254', False), ('::1', False), ('::ffff:127.0.0.1', False), ('64:ff9b::7f00:1', False),
    ('2002:7f00:1::', False), ('fe80::1%12', False), ('224.0.0.1', False), ('0.0.0.0', False)])
def test_only_global_addresses_count_as_public(value, public):
    assert public_address(value) is public


def test_a_public_name_is_connected_at_the_address_that_was_checked(guard, connections):
    assert b' 502 ' in ask(guard, 'CONNECT example.com:443')
    assert connections == [('93.184.215.14', 443)]


@pytest.mark.parametrize('answers', [['127.0.0.1'], [PRIVATE], ['93.184.215.14', '127.0.0.1']])
def test_a_public_name_that_resolves_inside_is_refused(guard, connections, monkeypatch, answers):
    monkeypatch.setattr(netguard, 'resolve', lambda host: answers)
    assert b' 403 ' in ask(guard, 'CONNECT attacker.example:443')
    assert connections == [] and guard.denied == ['attacker.example']


@pytest.mark.parametrize('target', ['example.com:80', 'example.com:8443', 'example.com:22', 'blocked.example:443'])
def test_other_ports_and_disallowed_hosts_get_no_tunnel(guard, connections, target):
    assert b' 403 ' in ask(guard, 'CONNECT ' + target)
    assert connections == []


def test_plain_http_is_never_forwarded(guard, connections):
    answer = ask(guard, 'GET http://example.com/a?b=1')
    assert b' 307 ' in answer and b'Location: https://example.com/a?b=1\r\n' in answer
    assert b' 403 ' in ask(guard, 'POST http://example.com/a')
    assert b' 403 ' in ask(guard, 'GET http://example.com:8080/')
    assert connections == []


def test_placeholder_dns_from_a_local_tun_client_still_works(guard, connections, monkeypatch):
    monkeypatch.setattr(netguard, 'resolve', lambda host: ['198.18.0.7', 'fdfe::7'])
    ask(guard, 'CONNECT example.com:443')
    assert connections == [('198.18.0.7', 443)]


def test_the_users_own_proxy_is_kept_but_does_not_bypass_the_check(guard, connections, monkeypatch):
    monkeypatch.setattr(netguard, 'upstream_for', lambda host: ('127.0.0.1', 7890))
    ask(guard, 'CONNECT example.com:443')
    assert connections == [('127.0.0.1', 7890)]
    monkeypatch.setattr(netguard, 'resolve', lambda host: [PRIVATE])
    assert b' 403 ' in ask(guard, 'CONNECT attacker.example:443')
    assert len(connections) == 1
