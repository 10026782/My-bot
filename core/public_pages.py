"""Public home and privacy pages for the Google OAuth consent screen.

Google asks for an application home page and a privacy policy link on an
authorized domain before an OAuth app can be published to production. These
two pages are static, hold no personal data, and need no sign-in.
"""

_STYLE = (
    "body{font-family:system-ui,-apple-system,Segoe UI,Arial,sans-serif;"
    "max-width:720px;margin:40px auto;padding:0 20px;line-height:1.6;color:#222}"
    "h1{font-size:1.6em}h2{font-size:1.15em;margin-top:1.6em}"
    "a{color:#1a5fb4}footer{margin-top:3em;font-size:.9em;color:#666}"
)

LAST_UPDATED = "December 21, 2026"


def _page(title: str, body: str) -> str:
    return (
        "<!DOCTYPE html>\n"
        '<html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{title}</title><style>{_STYLE}</style></head><body>"
        f"{body}"
        '<footer><a href="/about">Home</a> · <a href="/privacy">Privacy policy</a></footer>'
        "</body></html>\n"
    )


def home_page_html() -> str:
    return _page(
        "Boss Bot",
        "<h1>Boss Bot</h1>"
        "<p>Boss Bot is a private business assistant run by its owner for their own "
        "businesses. It works through Telegram and helps the owner manage tasks, "
        "leads, finances and documents.</p>"
        "<p>It is not offered to the public, and there is no sign-up. When the owner "
        "connects their own Google account, the assistant can read and organize their "
        "Gmail, Google Drive and Google Calendar on their instructions.</p>"
        '<p>Read the <a href="/privacy">privacy policy</a>.</p>',
    )


def privacy_page_html() -> str:
    return _page(
        "Boss Bot · Privacy policy",
        "<h1>Privacy policy</h1>"
        f"<p>Last updated: {LAST_UPDATED}</p>"
        "<p>Boss Bot is a private assistant used only by its owner. This page explains "
        "what it does with data from the owner's Google account.</p>"
        "<h2>What the app accesses</h2>"
        "<p>With the owner's permission, the app uses the Google account that the owner "
        "connected, and no one else's:</p>"
        "<ul>"
        "<li>Gmail: to read, label and draft or send mail when the owner asks.</li>"
        "<li>Google Drive: to save and read the owner's files, including backups of the "
        "app's own database.</li>"
        "<li>Google Calendar: to read and add events in the owner's calendar.</li>"
        "</ul>"
        "<h2>How the data is used</h2>"
        "<p>Data is used only to carry out the owner's requests and to run the assistant "
        "for the owner. It is not sold, not used for advertising, and not shared with anyone "
        "else, apart from the service providers the app runs on (hosting, database and "
        "AI model providers), which process it only to provide their service.</p>"
        "<p>The app's use of information received from Google APIs adheres to the "
        '<a href="https://developers.google.com/terms/api-services-user-data-policy">'
        "Google API Services User Data Policy</a>, including the Limited Use "
        "requirements.</p>"
        "<h2>Storage and deletion</h2>"
        "<p>Records the app keeps are stored in its own database and in the owner's "
        "Google Drive. The owner can disconnect the app at any time from their Google "
        "account's security settings, and can delete the stored records.</p>"
        "<h2>Contact</h2>"
        "<p>For questions about this policy, write to the support email shown on this "
        "app's Google sign-in screen.</p>",
    )
