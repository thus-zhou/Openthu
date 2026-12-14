"""Loopback proxy that every off-campus browser connection must pass.

Checking a URL before opening it is not enough: a server may redirect to this
machine or its network, and a public name may resolve there.  The browser does
not report redirected hops to the request hook, so the limit is enforced where
connections are made:

* only TLS tunnels to port 443 are opened.  Plain ``http://`` is never
  forwarded; the browser is told to use ``https://`` instead.  An intranet
  device holds no valid certificate for an outside name, so the browser refuses
  to send it a request even if a name is re-pointed between check and use;
* literal addresses and resolved addresses must be public;
* the owning session decides which hosts it may reach at this moment.

A local TUN client may answer DNS with placeholder addresses (198.18.0.0/15).
Those say nothing about the real target; the certificate rule covers that case.
"""
from __future__ import annotations

import ipaddress
import select
import socket
import socketserver
import threading
import urllib.request
from urllib.parse import urlsplit

PLACEHOLDER = ipaddress.ip_network('198.18.0.0/15')
TRANSLATED = [ipaddress.ip_network(n) for n in ('64:ff9b::/96', '64:ff9b:1::/48', '2002::/16', '2001::/32')]
TIMEOUT = 15
IDLE = 120


def public_address(value) -> bool:
    ip = ipaddress.ip_address(str(value).split('%', 1)[0])
    if ip.version == 6:
        if ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        elif any(ip in network for network in TRANSLATED):
            return False  # An IPv4 address, possibly private, is hidden inside.
    return ip.is_global and not ip.is_multicast


def resolve(host):
    return list(dict.fromkeys(info[4][0] for info in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)))


def upstream_for(host):
    """The user's configured HTTP proxy for this host, as ``(host, port)``."""
    if urllib.request.proxy_bypass(host):
        return None
    proxies = urllib.request.getproxies()
    value = proxies.get('https') or proxies.get('http')
    if not value:
        return None
    u = urlsplit(value if '://' in value else 'http://' + value)
    return (u.hostname, u.port or 80) if u.scheme == 'http' and u.hostname and not u.username else None


class Refused(Exception):
    pass


class NetGuard:
    """One proxy per browser session; ``allow(host)`` is asked for every tunnel."""

    def __init__(self, allow, trusted=lambda host: False):
        self.allow, self.trusted = allow, trusted
        self.denied = []
        guard = self

        class Handler(socketserver.StreamRequestHandler):
            timeout = TIMEOUT

            def handle(self):
                try:
                    guard._serve(self)
                except (OSError, ValueError):
                    pass

        class Server(socketserver.ThreadingTCPServer):
            daemon_threads = True
            block_on_close = False

        self._server = Server(('127.0.0.1', 0), Handler)
        self.url = 'http://127.0.0.1:%d' % self._server.server_address[1]
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def close(self):
        self._server.shutdown()
        self._server.server_close()

    def _refuse(self, handler, host):
        self.denied.append(host)
        del self.denied[:-40]
        handler.wfile.write(b'HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n')

    def _serve(self, handler):
        parts = handler.rfile.readline(16384).decode('latin-1').split()
        if len(parts) != 3:
            return
        method, target, _ = parts
        for _ in range(200):
            if handler.rfile.readline(65536) in (b'\r\n', b'\n', b''):
                break
        if method != 'CONNECT':
            return self._upgrade(handler, method, target)
        u = urlsplit('//' + target)
        host = (u.hostname or '').rstrip('.')
        try:
            if u.port != 443:
                raise Refused()
            remote = self.connect(host)
        except Refused:
            return self._refuse(handler, host)
        except OSError:
            return handler.wfile.write(b'HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n')
        with remote:
            handler.wfile.write(b'HTTP/1.1 200 Connection established\r\n\r\n')
            self._relay(handler.connection, remote)

    def _upgrade(self, handler, method, target):
        """Answer plain HTTP here; nothing is ever sent to the target."""
        u = urlsplit(target)
        host = u.hostname or ''
        if method not in ('GET', 'HEAD') or u.scheme != 'http' or u.port not in (None, 80) or not self.allow(host):
            return self._refuse(handler, host)
        location = 'https://' + host + (u.path or '/') + ('?' + u.query if u.query else '')
        handler.wfile.write(('HTTP/1.1 307 Temporary Redirect\r\nLocation: ' + location +
                             '\r\nContent-Length: 0\r\nConnection: close\r\n\r\n').encode('latin-1'))

    def connect(self, host):
        """Connect to a checked address, or raise ``Refused``."""
        if not host or not self.allow(host):
            raise Refused()
        upstream = upstream_for(host)
        try:
            addresses = resolve(host)
        except OSError:
            if not upstream:
                raise
            addresses = []  # Only the user's proxy can resolve this name.
        placeholders = [a for a in addresses if ':' not in a and ipaddress.ip_address(a) in PLACEHOLDER]
        if placeholders:
            addresses = placeholders
        elif not self.trusted(host) and not all(public_address(a) for a in addresses):
            raise Refused()
        if upstream:
            return self._through(upstream, host)
        error = None
        for address in addresses:
            try:
                return socket.create_connection((address, 443), timeout=TIMEOUT)
            except OSError as e:
                error = e
        raise error or OSError('no address')

    @staticmethod
    def _through(upstream, host):
        remote = socket.create_connection(upstream, timeout=TIMEOUT)
        try:
            name = '[%s]' % host if ':' in host else host
            remote.sendall(f'CONNECT {name}:443 HTTP/1.1\r\nHost: {name}:443\r\n\r\n'.encode('latin-1'))
            head = b''
            while not head.endswith(b'\r\n\r\n'):
                byte = remote.recv(1)
                if not byte or len(head) > 16384:
                    raise OSError('proxy closed')
                head += byte
            if head.split(None, 2)[1] != b'200':
                raise OSError('proxy refused')
            return remote
        except Exception:
            remote.close()
            raise

    @staticmethod
    def _relay(a, b):
        a.settimeout(IDLE)
        b.settimeout(IDLE)
        while True:
            ready, _, _ = select.select([a, b], [], [], IDLE)
            if not ready:
                return
            for source in ready:
                data = source.recv(65536)
                if not data:
                    return
                (b if source is a else a).sendall(data)
