"""Bounded direct HTTP for public addresses and fixed-destination searches."""

import ipaddress
import socket
import ssl
import time
from http.client import HTTPConnection, HTTPResponse
from io import BufferedReader, RawIOBase
from queue import Empty, SimpleQueue
from threading import BoundedSemaphore, Event, Thread

from .feedback import ToolProblem


_WORKERS = BoundedSemaphore(4)
_SPECIAL_ADDRESSES = tuple(map(ipaddress.ip_network, (
    "192.0.0.0/24", "192.88.99.0/24", "2001::/23", "2002::/16", "3fff::/20",
)))
_IPV6_UNICAST = ipaddress.ip_network("2000::/3")


def _cancelled():
    return ToolProblem("web_request_cancelled", "The web request was cancelled.",
                       "Continue only if the user still needs it.", execution_state="not_run")


def request_timeout():
    return ToolProblem("web_request_timeout", "The web request did not finish in time.",
                       "Report that the source could not be checked, or retry later if needed.", execution_state="not_run")


def within_web_deadline(operation, *, cancel=None, timeout=8):
    """Give blocking public web I/O a deadline and cap outstanding workers.

    Check the supplied deadline before each new network step. A cancelled
    caller does not wait for a blocking operating-system call to finish.
    """
    if cancel and cancel():
        raise _cancelled()
    if not _WORKERS.acquire(blocking=False):
        raise ToolProblem("web_request_busy", "All web request workers are busy.",
                          "Wait for active requests to finish.", execution_state="not_run")
    deadline = time.monotonic() + timeout
    stopped = Event()
    outcome = SimpleQueue()

    def remaining():
        if stopped.is_set() or cancel and cancel():
            raise _cancelled()
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise request_timeout()
        return seconds

    def work():
        try:
            remaining()
            result = (True, operation(remaining))
        except Exception as error:
            result = (False, error)
        finally:
            _WORKERS.release()
        outcome.put(result)

    try:
        Thread(target=work, daemon=True).start()
    except BaseException:
        _WORKERS.release()
        raise
    try:
        while True:
            try:
                success, value = outcome.get(timeout=min(0.05, remaining()))
            except Empty:
                continue
            remaining()
            if success:
                return value
            raise value
    finally:
        stopped.set()


class NonPublicAddress(OSError):
    """At least one address in the resolution is unsuitable for public web I/O."""


def public_address(address):
    return (not getattr(address, "scope_id", None) and address.is_global and not address.is_multicast
            and not address.is_reserved and (address.version == 4 or address in _IPV6_UNICAST)
            and all(address not in network for network in _SPECIAL_ADDRESSES))


def _resolve(hostname, port, remaining):
    remaining()
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        # A fully qualified name prevents local DNS search suffixes.
        records = socket.getaddrinfo(hostname + ".", port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
        remaining()
        addresses = [ipaddress.ip_address(record[4][0]) for record in records]
    else:
        addresses = [address]
    if not all(public_address(address) for address in addresses):
        raise NonPublicAddress("The DNS response did not contain only public addresses")
    return list(dict.fromkeys(addresses))


class _DeadlineReader(RawIOBase):
    def __init__(self, stream, original, remaining):
        self.stream = stream
        self.original = original
        self.remaining = remaining

    def readable(self):
        return True

    def readinto(self, buffer):
        while True:
            self.stream.settimeout(min(self.remaining(), 0.1))
            try:
                return self.stream.recv_into(buffer)
            except TimeoutError:
                continue

    def close(self):
        try:
            self.original.close()
        finally:
            super().close()


class PublicConnection(HTTPConnection):
    """Connect to a verified DNS address while retaining the original TLS identity."""

    def __init__(self, hostname, port, *, remaining, connect_timeout=float("inf")):
        super().__init__(hostname, port)
        self.remaining = remaining
        self.connect_timeout = connect_timeout
        self.response_class = self._response

    def connect(self):
        tls = None
        last_error = None
        if self.port == 443:
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            tls.load_default_certs()
        for address in _resolve(self.host, self.port, self.remaining):
            timeout = min(self.remaining(), self.connect_timeout)
            family = socket.AF_INET if address.version == 4 else socket.AF_INET6
            stream = socket.socket(family, socket.SOCK_STREAM, socket.IPPROTO_TCP)
            try:
                stream.settimeout(timeout)
                stream.connect((str(address), self.port))
                stream.settimeout(self.remaining())
                if tls is not None:
                    stream = tls.wrap_socket(stream, server_hostname=self.host)
            except OSError as error:
                stream.close()
                last_error = error
                continue
            except BaseException:
                stream.close()
                raise
            self.sock = stream
            return
        self.remaining()
        if last_error is not None:
            raise last_error from None
        raise ConnectionError("No public endpoint could be connected")

    def send(self, data):
        if self.sock is None:
            self.connect()
        self.sock.settimeout(self.remaining())
        return super().send(data)

    def _response(self, stream, **kwargs):
        response = HTTPResponse(stream, **kwargs)
        # Keep the original SocketIO alive until the HTTP response closes.
        response.fp = BufferedReader(_DeadlineReader(stream, response.fp.detach(), self.remaining))
        return response
