"""console_assets: an empty-shell console (home page fine, static files 404) must raise a critical alert."""
import importlib.util
import io
import urllib.error
from pathlib import Path

spec = importlib.util.spec_from_file_location("ep_health_watch", Path(__file__).with_name("ep-health-watch.py"))
hw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hw)

HOME_PAGE = (
    '<link rel="stylesheet" href="/_next/static/chunks/a.css"/>'
    '<script src="/_next/static/chunks/b.js"></script><script src="/_next/static/chunks/c.js"></script>'
    '<img src="/logo.png">'
)


class Resp(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def make_opener(served, page=HOME_PAGE):
    seen = []

    def opener(url):
        seen.append(url)
        path = url.split("127.0.0.1:9999", 1)[1]
        if path == "/":
            return Resp(page.encode())
        if path in served:
            return Resp(b"x")
        raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)

    opener.seen = seen
    return opener


def test_all_static_files_served_is_ok():
    served = {"/_next/static/chunks/a.css", "/_next/static/chunks/b.js", "/_next/static/chunks/c.js"}
    out = hw.check_console_assets("http://127.0.0.1:9999", make_opener(served))
    assert out["alerts"] == [] and out["details"]["assets"] == 3 and out["details"]["checked"] == 3


def test_missing_static_directory_is_critical():
    out = hw.check_console_assets("http://127.0.0.1:9999", make_opener(set()))
    assert [a["id"] for a in out["alerts"]] == ["console:static_missing"]
    assert out["alerts"][0]["level"] == "critical"
    assert out["details"]["missing"][0].startswith("/_next/static/")


def test_one_missing_file_is_enough():
    served = {"/_next/static/chunks/a.css", "/_next/static/chunks/b.js"}
    out = hw.check_console_assets("http://127.0.0.1:9999", make_opener(served))
    assert out["alerts"][0]["level"] == "critical" and out["details"]["missing"] == ["/_next/static/chunks/c.js"]


def test_unreachable_console_is_a_warning_not_a_false_critical():
    def down(url):
        raise ConnectionRefusedError()

    out = hw.check_console_assets("http://127.0.0.1:9999", down)
    assert [a["id"] for a in out["alerts"]] == ["console:unreachable"] and out["alerts"][0]["level"] == "warn"


def test_page_without_static_references_warns_instead_of_passing_silently():
    out = hw.check_console_assets("http://127.0.0.1:9999", make_opener(set(), page="<html>hello</html>"))
    assert [a["id"] for a in out["alerts"]] == ["console:no_assets"]
