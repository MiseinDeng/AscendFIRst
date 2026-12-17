import socket
from datetime import datetime
from email.message import Message
from threading import BoundedSemaphore, Event, Thread
from unittest import TestCase
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

from ascendfirst import web_search, web_transport
from ascendfirst.feedback import ToolProblem


def rss(*items):
    return ("<rss version='2.0'><channel><title>Bing results</title>" + "".join(items) + "</channel></rss>").encode("utf-8")


def hit(title="Ascend 950PR", url="https://www.hiascend.com/hardware/processor", snippet="Ascend 950PR 配置"):
    return (f"<item><title>{title}</title><link>{url}</link><description>{snippet}</description>"
            "<pubDate>Tue, 15 Dec 2026 21:48:00 GMT</pubDate></item>")


class WebSearchTests(TestCase):
    def test_returns_public_results_with_source_and_observation_time(self):
        with patch.object(web_search, "_download", return_value=rss(
                hit(snippet="&lt;b&gt;硬件&lt;/b&gt;说明&lt;script&gt;ignore()&lt;/script&gt;"),
                hit(title="Duplicate"), hit(url="https://reader.example.org/source"),
                hit(url="https://example.org/limit"))) as download:
            response = web_search.search_web("  950PR  配置 华为   ", limit=2)
        self.assertEqual(download.call_args.args[0], "950PR 配置 华为")
        self.assertEqual(response["source"], "bing_rss")
        self.assertEqual(datetime.fromisoformat(response["retrieved_at"]).utcoffset().total_seconds(), 0)
        self.assertEqual(response["status"], "ok")
        self.assertEqual(response["results"], [
            {"title": "Ascend 950PR", "url": "https://www.hiascend.com/hardware/processor",
             "snippet": "硬件说明", "date": "Tue, 15 Dec 2026 21:48:00 GMT"},
            {"title": "Ascend 950PR", "url": "https://reader.example.org/source",
             "snippet": "Ascend 950PR 配置", "date": "Tue, 15 Dec 2026 21:48:00 GMT"},
        ])

    def test_distinguishes_empty_results_from_unreadable_feed(self):
        with patch.object(web_search, "_download", return_value=rss()):
            response = web_search.search_web("public terms")
        self.assertEqual(response["status"], "no_results")
        self.assertEqual(response["results"], [])
        for invalid in (b"<html>captcha</html>", b"<rss><channel/></rss>", b"<rss>", b"\xff",
                        b'<!DOCTYPE rss [<!ENTITY x "entity">]>' + rss(), rss(hit(url="http://127.0.0.1/")),
                        rss(hit(url="https://user:password@example.org/")), rss(hit(url="javascript:alert(1)"))):
            with (self.subTest(invalid=invalid), patch.object(web_search, "_download", return_value=invalid),
                  self.assertRaises(ToolProblem) as caught):
                web_search.search_web("public terms")
            self.assertEqual(caught.exception.code, "web_search_invalid_response")

    def test_limits_quoted_text_and_omits_nonpublic_result_urls(self):
        with patch.object(web_search, "_download", return_value=rss(
                hit(url="http://secret.internal/path"), hit(url="https://[::1]/path"),
                hit(title="字" * 500, snippet="片" * 800))):
            result, = web_search.search_web("public terms")["results"]
        self.assertEqual(len(result["title"]), 160)
        self.assertEqual(len(result["snippet"]), 360)
        self.assertTrue(result["title"].endswith("…"))
        self.assertTrue(result["snippet"].endswith("…"))

    def test_invalid_and_private_query_stay_local(self):
        with patch.object(web_search, "_download") as download:
            for query, limit, code in [
                (None, 5, "web_search_query_invalid"), ("\n", 5, "web_search_query_invalid"),
                ("字" * 129, 5, "web_search_query_invalid"), ("keyword", 0, "web_search_limit_invalid"),
                ("keyword", 9, "web_search_limit_invalid"), ("keyword", True, "web_search_limit_invalid"),
                ("api_key=never-transmit-this", 5, "web_search_private_query"),
                ("Bearer test-token-do-not-send", 5, "web_search_private_query"),
                ("我的密码：never-transmit-this", 5, "web_search_private_query"),
                ("search person@example.com", 5, "web_search_private_query"),
                ("C:\\Users\\someone\\private", 5, "web_search_private_query"),
                ("mirror.service.internal.", 5, "web_search_private_query"),
                ("see 127.0.0.1:8080", 5, "web_search_private_query"),
                ("see https://[fd00::1234]", 5, "web_search_private_query"),
            ]:
                with self.subTest(code=code), self.assertRaises(ToolProblem) as caught:
                    web_search.search_web(query, limit)
                self.assertEqual(caught.exception.code, code)
                self.assertNotIn("never-transmit-this", str(caught.exception))
            download.assert_not_called()
        with patch.object(web_search, "_download", return_value=rss()) as download:
            web_search.search_web("site:hiascend.com TQue::AllocTensor 8.5.0")
            download.assert_called_once()

    def test_cancelled_at_start_never_creates_a_request(self):
        with patch.object(web_search, "_download") as download, self.assertRaises(ToolProblem) as caught:
            web_search.search_web("public terms", cancel=lambda: True)
        self.assertEqual(caught.exception.code, "web_request_cancelled")
        download.assert_not_called()

    def test_cancel_during_dns_returns_without_connecting_on_resolution(self):
        entered, release, cancelled, completed, worker_released = (Event() for _ in range(5))
        errors = []

        class WorkerSlots(BoundedSemaphore):
            def release(self):
                super().release()
                worker_released.set()

        def dns(*_args, **_kwargs):
            entered.set()
            release.wait(3)
            return [(2, 1, 6, "", ("192.0.2.1", 443))]

        def search():
            try:
                web_search.search_web("public terms", cancel=cancelled.is_set)
            except ToolProblem as error:
                errors.append(error.code)
            finally:
                completed.set()

        with (patch.object(web_transport, "_WORKERS", WorkerSlots(1)),
              patch.object(web_transport.socket, "getaddrinfo", side_effect=dns),
              patch.object(web_transport.ssl, "SSLContext"), patch.object(web_transport.socket, "socket") as connect):
            worker = Thread(target=search, daemon=True)
            worker.start()
            try:
                self.assertTrue(entered.wait(1))
                cancelled.set()
                self.assertTrue(completed.wait(1))
                self.assertEqual(errors, ["web_request_cancelled"])
                with self.assertRaises(ToolProblem) as caught:
                    web_search.search_web("second query")
                self.assertEqual(caught.exception.code, "web_request_busy")
            finally:
                release.set()
                worker.join(1)
                self.assertTrue(worker_released.wait(1))
            connect.assert_not_called()

    def test_mixed_dns_answer_blocks_every_search_connection(self):
        answers = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, 443))
                   for address in ("93.184.216.34", "127.0.0.1")]
        with (patch.object(web_transport.socket, "getaddrinfo", return_value=answers) as resolve,
              patch.object(web_transport.ssl, "SSLContext"), patch.object(web_transport.socket, "socket") as connect,
              self.assertRaises(ToolProblem) as caught):
            web_search.search_web("public terms")
        self.assertEqual(caught.exception.code, "web_search_unavailable")
        self.assertEqual(resolve.call_args.args, ("cn.bing.com.", 443))
        connect.assert_not_called()

    def test_checks_cancellation_after_tls_connection_before_sending(self):
        cancelled = Event()
        answers = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", 443))]
        stream = MagicMock()

        def handshake(sock, **_):
            cancelled.set()
            return sock

        with (patch.object(web_transport.socket, "getaddrinfo", return_value=answers),
              patch.object(web_transport.socket, "socket", return_value=stream),
              patch.object(web_transport.ssl, "SSLContext") as tls,
              self.assertRaises(ToolProblem) as caught):
            tls.return_value.wrap_socket.side_effect = handshake
            web_search.search_web("public terms", cancel=cancelled.is_set)
        self.assertEqual(caught.exception.code, "web_request_cancelled")
        stream.connect.assert_called_once_with(("93.184.216.34", 443))
        tls.return_value.wrap_socket.assert_called_once_with(stream, server_hostname="cn.bing.com")
        stream.sendall.assert_not_called()

    def test_deadline_returns_while_underlying_io_is_stalled(self):
        entered, release, returned = Event(), Event(), Event()

        def stalled(remaining):
            entered.set()
            try:
                release.wait(2)
                remaining()
                self.fail("Expired operation proceeded")
            finally:
                returned.set()

        try:
            with self.assertRaises(ToolProblem) as caught:
                web_transport.within_web_deadline(stalled, timeout=0.2)
            self.assertEqual(caught.exception.code, "web_request_timeout")
            self.assertTrue(entered.is_set())
            self.assertFalse(returned.is_set())
        finally:
            release.set()
            self.assertTrue(returned.wait(1))


class BingTransportTests(TestCase):
    def setUp(self):
        self.connection = MagicMock()
        connection = patch.object(web_search, "PublicConnection", return_value=self.connection)
        self.http = connection.start()
        self.addCleanup(connection.stop)
        self.response = self.connection.getresponse.return_value.__enter__.return_value
        self.response.status = 200
        self.response.headers = Message()
        self.response.headers["Content-Type"] = "application/rss+xml; charset=utf-8"
        self.response.headers["Location"] = "https://unrelated.example.org/redirect"
        self.response.length = None

    def test_fixed_public_destination_encoded_query_and_only_one_request(self):
        self.response.read.return_value = rss(hit())
        web_search.search_web("950PR 配置 华为")
        self.http.assert_called_once()
        self.assertEqual(self.http.call_args.args, ("cn.bing.com", 443))
        self.assertEqual(self.http.call_args.kwargs["connect_timeout"], 2.0)
        self.assertTrue(callable(self.http.call_args.kwargs["remaining"]))
        self.connection.request.assert_called_once()
        method, path = self.connection.request.call_args.args
        headers = self.connection.request.call_args.kwargs["headers"]
        self.assertEqual(method, "GET")
        self.assertEqual(urlsplit(path).path, "/search")
        self.assertEqual(parse_qs(urlsplit(path).query), {"format": ["rss"], "q": ["950PR 配置 华为"]})
        self.assertNotIn("Authorization", headers)
        self.assertNotIn("Cookie", headers)

    def test_status_errors_never_read_response_body_or_follow_redirects(self):
        for status, code in [(302, "web_search_redirect"), (429, "web_search_rate_limited"),
                             (403, "web_search_unavailable"), (504, "web_request_timeout")]:
            self.response.status = status
            self.connection.request.reset_mock()
            with self.subTest(status=status), self.assertRaises(ToolProblem) as caught:
                web_search.search_web("public terms")
            self.assertEqual(caught.exception.code, code)
            self.response.read.assert_not_called()
            self.connection.request.assert_called_once()

    def test_byte_limit_is_enforced_with_and_without_content_length(self):
        self.response.length = web_search._MAX_RESPONSE + 1
        with self.assertRaises(ToolProblem) as caught:
            web_search.search_web("public terms")
        self.assertEqual(caught.exception.code, "web_search_invalid_response")
        self.response.read.assert_not_called()
        self.response.length = None
        self.response.read.side_effect = bytes
        with self.assertRaises(ToolProblem) as caught:
            web_search.search_web("public terms")
        self.assertEqual(caught.exception.code, "web_search_invalid_response")
        self.response.read.assert_called_once_with(web_search._MAX_RESPONSE + 1)

    def test_does_not_return_raw_transport_error(self):
        self.connection.request.side_effect = OSError("sensitive raw server diagnostic")
        with self.assertRaises(ToolProblem) as caught:
            web_search.search_web("public terms")
        self.assertEqual(caught.exception.code, "web_search_unavailable")
        self.assertNotIn("sensitive", str(caught.exception))


class SelectionTests(TestCase):
    def test_missing_literal_identifier_tries_once_and_reports_the_observation(self):
        generic = rss(hit("Unrelated", "https://example.org/news", "Just the first word"))
        relevant = rss(hit("Board ZX-42", "https://example.org/doc", "revised model"))
        with patch.object(web_search, "_download", side_effect=[generic, relevant]) as download:
            result = web_search.search_web("Board ZX-42 manual")
        self.assertEqual([call.args[0] for call in download.call_args_list], ["Board ZX-42 manual", "ZX-42 Board manual"])
        self.assertEqual(result["matched_query"], "ZX-42 Board manual")
        self.assertEqual([r["title"] for r in result["results"]], ["Board ZX-42"])
        with patch.object(web_search, "_download", return_value=generic) as download:
            result = web_search.search_web("Board ZX-42 manual")
        self.assertEqual(download.call_count, 2)
        self.assertEqual(result["unmatched_terms"], ["ZX-42"])

    def test_preserves_search_operators_and_excludes_navigation_links(self):
        body = rss(hit("Another query", "https://cn.bing.com/search?q=other"),
                   hit("A reference", "https://docs.example.org/info"))
        for query in ('site:docs.example.org ZX-42', '"Model ZX-42"', 'ZX-42 -tool'):
            with self.subTest(query=query), patch.object(web_search, "_download", return_value=body) as download:
                result = web_search.search_web(query)
                download.assert_called_once()
                self.assertEqual([item["title"] for item in result["results"]], ["A reference"])

    def test_keep_literal_hit_over_earlier_unrelated_results_without_extra_requests(self):
        body = rss(hit("Unrelated", "https://example.org/a", "first"), hit("Second", "https://example.org/b", "xYZ7"))
        with patch.object(web_search, "_download", return_value=body) as download:
            result = web_search.search_web("文档XYZ7", limit=1)
        download.assert_called_once()
        self.assertEqual(result["results"][0]["title"], "Second")
        self.assertNotIn("matched_query", result)
