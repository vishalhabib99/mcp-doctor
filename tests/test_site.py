"""The website's pages: every link between them works, and search engines are told about each one."""
import re
from pathlib import Path

SITE = Path(__file__).parent.parent / "leaderboard"
BASE = "https://vishalhabib99.github.io/mcp-doctor/"


def test_every_page_is_in_the_sitemap_with_its_own_address():
    listed = set(re.findall(r"<loc>(.*?)</loc>", (SITE / "sitemap.xml").read_text(encoding="utf-8")))
    pages = {BASE + p.relative_to(SITE).as_posix().removesuffix("index.html"): p for p in SITE.rglob("index.html")}
    assert listed == set(pages)
    for url, page in pages.items():
        assert f'<link rel="canonical" href="{url}">' in page.read_text(encoding="utf-8")


def test_links_between_pages_and_sections_exist():
    for page in SITE.rglob("index.html"):
        text = page.read_text(encoding="utf-8")
        for link in re.findall(r'href="(?!https?:)([^"]+)"', text):
            path, _, anchor = link.partition("#")
            path = path.partition("?")[0]
            if path:
                target = page.parent / path
                assert target.exists() and (target.is_file() or (target / "index.html").exists()), (page, link)
            elif anchor:
                assert f'id="{anchor}"' in text, (page, link)
