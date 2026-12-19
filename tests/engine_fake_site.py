"""A local fake site for the process host's real-engine test.

tests/test_aio_core_proc_engine.py runs the REAL aio-dl.py through the engine
process bootstrap (aio_core/hosts/engine_child.py, `--prepare
tests.engine_fake_site:install`) against an HTTP server on 127.0.0.1 that the
test starts, so a download can be killed mid-chapter and resumed exactly as a
Stop does it (plan sync-temp/plans/android-shared-ui.md §17.7).

install() runs inside the engine process before aio-dl.py is imported and puts
LocalSite first in the handler registry. The server's base URL comes from
AIO_FAKE_SITE (the job's env); the series URL is `<base>/series/local`.
Pages are `<base>/img/<chapter>/<page>.png`: the test's server serves them.
With AIO_FAKE_TEXT set, each chapter also starts with a prose block.
"""

from __future__ import annotations

import os

from sites.base import BaseSiteHandler, SiteComicContext

TITLE = "Local Kill Test"
CHAPTERS = 3
PAGES = 6


class LocalSite(BaseSiteHandler):
    name = "localfake"
    domains = ["127.0.0.1"]

    def configure_session(self, scraper, args):
        pass

    def fetch_comic_context(self, url, scraper, make_request):
        return SiteComicContext(comic={"title": TITLE}, title=TITLE, identifier="local-kill-test")

    def extract_additional_metadata(self, context):
        return {}

    def get_chapters(self, context, scraper, language, make_request):
        return [{"hid": f"lk{i}", "chap": str(i), "title": f"Chapter {i}"} for i in range(1, CHAPTERS + 1)]

    def get_chapter_images(self, chapter, scraper, make_request):
        base = os.environ["AIO_FAKE_SITE"]
        prose = [{"type": "text", "title": f"Prose {chapter['chap']}", "paragraphs": ["one", "two"]}]
        return (prose if os.environ.get("AIO_FAKE_TEXT") else []) + \
            [f"{base}/img/{chapter['chap']}/{p}.png" for p in range(1, PAGES + 1)]


def install() -> None:
    import sites
    # A tuple, read by name at every lookup (sites.get_handler_for_url).
    sites._REGISTERED_HANDLERS = (LocalSite(), *sites._REGISTERED_HANDLERS)
