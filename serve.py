"""Serve the private dashboard with the most recent local usage snapshot."""

import argparse
import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

class TemplateError(ValueError):
    pass


def insert_json(page, element_id, value):
    tag = re.compile(
        r'(<script\b(?=[^>]*\sid=["\x27]' + re.escape(element_id) + r'["\x27])[^>]*>).*?(</script>)',
        re.DOTALL | re.IGNORECASE,
    )
    data = json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
    # Keep JSON values from ending the script element.
    data = data.replace("<", r"\u003c").replace(">", r"\u003e").replace("&", r"\u0026")
    page, count = tag.subn(lambda match: match[1] + data + match[2], page)
    if count != 1:
        raise TemplateError(f"Dashboard needs exactly one {element_id} element")
    return page


def read_json(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{path.name} must contain a JSON object")
    return value


def render(template_path, snapshot_path):
    template = template_path.read_text(encoding="utf-8")
    page = insert_json(template, "usage-snapshot", read_json(snapshot_path))
    settings_path = snapshot_path.with_name("dashboard.json")
    if settings_path.is_file():
        page = insert_json(page, "private-accounts", read_json(settings_path))
    return page.encode("utf-8")


class Dashboard(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_page(True)

    def do_HEAD(self):
        self.send_page(False)

    def send_page(self, include_body):
        if urlsplit(self.path).path not in ("/", "/usage", "/usage/"):
            self.send_error(404)
            return
        try:
            page = render(self.server.template_path, self.server.snapshot_path)
        except TemplateError:
            self.send_error(503, "Dashboard template is missing a required JSON element")
            return
        except (OSError, ValueError):
            self.send_error(503, "Usage snapshot temporarily unavailable")
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(page)))
        self.end_headers()
        if include_body:
            self.wfile.write(page)

    def log_message(self, *args):
        pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=18812)
    parser.add_argument("--template", default=Path(__file__).with_name("index.html"), type=Path)
    parser.add_argument("--state-dir", default=Path(".local"), type=Path)
    args = parser.parse_args()
    with ThreadingHTTPServer(("127.0.0.1", args.port), Dashboard) as server:
        server.template_path = args.template
        server.snapshot_path = args.state_dir / "usage.json"
        server.serve_forever()


if __name__ == "__main__":
    main()
