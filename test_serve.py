import json
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from pathlib import Path
from http.server import ThreadingHTTPServer

from serve import Dashboard, TemplateError, render


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.page = Path(folder.name) / "page.html"
        self.snapshot = Path(folder.name) / "usage.json"
        self.marker = '<script type="application/json" id="usage-snapshot">{}</script>'
        self.page.write_text(self.marker, encoding="utf8")

    def test_roundtrip(self):
        self.assertEqual(render(self.page, self.snapshot).decode(), self.marker)
        data = {"login": "</script><!-- &\u2028"}
        self.snapshot.write_text(json.dumps(data), encoding="utf8")
        html = render(self.page, self.snapshot).decode()
        self.assertEqual(html.count("</script>"), 1)
        self.assertEqual(json.loads(html.split(">", 1)[1].rsplit("<", 1)[0]), data)

    def test_settings_are_injected_without_closing_the_script(self):
        tag = '<script type="application/json" id="private-accounts">{}</script>'
        self.page.write_text(self.marker + tag, encoding="utf8")
        settings = {"chatgpt-pro": {"login": "</script>"}, "hiddenProviders": ["devin"]}
        self.snapshot.with_name("dashboard.json").write_text(json.dumps(settings), encoding="utf-8-sig")
        page = render(self.page, self.snapshot).decode()
        self.assertEqual(page.count("</script>"), 2)
        self.assertEqual(json.loads(page.split('id="private-accounts">')[1].split("</script>")[0]), settings)

    def test_invalid_markers(self):
        for template in ("", self.marker * 2, self.marker.replace(" id=", " data-id=")):
            self.page.write_text(template, encoding="utf8")
            with self.assertRaises(TemplateError):
                render(self.page, self.snapshot)

    def test_routes_and_template_diagnostic(self):
        with ThreadingHTTPServer(("127.0.0.1", 0), Dashboard) as server:
            server.template_path, server.snapshot_path = self.page, self.snapshot
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                for route, expected in (("/", 200), ("/usage", 200), ("/usage/", 200), ("/usage.json", 404), ("/state/usage.json", 404)):
                    with self.subTest(route=route):
                        client = HTTPConnection(*server.server_address, timeout=2)
                        client.request("GET", route)
                        self.assertEqual(client.getresponse().status, expected)
                        client.close()
                self.page.write_text("no marker", encoding="utf8")
                client = HTTPConnection(*server.server_address, timeout=2)
                client.request("HEAD", "/usage")
                response = client.getresponse()
                self.assertEqual(response.status, 503)
                self.assertIn("template", response.reason.lower())
                client.close()
            finally:
                server.shutdown()
                thread.join()


if __name__ == "__main__":
    unittest.main()
