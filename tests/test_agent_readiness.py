"""Regression tests for public content negotiation and website metadata.

Run with: python -m unittest discover -s tests -p 'test_agent_readiness.py'
Uses an isolated local database; no network or production data.
"""
import json
from datetime import datetime, timezone
import os
import tempfile
import unittest
from unittest.mock import patch, Mock
from xml.etree import ElementTree

from bs4 import BeautifulSoup

fd, TEST_DB_PATH = tempfile.mkstemp(prefix="ies-agent-readiness-", suffix=".sqlite")
os.close(fd)
os.environ["DATABASE_URL"] = "sqlite:///" + TEST_DB_PATH
os.environ["MONGODB_URI"] = ""
os.environ["ITEST_KEYPOINTS_AI_ENABLED"] = "false"
os.environ["SECRET_KEY"] = "test-only-secret"
# Never import production credentials into these tests.
from app import app
from agent_readiness import HTML, MARKDOWN, representation, STATIC_ROUTES
from extensions import db
from models import Book, User
from public_information import SITE_ORIGIN


class AgentReadinessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        app.config["TESTING"] = True
        with app.app_context():
            db.create_all()
            db.session.add_all([
                Book(id=11, title="JUPEB Science", author="IES", category="Science",
                     description="Study guide for the science faculty.", price_naira=1200,
                     chapters=["PRIVATE CHAPTER TITLE"]),
                Book(id=16, title="JUPEB Commercial", author="IES", category="Commercial",
                     description="Commercial guide.", price_naira=1500),
                User(id=1, full_name="PRIVATE STUDENT NAME", email="private-student@example.invalid"),
            ])
            db.session.commit()

    @classmethod
    def tearDownClass(cls):
        with app.app_context():
            db.session.remove()
            db.drop_all()
        try:
            os.unlink(TEST_DB_PATH)
        except FileNotFoundError:
            pass

    def setUp(self):
        self.client = app.test_client()

    def test_accept_quality(self):
        cases = {
            "": HTML,
            "*/*": HTML,
            "text/html": HTML,
            "text/markdown": MARKDOWN,
            "text/markdown; charset=utf-8": MARKDOWN,
            "text/markdown; charset=iso-8859-1": None,
            "text/html; q=1, text/markdown; q=0.2": HTML,
            "text/html; q=0.3, text/markdown; q=0.8": MARKDOWN,
            "text/html;q=0, text/markdown;q=0": None,
            "text/*": HTML,
            "text/html; charset=UTF-8": HTML,
            "text/markdown;charset=iso-8859-1,*/*;q=0.8": HTML,
            "application/json": None,
            "text/markdown;q=0,*/*;q=1": HTML,
            "text/html;q=0,*/*;q=1": MARKDOWN,
            "text/html;q=0.5,text/markdown;q=0.5": MARKDOWN,
            "text/markdown;q=0,*/*;q=1,text/markdown;charset=utf-8;q=0.8": HTML,
        }
        for header, expected in cases.items():
            with self.subTest(header=header):
                self.assertEqual(representation(header), expected)

    def test_every_public_route_and_alternate(self):
        # Public preview HTML may read only the pre-existing public sample
        # through Mongo. Fake it to avoid network access in this test.
        with patch("mongo_books.get_chapter_html", return_value="<p>PUBLIC SAMPLE ONLY</p>"):
            for path in [*STATIC_ROUTES.values(), "/preview/11", "/preview/16"]:
                with self.subTest(path=path):
                    html = self.client.get(path, headers={"Accept": HTML})
                    self.assertEqual(html.status_code, 200)
                    self.assertTrue(html.content_type.startswith(HTML))
                    self.assertIn("Accept", html.vary)
                    soup = BeautifulSoup(html.get_data(as_text=True), "html.parser")
                    self.assertEqual(soup.find("link", rel="canonical")["href"], SITE_ORIGIN + path)
                    self.assertEqual(soup.html.get("lang"), "en")
                    self.assertIsNotNone(soup.find("meta", property="og:image"))
                    self.assertIsNotNone(soup.find("meta", property="og:type"))
                    markdown = self.client.get(path, headers={"Accept": MARKDOWN})
                    self.assertEqual(markdown.status_code, 200)
                    self.assertIn("text/markdown", markdown.content_type)
                    self.assertIn("Accept", markdown.vary)
                    self.assertTrue(markdown.get_data(as_text=True).startswith("# "))
                    self.assertGreater(len(markdown.data), 100)
                    alias = "/index.md" if path == "/" else path + ".md"
                    alternate = self.client.get(alias)
                    self.assertEqual(alternate.status_code, 200)
                    self.assertEqual(alternate.data, markdown.data)
                    self.assertIn("rel=\"canonical\"", alternate.headers.get("Link"))
                    head = self.client.head(path, headers={"Accept": MARKDOWN})
                    self.assertEqual(head.status_code, 200)
                    self.assertFalse(head.data)
                    self.assertIn("Accept", head.vary)
                    no_match = self.client.get(path, headers={"Accept": "application/json"})
                    self.assertEqual(no_match.status_code, 406)
                    self.assertIn("Accept", no_match.vary)

    def test_public_footer_rolls_over_at_nigerian_new_year(self):
        # Both requests use the same loaded Flask app (warm worker).
        before = datetime(2027, 12, 31, 22, 59, 59, tzinfo=timezone.utc)
        after = datetime(2027, 12, 31, 23, 0, tzinfo=timezone.utc)
        with patch('app.datetime') as clock:
            for instant, expected in ((before, '2027'), (after, '2028')):
                clock.now.side_effect = lambda tz: instant.astimezone(tz)
                for path in ('/', '/about', '/services', '/contact', '/privacy', '/search'):
                    with self.subTest(path=path, year=expected):
                        response = self.client.get(path, headers={'Accept': HTML})
                        self.assertEqual(response.status_code, 200)
                        soup = BeautifulSoup(response.data, 'html.parser')
                        self.assertEqual(soup.select_one('footer #copyright-year').get_text(strip=True), expected)
                        self.assertIn('All rights reserved.', soup.footer.get_text())

    def test_home_metadata_and_semantics(self):
        response = self.client.get("/")
        soup = BeautifulSoup(response.data, "html.parser")
        structure = [int(heading.name[-1]) for heading in soup.find_all(["h1", "h2", "h3", "h4", "h5", "h6"])]
        self.assertEqual(structure.count(1), 1)
        self.assertTrue(all(current <= previous + 1 for previous, current in zip(structure, structure[1:])), structure)
        self.assertGreater(len(soup.get_text(" ", strip=True)), 500)
        self.assertIn("reveal", str(soup.find("noscript")))
        schema = json.loads(soup.find("script", type="application/ld+json").get_text())
        self.assertEqual(schema["@type"], "Organization")
        self.assertEqual(schema["url"], SITE_ORIGIN + "/")
        self.assertIn("description", schema)
        self.assertEqual(schema["address"]["addressCountry"], "NG")
        self.assertTrue(schema["contactPoint"]["telephone"].startswith("+234"))
        self.assertEqual(schema["email"], "iglobalsedu@gmail.com")
        for link in soup.select('a[href^="/auth/login"]'):
            self.assertIn("nofollow", link.get("rel", []))

    def test_trust_pages(self):
        for path in ("/about", "/privacy", "/contact"):
            response = self.client.get(path)
            soup = BeautifulSoup(response.data, "html.parser")
            self.assertGreater(len(soup.get_text(" ", strip=True)), 500)
            self.assertEqual(len(soup.find_all("h1")), 1)
        home = BeautifulSoup(self.client.get("/").data, "html.parser")
        self.assertIsNotNone(home.find("a", href="/privacy"))
        self.assertIsNotNone(home.find("a", href="/contact"))

    def test_404_and_private_boundaries(self):
        for path in ("/__ora-404-probe-ok8j2bpl", "/preview/999999", "/preview/999999.md"):
            with self.subTest(path=path):
                response = self.client.get(path, headers={"Accept": MARKDOWN})
                self.assertEqual(response.status_code, 404)
                self.assertIn(MARKDOWN, response.content_type)
                self.assertIn("Accept", response.vary)
                self.assertIn("/sitemap.xml", response.get_data(as_text=True))
        self.assertEqual(self.client.get("/__ora-404-probe-ok8j2bpl").status_code, 404)
        for path in ("/api/nonexistent", "/admin/nonexistent", "/reading/11", "/library",
                     "/payment/11", "/subscribe", "/reading/11.md", "/api/book/11/chapter/0"):
            with self.subTest(path=path):
                response = self.client.get(path, headers={"Accept": MARKDOWN})
                self.assertNotIn(MARKDOWN, response.content_type)
                self.assertIn(response.status_code, (302, 401, 403, 404))
                self.assertEqual(response.headers.get("X-Robots-Tag"), "noindex, nofollow")

    def test_auth_redirect_unchanged(self):
        fake_client = Mock()
        fake_client.generate_pkce.return_value = {"code_verifier":"mock", "code_challenge":"mock"}
        fake_client.get_authorization_url.return_value = "https://example.invalid/sign-in"
        with patch("auth_routes.get_ica_client", return_value=fake_client), patch("auth_routes.store_oauth_state"):
            for accept in (HTML, MARKDOWN):
                response = self.client.get("/auth/login", headers={"Accept": accept})
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response.location, "https://example.invalid/sign-in")
                self.assertEqual(response.headers.get("X-Robots-Tag"), "noindex, nofollow")

    def test_public_markdown_excludes_private_state(self):
        with self.client.session_transaction() as session:
            session["_user_id"] = "1"
            session["_fresh"] = True
        with patch("mongo_books.get_chapter_html", side_effect=AssertionError("Markdown must not load chapters")):
            for path in ("/", "/search", "/preview/11", "/preview/11.md"):
                body = self.client.get(path, headers={"Accept": MARKDOWN}).get_data(as_text=True)
                for text in ("PRIVATE CHAPTER TITLE", "PRIVATE STUDENT NAME", "private-student@example.invalid"):
                    self.assertNotIn(text, body)
        result = self.client.get("/search?q=Science", headers={"Accept": MARKDOWN})
        self.assertIn("JUPEB Science", result.get_data(as_text=True))
        self.assertNotIn("JUPEB Commercial", result.get_data(as_text=True))
        self.assertEqual(result.headers.get("X-Robots-Tag"), "noindex, follow")

    def test_discovery_files(self):
        sitemap = self.client.get("/sitemap.xml")
        self.assertEqual(sitemap.status_code, 200)
        self.assertIn("application/xml", sitemap.content_type)
        root = ElementTree.fromstring(sitemap.data)
        ns = {"s":"http://www.sitemaps.org/schemas/sitemap/0.9"}
        locs = {i.text for i in root.findall(".//s:loc", ns)}
        self.assertEqual(locs, {SITE_ORIGIN + p for p in [*STATIC_ROUTES.values(), "/preview/11", "/preview/16"]})
        self.assertGreaterEqual(len(root.findall(".//s:lastmod", ns)), len(STATIC_ROUTES))
        llms = self.client.get("/llms.txt")
        self.assertEqual(llms.status_code, 200)
        self.assertTrue(llms.data.startswith(b"# iGlobals Educational Services"))
        self.assertIn(b"When to use", llms.data)
        import re
        for path in re.findall(r"\]\((/[^)]+)\)", llms.get_data(as_text=True)):
            self.assertEqual(self.client.get(path).status_code, 200)
        robots = self.client.get("/robots.txt").get_data(as_text=True)
        self.assertIn("Sitemap: " + SITE_ORIGIN + "/sitemap.xml", robots)
        self.assertIn("Disallow: /auth/", robots)
        self.assertIn("Disallow: /reading", robots)


if __name__ == "__main__":
    unittest.main()
