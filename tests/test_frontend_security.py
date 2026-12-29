import os
from html.parser import HTMLParser
from pathlib import Path

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django

django.setup()

from django.conf import settings
from django.http import HttpResponse
from django.template.loader import render_to_string
from django.test import RequestFactory, SimpleTestCase, override_settings

from core.middleware import ContentSecurityPolicyMiddleware

TEST_STORAGES = {
    "default": {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
    },
    "staticfiles": {
        "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
    },
}


class _ScriptTagCollector(HTMLParser):
    def __init__(self):
        super().__init__()
        self.scripts = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() == "script":
            self.scripts.append(dict(attrs))


@override_settings(STORAGES=TEST_STORAGES)
class TestFrontendDataSecurity(SimpleTestCase):
    def test_frontend_data_is_inert_and_script_breakout_is_escaped(self):
        probe = '</script><script id="xss-probe">window.XSS_PROBE=true</script>'
        html = render_to_string(
            "index.html",
            {
                "frontend_data": {
                    "injectedSetup": {
                        "instrument": {"name": probe, "epic": "XSS"},
                    },
                    "injectedPublicActivity": {
                        "items": [{"type": "git_commit", "message": probe}],
                    },
                },
                "show_account_summary": False,
                "show_account_total_performance": False,
                "show_est_annual_return": False,
            },
        )

        parser = _ScriptTagCollector()
        parser.feed(html)
        self.assertNotIn('<script id="xss-probe">', html)
        self.assertIn("\\u003C/script\\u003E", html)
        self.assertFalse(any(tag.get("id") == "xss-probe" for tag in parser.scripts))

        executable_inline = [
            tag
            for tag in parser.scripts
            if not tag.get("src") and tag.get("type") != "application/json"
        ]
        self.assertEqual(executable_inline, [])
        self.assertTrue(any(tag.get("id") == "ds-data" for tag in parser.scripts))

    def test_template_contains_no_raw_safe_json_script(self):
        source = (Path(settings.BASE_DIR) / "templates" / "index.html").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("|safe", source)
        self.assertNotIn("window.dsData", source)
        self.assertIn('frontend_data|json_script:"ds-data"', source)

    def test_external_data_html_helpers_escape_before_insertion(self):
        source = (Path(settings.BASE_DIR) / "static" / "js" / "app_main.js").read_text(
            encoding="utf-8"
        )
        self.assertIn("let s = escapeHtml(String(text));", source)
        self.assertIn("const safeTitle = escapeHtml(c.title || '');", source)
        self.assertNotIn("'<span class=\"nocaps inst-strong\">' + name +", source)
        self.assertNotIn("'<span class=\"side-strong\">' + side +", source)

    def test_template_loads_the_content_hashed_main_bundle_directly(self):
        template = (Path(settings.BASE_DIR) / "templates" / "index.html").read_text(
            encoding="utf-8"
        )
        self.assertIn("{% static 'js/app_main.js' %}", template)
        self.assertNotIn("{% static 'js/app.js' %}", template)
        self.assertNotIn("data-main-minified", template)

    def test_frontend_state_helpers_avoid_unsafe_randomness_and_regexes(self):
        source = (Path(settings.BASE_DIR) / "static" / "js" / "app_main.js").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("'pie' + Math.random()", source)
        self.assertNotIn("document.cookie.match('(^|;)\\s*' + name", source)
        self.assertIn("document.cookie.split(';')", source)


class TestContentSecurityPolicy(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.middleware = ContentSecurityPolicyMiddleware(
            lambda request: HttpResponse("ok")
        )

    def test_public_policy_blocks_inline_scripts_and_objects(self):
        response = self.middleware(self.factory.get("/"))
        policy = response["Content-Security-Policy"]
        script_directive = next(
            directive.strip()
            for directive in policy.split(";")
            if directive.strip().startswith("script-src ")
        )
        self.assertNotIn("'unsafe-inline'", script_directive)
        self.assertIn("script-src-attr 'none'", policy)
        self.assertIn("object-src 'none'", policy)
        self.assertIn("frame-ancestors 'self'", policy)
