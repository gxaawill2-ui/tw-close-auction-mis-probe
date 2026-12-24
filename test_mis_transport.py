import concurrent.futures
import http.client
import unittest
from unittest.mock import MagicMock, patch

import mis_transport as m
import probe


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.pool = concurrent.futures.ThreadPoolExecutor(1)
        self.addCleanup(self.pool.shutdown)
        self.factory = MagicMock()
        self.conn = self.factory.return_value
        self.conn.sock.pending.return_value = 0
        self.response = self.conn.getresponse.return_value.__enter__.return_value
        self.response.status = 200
        self.response.will_close = False
        self.response.read.return_value = b'{"rtcode":"0000","msgArray":[]}'
        for mock in (patch('http.client.HTTPSConnection', self.factory),
                     patch('urllib.request.getproxies', return_value={}),
                     patch('select.select', return_value=([], [], [])),
                     patch('urllib.request.urlopen', side_effect=AssertionError)):
            mock.start()
            self.addCleanup(mock.stop)
        self.pool.submit(m.enable).result()

    def fetch(self):
        def work():
            r = probe.fetch_mis([dict(ex='tse',code='1234')], retry=0)
            m.record(r)
            return r
        return self.pool.submit(work).result()

    def test_reuse_only_in_opted_in_thread(self):
        self.assertFalse(m.active())
        self.assertFalse(self.fetch().attempts[0]['connection_reused'])
        self.assertTrue(self.fetch().attempts[0]['connection_reused'])
        self.assertEqual(self.factory.call_count, 1)
        self.assertEqual(self.conn.request.call_count, 2)
        self.assertEqual(self.factory.call_args.kwargs['context'].check_hostname, True)
        self.conn.sock.settimeout.assert_called_once()

    def test_server_close(self):
        self.response.will_close = True
        for _ in range(2):
            self.assertFalse(self.fetch().attempts[0]['connection_reused'])
        self.assertEqual(self.factory.call_count, 2)

    def test_throttled_response_is_not_retried(self):
        for code in [403, 429]:
            self.response.status = code
            self.assertEqual(self.fetch().error, 'HTTP_'+str(code))
        self.assertEqual(self.conn.request.call_count, 2)

    def test_truncated_throttle_still_stops(self):
        self.response.status = 429
        self.response.read.side_effect = http.client.IncompleteRead(b'')
        self.assertEqual(self.fetch().http_status, 429)
        self.assertEqual(self.conn.request.call_count, 1)
        self.conn.close.assert_called_once()

    def test_stale_socket_or_pending_data(self):
        self.fetch()
        with patch('select.select', return_value=([1], [], [])):
            self.assertFalse(self.fetch().attempts[0]['connection_reused'])
        self.conn.sock.pending.return_value = 1
        self.assertFalse(self.fetch().attempts[0]['connection_reused'])
        self.assertEqual(self.factory.call_count, 3)

    def test_reset_on_reuse_returns_error_once_then_disables(self):
        self.fetch()
        self.conn.request.side_effect = http.client.RemoteDisconnected('closed')
        self.assertIn('RemoteDisconnected', self.fetch().error)
        self.assertEqual(self.conn.request.call_count, 2)
        self.assertFalse(self.pool.submit(m.active).result())

    def test_proxy_and_other_hosts(self):
        with patch('urllib.request.getproxies',return_value={'https':'proxy'}):
            self.pool.submit(m.enable).result()
            self.assertFalse(self.pool.submit(m.active).result())
        with self.assertRaises(ValueError):
            m.get('https://example.org/',1,{})
        self.factory.assert_not_called()
