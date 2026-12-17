import time
import unittest
from contextlib import contextmanager
from http.client import HTTPSConnection
from threading import BoundedSemaphore, Event, Thread
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from ascendfirst import providers


PROFILE = {"base_url": "http://provider.invalid/v1", "protocol": "openai_compatible"}
WIRE = b'{"messages":[]}'
ADDRESSES = [(providers.socket.AF_INET, providers.socket.SOCK_STREAM, 6, "", ("192.0.2.1", 80))]


class ProviderConnectCancelTests(unittest.TestCase):
    def setUp(self):
        self.entered = Event()
        self.release = Event()
        self.stop = Event()
        self.done = Event()
        self.slots = BoundedSemaphore(1)
        self.usage = []
        self.outcome = None

    def block(self, *_args, **_kwargs):
        self.entered.set()
        if not self.release.wait(4):
            raise AssertionError("Test did not release the blocked transport")

    def budget(self, *, ticket_deadline=None):
        deadline = ticket_deadline if ticket_deadline is not None else time.monotonic() + 15
        return providers._DispatchBudget(deadline, ticket_deadline=ticket_deadline, cancel=self.stop.is_set,
                                         usage_observer=self.usage.append)

    @contextmanager
    def dispatch(self, profile=PROFILE, *, ticket_deadline=None):
        def call():
            try:
                self.outcome = providers._request(profile, None, WIRE, self.budget(ticket_deadline=ticket_deadline))
            except Exception as error:
                self.outcome = error
            finally:
                self.done.set()

        with patch.object(providers, "_REQUEST_START_SLOTS", self.slots):
            Thread(target=call, daemon=True).start()
            try:
                self.assertTrue(self.entered.wait(2), "The transport did not enter its blocking operation")
                yield
            finally:
                self.release.set()
                self.assertTrue(self.done.wait(2), "The foreground call did not return")
                self.assertTrue(self.slots.acquire(timeout=2), "The background slot was not released")
                self.slots.release()

    def cancel(self):
        self.stop.set()
        self.assertTrue(self.done.wait(1), "Cancellation waited for the blocked transport")
        self.assertIsInstance(self.outcome, InterruptedError)
        # The next turn can reset its flag before the abandoned operation returns.
        self.stop.clear()

    def test_cancel_during_dns_never_opens_a_socket_after_dns_returns(self):
        def resolve(*args):
            self.block(*args)
            return ADDRESSES

        with (patch.object(providers.socket, "getaddrinfo", side_effect=resolve) as dns,
              patch.object(providers.socket, "socket") as open_socket):
            with self.dispatch():
                self.cancel()
                self.assertEqual(self.usage, [])
            dns.assert_called_once()
            open_socket.assert_not_called()

    def test_cancel_during_tcp_skips_remaining_addresses_and_never_sends(self):
        first = Mock()

        def connect(*args):
            self.block(*args)
            raise ConnectionRefusedError()

        first.connect.side_effect = connect
        with (patch.object(providers.socket, "getaddrinfo", return_value=ADDRESSES * 2),
              patch.object(providers.socket, "socket", return_value=first) as open_socket):
            with self.dispatch():
                self.cancel()
                first.close.assert_not_called()
                self.assertEqual(self.usage, [])
            open_socket.assert_called_once()
            first.sendall.assert_not_called()
            first.close.assert_called_once()

    def test_cancel_during_tls_preserves_hostname_and_closes_without_sending(self):
        tcp, tls = Mock(), Mock()
        context = Mock()

        def handshake(*args, **kwargs):
            self.block(*args, **kwargs)
            return tls

        context.wrap_socket.side_effect = handshake

        def transport(*args, **kwargs):
            return HTTPSConnection(*args, context=context, **kwargs)

        profile = {**PROFILE, "base_url": "https://provider.invalid/v1"}
        with (patch.object(providers, "HTTPSConnection", side_effect=transport),
              patch.object(providers.socket, "getaddrinfo", return_value=ADDRESSES),
              patch.object(providers.socket, "socket", return_value=tcp)):
            with self.dispatch(profile):
                self.cancel()
                self.assertEqual(self.usage, [])
            context.wrap_socket.assert_called_once_with(tcp, server_hostname="provider.invalid")
            tls.sendall.assert_not_called()
            tls.close.assert_called_once()

    def test_cancel_during_header_write_records_one_attempt_and_never_sends_body(self):
        sock = Mock()
        sock.sendall.side_effect = self.block
        with (patch.object(providers.socket, "getaddrinfo", return_value=ADDRESSES) as dns,
              patch.object(providers.socket, "socket", return_value=sock)):
            with self.dispatch():
                self.cancel()
                self.assertEqual(self.usage, [{}])
                sock.close.assert_not_called()
            dns.assert_called_once()
            sock.sendall.assert_called_once()
            self.assertTrue(sock.sendall.call_args.args[0].startswith(b"POST /v1/chat/completions HTTP/1.1"))
            self.assertNotIn(WIRE, sock.sendall.call_args.args[0])
            sock.close.assert_called_once()
            self.assertEqual(self.usage, [{}])

    def test_ticket_deadline_ends_wait_without_dispatch_or_retry(self):
        connection = Mock(spec=["connect", "request", "close"])
        connection.connect.side_effect = self.block
        with patch.object(providers, "HTTPConnection", return_value=connection) as transport:
            with self.dispatch(ticket_deadline=time.monotonic() + 0.5):
                self.assertTrue(self.done.wait(1), "The ticket deadline waited for connect to return")
                self.assertIsInstance(self.outcome, providers.ProviderError)
                self.assertEqual(self.outcome.category, "ticket_deadline")
                self.assertEqual(self.usage, [])
                connection.close.assert_not_called()
            transport.assert_called_once()
            connection.request.assert_not_called()
            connection.close.assert_called_once()

    def test_no_wait_queue_and_next_attempt_works_after_abandoned_slot_clears(self):
        blocked = Mock(spec=["connect", "request", "close"])
        blocked.connect.side_effect = self.block
        response = MagicMock(status=200, length=2)
        response.__enter__.return_value = response
        response.getheader.side_effect = lambda _name, default=None: default
        response.isclosed.return_value = False
        response.read1.side_effect = [b"{}", b""]
        next_connection = SimpleNamespace(connect=Mock(), sock=Mock(), request=Mock(), close=Mock(),
                                          getresponse=Mock(return_value=response))
        with (patch.object(providers, "_REQUEST_START_SLOTS", self.slots),
              patch.object(providers, "HTTPConnection", side_effect=[blocked, next_connection]) as transport):
            with self.dispatch():
                self.cancel()
                with self.assertRaises(providers.ProviderError) as caught:
                    providers._request(PROFILE, None, WIRE, self.budget(ticket_deadline=time.monotonic() + 0.5))
                self.assertEqual(caught.exception.code, "connect_busy")
                transport.assert_called_once()
            self.assertEqual(providers._request(PROFILE, None, WIRE, self.budget()), {})
            self.assertEqual(transport.call_count, 2)
            blocked.close.assert_called_once()
            blocked.request.assert_not_called()
            next_connection.request.assert_called_once()
            next_connection.close.assert_called_once()
            self.assertEqual(self.usage, [{}])


if __name__ == "__main__":
    unittest.main()
