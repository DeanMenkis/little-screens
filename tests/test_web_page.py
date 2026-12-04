"""Static checks on web/index.html + web/app.js: CSP, no external requests, element ids exist."""
from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

WEB = Path(__file__).resolve().parent.parent / "web"
HTML = (WEB / "index.html").read_text()
APP = (WEB / "app.js").read_text()


def test_csp_present_and_strict():
    m = re.search(r'Content-Security-Policy" content="([^"]+)"', HTML)
    assert m
    csp = m.group(1)
    for part in ("default-src 'self'", "connect-src wss:", "img-src 'self' data: blob:", "style-src 'self' 'unsafe-inline'", "script-src 'self'"):
        assert part in csp
    assert "unsafe-eval" not in csp and "script-src 'self' 'unsafe" not in csp


def test_no_inline_scripts_and_no_external_urls():
    scripts = re.findall(r"<script\b([^>]*)>(.*?)</script>", HTML, re.S)
    assert scripts
    for attrs, body in scripts:
        assert "src=" in attrs and not body.strip()
        assert not re.search(r'src="(https?:)?//', attrs)
    assert not re.search(r'(src|href)="https?://', HTML)
    assert "unpkg" not in HTML and "jsdelivr" not in HTML
    for f in ("vendor/mqtt.min.js", "vendor/gifuct.js", "oled.js", "crypto.js", "app.js"):
        assert (WEB / f).exists() and f in HTML


def test_app_ids_exist_in_html():
    ids = set(re.findall(r'id="([^"]+)"', HTML))
    used = set(re.findall(r"\$\('([A-Za-z0-9_]+)'\)", APP))
    assert used - ids == set()


def test_no_sender_name_left():
    assert "sName" not in HTML and "settings.name" not in APP


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_node_check_all_js():
    for f in list(WEB.glob("*.js")) + list((WEB / "vendor").glob("*.js")):
        subprocess.run(["node", "--check", str(f)], check=True)
