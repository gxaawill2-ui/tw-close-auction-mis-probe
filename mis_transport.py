"""One short-lived HTTPS connection per fixed-phase thread. No implicit retries."""
import http.client
import select
import ssl
import threading
import time
import urllib.parse
import urllib.request

_local = threading.local()


def enable():
    # Respect the existing urllib proxy policy. Never bypass a configured proxy.
    proxies = urllib.request.getproxies()
    _local.enabled = not ('https' in proxies or 'all' in proxies)


def active():
    return getattr(_local, 'enabled', False)


class _Session:
    def __init__(self):
        self.conn = None
        self.context = ssl.create_default_context()
        self.context.set_alpn_protocols(['http/1.1'])

    def __del__(self):
        if self.conn is not None:
            self.conn.close()


def discard():
    session = getattr(_local, 'session', None)
    if session is None:
        return
    conn, session.conn = session.conn, None
    if conn is not None:
        conn.close()


def get(url, timeout, headers):
    parts = urllib.parse.urlsplit(url)
    if (parts.scheme, parts.netloc, parts.path) != (
            'https', 'mis.twse.com.tw', '/stock/api/getStockInfo.jsp'):
        raise ValueError('Unexpected MIS endpoint')
    if not hasattr(_local, 'session'):
        _local.session = _Session()
    session = _local.session
    conn, session.conn = session.conn, None
    _local.reused = False
    try:
        if conn is not None:
            sock = conn.sock
            if (sock is None or time.monotonic() - _local.finished > 1
                    or sock.pending() or any(select.select([sock], [], [sock], 0))):
                conn.close()
                conn = None
        if conn is None:
            conn = http.client.HTTPSConnection(parts.hostname, timeout=timeout, context=session.context)
        else:
            conn.timeout = timeout
            conn.sock.settimeout(timeout)
            _local.reused = True
        conn.request('GET', parts.path + '?' + parts.query, headers=headers)
        with conn.getresponse() as response:
            status = response.status
            try:
                data = response.read()
            except (http.client.HTTPException, OSError):
                # Preserve the stop signal even if the error body is truncated.
                if status in (403, 429):
                    return status, b''
                raise
            if status == 200 and not response.will_close and conn.sock is not None:
                _local.finished = time.monotonic()
                session.conn = conn
            return status, data
    finally:
        if conn is not None and session.conn is None:
            conn.close()


def record(result):
    if active() and result.attempts:
        result.attempts[-1]['connection_reused'] = getattr(_local, 'reused', False)
        if result.error:
            discard()
            if getattr(_local, 'reused', False):
                # No hidden retry. Future groups on this thread use the original transport.
                _local.enabled = False
