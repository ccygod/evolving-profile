"""A console release must be runnable by itself, however the build was laid out."""
import importlib.util
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("deploy_console", Path(__file__).with_name("deploy-console.py"))
dc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dc)


def build(root, app):
    for path in (f"standalone/{app}server.js", "standalone/node_modules/next/server.js", f"standalone/{app}.next/BUILD_ID", "static/chunks/a.js"):
        (root / ".next" / path).parent.mkdir(parents=True, exist_ok=True)
        (root / ".next" / path).write_text("x")
    (root / "public").mkdir()
    (root / "public" / "icon.svg").write_text("x")
    return root / ".next"


@pytest.mark.parametrize("app", ["", "console/"])
def test_the_release_has_everything_beside_server_js(tmp_path, app):
    out = dc.assemble(build(tmp_path / "src", app), tmp_path / "release")
    for part in ("server.js", "node_modules/next/server.js", ".next/BUILD_ID", ".next/static/chunks/a.js", "public/icon.svg"):
        assert (out / part).is_file(), part


def test_a_build_without_a_server_is_refused(tmp_path):
    (tmp_path / "standalone").mkdir()
    with pytest.raises(SystemExit):
        dc.app_folder(tmp_path / "standalone")


def test_releases_are_numbered_on():
    assert dc.next_name(["console-ep7-20300101-r9", "console-ep7-20300102-r10", "console-other"], "20300103") == "console-ep7-20300103-r11"
