from __future__ import annotations
from typing import Dict, List
from urllib.parse import urljoin
from bs4 import BeautifulSoup
from .base import BaseSiteHandler, SearchHit, SiteComicContext
from .crawlee_utils import fetch_html_guarded
from .madara import madara_search_via_admin_ajax

class ManhuaUSSiteHandler(BaseSiteHandler):
    name = "manhuaus"
    domains = ("manhuaus.com", "www.manhuaus.com")
    _BASE_URL = "https://manhuaus.com"
    def configure_session(self, scraper, args) -> None:
        scraper.headers.update({"Referer": f"{self._BASE_URL}/"})
    def _make_soup(self, html: str) -> BeautifulSoup:
        return BeautifulSoup(html, "html.parser")
    def _fetch_html(self, url: str, scraper, make_request) -> str:
        return fetch_html_guarded(url, scraper, make_request, base_url=self._BASE_URL)
    def search(self, query: str, scraper, make_request, *, language: str = "en", limit: int = 20) -> List[SearchHit]:
        # ManhuaUS is a Madara WordPress site — reuse the shared admin-ajax
        # search helper (sites/madara.py:madara_search_via_admin_ajax).
        return madara_search_via_admin_ajax(
            base_url=self._BASE_URL, site_name=self.name, query=query, scraper=scraper, limit=limit,
        )
    def fetch_comic_context(self, url: str, scraper, make_request) -> SiteComicContext:
        soup = self._make_soup(self._fetch_html(url, scraper, make_request))
        title = soup.select_one("h1, .post-title")
        title = title.get_text(strip=True) if title else "Unknown"
        desc = soup.select_one(".summary__content p, .description-summary p")
        description = desc.get_text(strip=True) if desc else ""
        cover = soup.select_one(".summary_image img")
        cover = cover.get("src") if cover else None
        genres = [a.get_text(strip=True) for a in soup.select(".genres-content a")]
        slug = url.rstrip("/").split("/")[-1]
        return SiteComicContext(comic={"hid": slug, "title": title, "desc": description, "cover": cover, "genres": genres, "url": url}, title=title, identifier=slug, soup=soup)
    def get_chapters(self, context: SiteComicContext, scraper, language: str, make_request) -> List[Dict]:
        soup = context.soup or self._make_soup(self._fetch_html(context.comic.get("url"), scraper, make_request))
        def clean_num(t):
            return self._chapter_number_from_text(t) or t
        return [{"hid": link.get("href"), "chap": clean_num(link.get_text(strip=True)), "title": link.get_text(strip=True), "url": link.get("href"), "uploaded": None} for li in soup.select(".wp-manga-chapter") if (link := li.select_one("a"))]
    def get_chapter_images(self, chapter: Dict, scraper, make_request) -> List[str]:
        url = chapter.get("url")
        soup = self._make_soup(self._fetch_html(url, scraper, make_request))
        image_urls = []
        for img in soup.select(".read-container img, .reading-content img"):
            src = (
                img.get("data-src")
                or img.get("data-lazy-src")
                or img.get("data-cfsrc")
                or img.get("src")
            )
            if src:
                src = src.strip()
                if src:
                    image_urls.append(urljoin(url, src))
        return image_urls

