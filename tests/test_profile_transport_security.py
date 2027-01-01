"""Security and compatibility tests for public profile refresh transport and RSS."""
import base64
import json
from email.message import Message
from unittest import TestCase
from unittest.mock import MagicMock, patch
from urllib.request import Request
from xml.parsers.expat import ExpatError

from scripts import update_profile as profile


class ProfileTransportSecurityTest(TestCase):
    """Exercise credential scoping, redirect validation and transport bounds."""

    def test_reject_non_https_and_credentialed_urls_before_opening(self):
        """Reject unsafe schemes, missing hosts, credentials and nondefault ports."""
        urls = (
            "file:///etc/passwd",
            "http://api.github.com/user",
            "https:///user",
            "https://username@api.github.com/user",
            "https://username:password@api.github.com/user",
            "https://api.github.com:8443/user",
            "https://api.github.com/user#secret",
            "https://api.github.com/\nuser",
        )
        with patch.object(profile.urllib.request, "build_opener") as build:
            for url in urls:
                with self.subTest(url=url), self.assertRaises(ValueError):
                    profile.request_bytes(url)
            build.assert_not_called()

    def test_authorization_is_confined_to_authenticated_github_origin(self):
        """Do not send the synthetic token to lookalike or anonymous public endpoints."""
        cases = (
            ("https://api.github.com/user", True, True),
            ("https://API.GITHUB.COM:443/user", True, True),
            ("https://api.github.com/user", False, False),
            ("https://api.github.com.evil.invalid/user", True, False),
            ("https://blog.ox0.uk/rss/", True, False),
            ("https://youtrack.jetbrains.com/api/issues", False, False),
        )
        with patch.object(profile, "TOKEN", "synthetic-token"), patch.object(
            profile.urllib.request, "build_opener"
        ) as build:
            response = build.return_value.open.return_value.__enter__.return_value
            response.read.return_value = b"ok"
            for url, authenticated, authorized in cases:
                with self.subTest(url=url, authenticated=authenticated):
                    self.assertEqual(profile.request_bytes(url, authenticated=authenticated), b"ok")
                    req = build.return_value.open.call_args.args[0]
                    self.assertEqual(req.get_header("Authorization"), "Bearer synthetic-token" if authorized else None)
                    self.assertEqual(req.get_header("X-github-api-version"), "2022-11-28" if authorized else None)
                    self.assertIsInstance(build.call_args.args[0], profile._SameOriginHTTPSRedirect)

    def test_content_negotiation_and_http_methods(self):
        """Preserve the custom headers, HTTP methods, and body of supported request modes."""
        negotiation = profile.RequestHeaders(accept="application/xml", user_agent="test-agent")
        payload = b'{"query":"test"}'
        with (
            patch.object(profile, "TOKEN", "synthetic-token"),
            patch.object(profile.urllib.request, "build_opener") as build,
        ):
            response = build.return_value.open.return_value.__enter__.return_value
            response.read.return_value = b"ok"
            for data, method in ((None, "GET"), (payload, "POST"), (b"", "POST")):
                with self.subTest(method=method, data=data):
                    self.assertEqual(profile.request_bytes(
                        "https://api.github.com/graphql", negotiation=negotiation, data=data
                    ), b"ok")
                    req = build.return_value.open.call_args.args[0]
                    self.assertEqual(req.get_method(), method)
                    self.assertEqual(req.data, data)
                    self.assertEqual(req.get_header("Accept"), "application/xml")
                    self.assertEqual(req.get_header("User-agent"), "test-agent")
                    self.assertEqual(req.get_header("Content-type"), "application/json" if data is not None else None)
                    self.assertEqual(req.get_header("Authorization"), "Bearer synthetic-token")

    def test_same_origin_https_redirect_preserves_request_behavior(self):
        """Allow canonical same-origin redirects while retaining authorization."""
        handler = profile._SameOriginHTTPSRedirect()
        request = Request("https://api.github.com/original", headers={"Authorization": "Bearer synthetic-token"})
        redirected = handler.redirect_request(
            request, None, 302, "Found", {}, "https://api.github.com:443/relocated"
        )
        self.assertIsNotNone(redirected)
        self.assertEqual(redirected.full_url, "https://api.github.com:443/relocated")
        self.assertEqual(redirected.get_header("Authorization"), "Bearer synthetic-token")

    def test_cross_origin_and_downgrade_redirects_stop_before_network(self):
        """Refuse cross-host, HTTP downgrade and credentialed redirect locations."""
        for target in (
            "https://api.github.com.evil.invalid/data",
            "https://youtrack.jetbrains.com/data",
            "http://api.github.com/data",
            "https://user@api.github.com/data",
        ):
            with self.subTest(target=target):
                handler = profile._SameOriginHTTPSRedirect()
                parent = MagicMock()
                handler.add_parent(parent)
                headers = Message()
                headers["Location"] = target
                request = Request("https://api.github.com/original", headers={"Authorization": "Bearer synthetic-token"})
                with self.assertRaises(ValueError):
                    handler.http_error_302(request, MagicMock(), 302, "Found", headers)
                parent.open.assert_not_called()

    def test_transport_enforces_bounded_response(self):
        """Read at most one byte beyond the cap and reject oversized data."""
        with (
            patch.object(profile, "MAX_RESPONSE_BYTES", 4),
            patch.object(profile.urllib.request, "build_opener") as build,
        ):
            response = build.return_value.open.return_value.__enter__.return_value
            response.read.return_value = b"1234"
            self.assertEqual(profile.request_bytes("https://blog.ox0.uk/rss/", authenticated=False), b"1234")
            response.read.return_value = b"12345"
            with self.assertRaisesRegex(RuntimeError, "size limit"):
                profile.request_bytes("https://blog.ox0.uk/rss/", authenticated=False)
            response.read.assert_called_with(5)


class PublicRSSSecurityTest(TestCase):
    """Exercise safe RSS projection, including adversarial XML inputs."""

    def test_ordinary_feed_preserves_text_namespaces_and_cdata(self):
        """Parse normal RSS with namespace declarations and XML predefined entities."""
        data = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss xmlns:dc="http://purl.org/dc/elements/1.1/">
  <channel><item><title>Notes &amp; Tests</title>
  <link><![CDATA[https://blog.ox0.uk/notes/]]></link>
  <dc:creator>Author</dc:creator><description>Plain DOCTYPE text</description>
  </item></channel></rss>"""
        for encoded in (data, data.decode("utf-8").replace("UTF-8", "UTF-16").encode("utf-16")):
            with self.subTest(encoding=encoded[:2]):
                parsed = profile._parse_public_rss(encoded)
                self.assertEqual(parsed[0]["title"], "Notes & Tests")
                self.assertEqual(parsed[0]["http://purl.org/dc/elements/1.1/}creator"], "Author")
                self.assertEqual(parsed[0]["link"], "https://blog.ox0.uk/notes/")
                self.assertEqual(parsed[0]["description"], "Plain DOCTYPE text")

    def test_projection_preserves_first_direct_field_and_document_order(self):
        """Do not confuse nested metadata or namespaced titles with RSS fields."""
        xml = b"""<rss xmlns:other="urn:test"><channel>
        <item><other:title>Ignored</other:title><title>A<em>B</em>C</title>
        <title>Duplicate</title><description><title>Nested</title></description>
        <item><title>Nested item</title></item></item>
        <item><title/><title>Ignored duplicate</title><link>second</link></item>
        </channel></rss>"""
        items = profile._parse_public_rss(xml)
        self.assertEqual([item.get("title") for item in items], ["A", "Nested item", ""])
        self.assertEqual(items[0]["urn:test}title"], "Ignored")
        self.assertEqual(items[2]["link"], "second")

    def test_reject_excessive_nesting(self):
        """Abort before allocating an unbounded number of active parser frames."""
        xml = b"<a>" * 257 + b"</a>" * 257
        with self.assertRaisesRegex(RuntimeError, "nesting limit"):
            profile._parse_public_rss(xml)

    def test_reject_dtd_and_entities_in_utf8_and_utf16(self):
        """Reject declarations before expansion, independent of the input encoding."""
        doctypes = (
            '<!DOCTYPE rss><rss/>',
            '<!DOCTYPE rss [<!ENTITY custom "declared">]><rss>&custom;</rss>',
            '<!DOCTYPE rss [<!ENTITY remote SYSTEM "https://example.invalid/secret">]><rss>&remote;</rss>',
            '<!DOCTYPE rss SYSTEM "https://example.invalid/external.dtd"><rss/>',
        )
        for doctype in doctypes:
            for encoding in ("utf-8", "utf-16"):
                with (
                    self.subTest(doctype=doctype, encoding=encoding),
                    self.assertRaisesRegex(RuntimeError, "DTD|entity"),
                ):
                    profile._parse_public_rss(
                        (f'<?xml version="1.0" encoding="{encoding}"?>' + doctype).encode(encoding)
                    )

    def test_reject_oversized_or_malformed_rss(self):
        """Enforce the input cap and reject invalid XML rather than partially parsing."""
        with (
            patch.object(profile, "MAX_RSS_BYTES", 5),
            self.assertRaisesRegex(RuntimeError, "size limit"),
        ):
            profile._parse_public_rss(b"<rss/>")
        with self.assertRaises(ExpatError):
            profile._parse_public_rss(b"<rss><item></rss>")


class UpstreamTypeValidationTest(TestCase):
    """Reject malformed upstream payloads without creating partial profile data."""

    def test_article_manifest_variant_types_are_rejected(self):
        """An absent variant list or non-object variant is not a valid manifest."""
        for manifest in ({"variants": None}, {"variants": [None]}):
            payload = base64.b64encode(json.dumps(manifest).encode("utf-8")).decode("ascii")
            with (
                self.subTest(manifest=manifest),
                patch.object(profile, "public_github_json", return_value={"encoding": "base64", "content": payload}),
                self.assertRaises(TypeError),
            ):
                list(profile._article_variants("invalid"))

    def test_collaboration_detail_type_is_rejected(self):
        """Do not treat a malformed response as an empty activity history."""
        with (
            patch.object(profile, "github_json", return_value={"message": "invalid"}),
            self.assertRaises(TypeError),
        ):
            profile._verified_endpoint_activity("/repos/example/project/issues/1/comments", "commented")
