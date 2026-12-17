import io
import socket
import ssl
import threading
import time
import unittest
from unittest.mock import patch

from ascendfirst import web_page, web_transport
from ascendfirst.feedback import ToolProblem


def response(body=b"", *, status=200, **headers):
    fields = {"Content-Length": str(len(body)), "Connection": "close", **headers}
    wire = f"HTTP/1.1 {status} Fixture\r\n" + "".join(f"{k}: {v}\r\n" for k, v in fields.items())
    return wire.encode("ascii") + b"\r\n" + body


class FixtureSocket:
    def __init__(self, wire):
        self.wire = io.BytesIO(wire)
        self.address = None
        self.request = bytearray()
        self.closed = False

    def connect(self, address):
        self.address = address

    def settimeout(self, seconds):
        pass

    def sendall(self, data):
        self.request.extend(data)

    def makefile(self, mode):
        return io.BufferedReader(io.BytesIO())

    def recv_into(self, buffer):
        return self.wire.readinto(buffer)

    def close(self):
        self.closed = True


def dns_for(*addresses):
    def resolve(hostname, port, **kwargs):
        return [(socket.AF_INET6 if ":" in address else socket.AF_INET, socket.SOCK_STREAM,
                 socket.IPPROTO_TCP, "", (address, port)) for address in addresses]
    return resolve


class WebPageTests(unittest.TestCase):
    def test_extracts_article_from_a_nonsemantic_body_and_preserves_table_rows(self):
        markup = b"""
            <html><head><meta property="og:title" content="Accelerator guide"></head><body>
            <header>Site header</header><article>Brief teaser</article>
            <div class="entry-content"><h1>Hardware guide</h1>
            <div class="related">Other guide</div><noscript>Enable JavaScript</noscript>
            <p>Published specifications</p>
            <table>
            <tr><th>Product</th>
                <th>Memory</th></tr>
            <tr><td><span>Ascend</span> 950PR</td>
                <td><strong>128 GB</strong></td></tr>
            </table></div><div>Page chrome</div></body></html>
        """
        self.assertEqual(web_page._extract(markup, "text/html", "utf-8"), (
            "Accelerator guide", "Hardware guide\nPublished specifications\nProduct | Memory\nAscend 950PR | 128 GB",
        ))

    def test_preserves_html_preformatted_code_across_inline_tags_and_entities(self):
        markup = (b"<main><header><h1>Example</h1></header><p>Run:</p>"
                  b"<pre><code><span>if a &lt; b:</span>\n    emit(a)\n\n\t# comment<br>  keep()</code></pre>"
                  b"<p>End.</p></main>")
        _, text = web_page._extract(markup, "text/html", "utf-8")
        self.assertEqual(text, "Example\nRun:\nif a < b:\n    emit(a)\n\n\t# comment\n  keep()\nEnd.")

    def test_plain_text_and_markdown_keep_leading_spaces_tabs_and_blank_lines(self):
        source = "\tstart\r\n\r\n    indented code\r\n  child  \r\n"
        for content_type in ("text/plain", "text/markdown"):
            with self.subTest(content_type=content_type):
                self.assertEqual(web_page._extract(source.encode(), content_type, "utf-8"), ("", source))
                self.assertEqual(web_page._extract(b" \t\n\x00", content_type, "utf-8"), ("", ""))

    def test_public_addresses_are_pinned_and_tls_keeps_the_requested_name(self):
        redirect = FixtureSocket(response(status=302, Location="https://docs.example.org/guide?edition=2",
                                          **{"Set-Cookie": "session=ignored"}))
        page = FixtureSocket(response(b"<html><head><title>Owner &amp; Guide</title></head>"
                                     b"<body>Page chrome<div role='navigation'><div>Site links</div></div>"
                                     b"<div role='main'><div><h1>Guide</h1></div><p>Actual text.</p>"
                                     b"<div hidden><div>Hidden</div>Also hidden</div>"
                                     b"<script>window.bad=1</script></div></body></html>",
                                     **{"Content-Type": "text/html; charset=utf-8"}))
        with (patch.object(web_transport.socket, "getaddrinfo", side_effect=dns_for("93.184.216.34")) as resolve,
              patch.object(web_transport.socket, "socket", side_effect=[redirect, page]) as sockets,
              patch.object(web_transport.ssl, "SSLContext") as tls):
            tls.return_value.wrap_socket.side_effect = lambda stream, **kwargs: stream
            result = web_page.read_web_page("http://www.example.org/start#section")
        self.assertEqual([call.args for call in resolve.call_args_list],
                         [("www.example.org.", 80), ("docs.example.org.", 443)])
        self.assertEqual([item.address for item in (redirect, page)], [("93.184.216.34", 80), ("93.184.216.34", 443)])
        self.assertEqual(sockets.call_count, 2)
        tls.assert_called_once_with(ssl.PROTOCOL_TLS_CLIENT)
        tls.return_value.load_default_certs.assert_called_once_with()
        tls.return_value.wrap_socket.assert_called_once_with(page, server_hostname="docs.example.org")
        self.assertTrue(redirect.closed and page.closed)
        self.assertTrue(page.request.startswith(b"GET /guide?edition=2 HTTP/1.1\r\n"))
        self.assertIn(b"\r\nHost: docs.example.org\r\n", page.request)
        for header in (b"cookie:", b"authorization:", b"referer:"):
            self.assertNotIn(header, page.request.lower())
        self.assertEqual(result["title"], "Owner & Guide")
        self.assertEqual(result["text"], "Guide\nActual text.")
        self.assertEqual(result["url"], "https://docs.example.org/guide?edition=2")
        self.assertTrue(result["fetched_at"].endswith("+00:00"))
        self.assertFalse(result["truncated"])

    def test_urls_with_credentials_unsupported_ports_or_local_addresses_never_connect(self):
        urls = (
            "file:///etc/passwd", "https://user:password@www.example.org/", "https://www.example.org:8443/",
            "http://www.example.org/?%74oken=example", "https://www.example.org/#access_token=example",
            "https://www.example.org/?X-Amz-Signature=example", "http://localhost/", "http://host.local/",
            "http://127.0.0.1/", "http://10.45.1.2/", "http://[::ffff:10.45.1.2]/", "http://224.0.0.1/",
            "http://192.0.2.5/", "http://[64:ff9b::7f00:1]/", "http://[3fff::1]/",
        )
        with (patch.object(web_transport.socket, "getaddrinfo") as resolve,
              patch.object(web_transport.socket, "socket") as sockets):
            for url in urls:
                with self.subTest(url=url), self.assertRaises(ToolProblem):
                    web_page.read_web_page(url)
        resolve.assert_not_called()
        sockets.assert_not_called()

    def test_redirect_checks_its_target_again_and_rejects_a_mixed_dns_answer(self):
        redirect = FixtureSocket(response(status=307, Location="http://next.example.org/guide"))
        with (patch.object(web_transport.socket, "getaddrinfo", side_effect=[
                  dns_for("93.184.216.34")(None, 80), dns_for("93.184.216.34", "192.168.1.4")(None, 80),
              ]), patch.object(web_transport.socket, "socket", return_value=redirect) as sockets,
              self.assertRaises(ToolProblem) as caught):
            web_page.read_web_page("http://www.example.org/start")
        self.assertEqual(caught.exception.code, "web_address_blocked")
        sockets.assert_called_once()

    def test_redirect_loop_and_attachment_are_reported(self):
        loop = FixtureSocket(response(status=302, Location="/guide"))
        attachment = FixtureSocket(response(b"example binary", **{"Content-Type": "text/plain",
                                                                   "Content-Disposition": "attachment"}))
        with (patch.object(web_transport.socket, "getaddrinfo", side_effect=dns_for("93.184.216.34")),
              patch.object(web_transport.socket, "socket", side_effect=[loop, attachment])):
            with self.assertRaises(ToolProblem) as caught:
                web_page.read_web_page("http://www.example.org/guide")
            self.assertEqual(caught.exception.code, "web_redirect_limit")
            with self.assertRaises(ToolProblem) as caught:
                web_page.read_web_page("http://www.example.org/download")
            self.assertEqual(caught.exception.code, "web_unsupported_content")

    def test_reports_text_truncation_and_script_only_pages(self):
        script = FixtureSocket(response(b"<title>App</title><script>makePage()</script>",
                                       **{"Content-Type": "text/html"}))
        text = FixtureSocket(response("正文内容".encode("gb18030") * 20,
                                     **{"Content-Type": "text/plain; charset=gb18030"}))
        with (patch.object(web_page, "_MAX_TEXT", 8), patch.object(web_page, "_MAX_BODY", 64),
              patch.object(web_transport.socket, "getaddrinfo", side_effect=dns_for("93.184.216.34")),
              patch.object(web_transport.socket, "socket", side_effect=[script, text])):
            with self.assertRaises(ToolProblem) as caught:
                web_page.read_web_page("http://www.example.org/app")
            self.assertEqual(caught.exception.code, "web_no_readable_text")
            result = web_page.read_web_page("http://www.example.org/text")
        self.assertEqual(result["text"], "正文内容正文内容")
        self.assertTrue(result["truncated"])

    def test_checks_the_deadline_during_response_headers(self):
        received = False

        class StalledHeader(FixtureSocket):
            def recv_into(self, buffer):
                nonlocal received
                received = True
                raise TimeoutError

        def remaining():
            if received:
                raise ToolProblem("web_request_timeout", "Test deadline", "Stop")
            return 2

        stream = StalledHeader(b"")
        with (patch.object(web_transport.socket, "getaddrinfo", side_effect=dns_for("93.184.216.34")),
              patch.object(web_transport.socket, "socket", return_value=stream),
              self.assertRaises(ToolProblem) as caught):
            web_page._read("http://www.example.org/guide", remaining)
        self.assertEqual(caught.exception.code, "web_request_timeout")
        self.assertTrue(received)
        self.assertTrue(stream.closed)

    def test_cancellation_returns_while_dns_is_blocked_and_prevents_connecting_after_dns(self):
        entered = threading.Event()
        release = threading.Event()
        ended = threading.Event()
        cancelled = threading.Event()
        within_deadline = web_page.within_web_deadline

        def resolver(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise AssertionError("Fixture did not release DNS")
            return dns_for("93.184.216.34")(*args, **kwargs)

        def tracked(operation, **kwargs):
            def worker(remaining):
                try:
                    return operation(remaining)
                finally:
                    ended.set()
            return within_deadline(worker, **kwargs)

        def cancel_after_start():
            if entered.wait(5):
                cancelled.set()

        trigger = threading.Thread(target=cancel_after_start)
        trigger.start()
        with (patch.object(web_page, "within_web_deadline", side_effect=tracked),
              patch.object(web_transport.socket, "getaddrinfo", side_effect=resolver),
              patch.object(web_transport.socket, "socket") as sockets):
            started = time.monotonic()
            try:
                with self.assertRaises(ToolProblem) as caught:
                    web_page.read_web_page("http://www.example.org/guide", cancel=cancelled.is_set)
                self.assertEqual(caught.exception.code, "web_request_cancelled")
                self.assertLess(time.monotonic() - started, 2)
                self.assertFalse(ended.is_set())
            finally:
                release.set()
                trigger.join(5)
                self.assertTrue(ended.wait(5))
            sockets.assert_not_called()
