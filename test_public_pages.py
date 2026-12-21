"""Public home and privacy pages used on the Google OAuth consent screen."""
import re

from core.public_pages import home_page_html, privacy_page_html


def test_home_page_links_privacy_policy():
    html = home_page_html()
    assert html.startswith("<!DOCTYPE html>")
    assert 'href="/privacy"' in html
    assert "Boss Bot" in html


def test_privacy_page_covers_google_data_and_limited_use():
    html = privacy_page_html()
    for word in ("Gmail", "Google Drive", "Google Calendar", "Limited Use", "not sold"):
        assert word in html
    assert 'href="/about"' in html


def test_pages_hold_no_email_address_or_phone():
    for html in (home_page_html(), privacy_page_html()):
        assert not re.search(r"[\w.+-]+@[\w-]+\.[\w.]+", html)
        assert not re.search(r"\+?\d[\d\s-]{8,}\d", html)


def test_app_registers_public_routes():
    with open("app.py", encoding="utf-8") as f:
        src = f.read()
    assert '@app.route("/about")' in src
    assert '@app.route("/privacy")' in src
