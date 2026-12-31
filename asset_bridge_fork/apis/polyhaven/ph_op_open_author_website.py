import re
import urllib.parse
from threading import Thread
from urllib.parse import urlsplit

from bpy.props import StringProperty
from bpy.types import Operator

from ...helpers import http
from ...helpers.main_thread import run_in_main_thread

_EMAIL_RE = re.compile(r"^[^@\s/<>\"']+@[^@\s/<>\"']+\.[^@\s/<>\"']+$")


def validate_author_link(url) -> str:
    """Return URL if https:// (with host) or a validated mailto:, otherwise ''."""
    if not isinstance(url, str):
        return ""
    url = url.strip()
    if url.lower().startswith("mailto:"):
        email = url[len("mailto:"):].strip()
        return f"mailto:{email}" if _EMAIL_RE.match(email) else ""
    try:
        parts = urlsplit(url)
    except ValueError:
        return ""
    if parts.scheme.lower() == "https" and parts.hostname:
        return url
    return ""


def author_link_from_data(data: dict) -> str:
    if not isinstance(data, dict):
        return ""
    link = validate_author_link(data.get("link"))
    if link:
        return link
    email = data.get("email")
    if isinstance(email, str):
        return validate_author_link(f"mailto:{email.strip()}")
    return ""


def lookup_author_website(author):
    """Synchronous worker body: look up author URL safely and queue wm.url_open on main thread."""
    from ...operators.op_report_message import report_message

    quoted_author = urllib.parse.quote(str(author or ""), safe="")
    try:
        data = http.get_json(f"https://api.polyhaven.com/author/{quoted_author}", timeout=15)
    except (OSError, ValueError) as error:
        report_message("ERROR", f"Could not look up {author}:\n{error}", main_thread=True)
        return None

    link = author_link_from_data(data)
    if not link:
        report_message("WARNING", f"No valid website found for {author}", main_thread=True)
        return None

    run_in_main_thread(bpy_url_open, args=(), kwargs={"url": link})
    return link


def bpy_url_open(**kwargs):
    import bpy
    return bpy.ops.wm.url_open(**kwargs)


class AB_OT_open_ph_author_website(Operator):
    """Open the website of the given author"""
    bl_idname = "asset_bridge.open_ph_author_website"
    bl_label = "Open Ph Author Website"
    bl_options = {"REGISTER"}

    author_name: StringProperty()

    def execute(self, context):
        Thread(target=lookup_author_website, args=(self.author_name,), daemon=True).start()
        return {"FINISHED"}
