from __future__ import annotations

from datetime import datetime

from jinja2 import Environment, PackageLoader, select_autoescape

from .digest import Digest

_env = Environment(
    loader=PackageLoader("rss_digest", "templates"),
    autoescape=select_autoescape(["html", "j2"]),
)


def render_digest_html(digest: Digest, now: datetime | None = None) -> str:
    template = _env.get_template("digest.html.j2")
    return template.render(
        digest=digest,
        date=(now or datetime.now()).strftime("%Y-%m-%d"),
    )
