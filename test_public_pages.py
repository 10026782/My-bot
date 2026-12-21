"""Public home and privacy pages used on the Google OAuth consent screen.

app.py starts the whole bot on import, so this test runs the page builders
from app.py's source on their own.
"""
import ast
import re

_NAMES = {"_PUBLIC_PAGE_STYLE", "_PUBLIC_PAGE_UPDATED", "_public_page",
          "_public_home_html", "_public_privacy_html"}


def _load_pages():
    with open("app.py", encoding="utf-8") as f:
        src = f.read()
    tree = ast.parse(src)
    nodes = [n for n in tree.body
             if (isinstance(n, ast.FunctionDef) and n.name in _NAMES)
             or (isinstance(n, ast.Assign) and any(
                 isinstance(t, ast.Name) and t.id in _NAMES for t in n.targets))]
    ns = {}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "app.py", "exec"), ns)
    return src, ns


def test_app_registers_public_routes():
    src, _ = _load_pages()
    assert '@app.route("/about")' in src
    assert '@app.route("/privacy")' in src


def test_home_page_links_privacy_policy():
    _, ns = _load_pages()
    html = ns["_public_home_html"]()
    assert html.startswith("<!DOCTYPE html>")
    assert 'href="/privacy"' in html
    assert "Boss Bot" in html


def test_privacy_page_covers_google_data_and_limited_use():
    _, ns = _load_pages()
    html = ns["_public_privacy_html"]()
    for word in ("Gmail", "Google Drive", "Google Calendar", "Limited Use", "not sold"):
        assert word in html
    assert 'href="/about"' in html


def test_pages_hold_no_email_address_or_phone():
    _, ns = _load_pages()
    for html in (ns["_public_home_html"](), ns["_public_privacy_html"]()):
        assert not re.search(r"[\w.+-]+@[\w-]+\.[\w.]+", html)
        assert not re.search(r"\+?\d[\d\s-]{8,}\d", html)
