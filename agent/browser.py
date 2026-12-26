"""MCP server with one tool, open_page: how the reviewing agent reads the web.

    python -m agent.browser <log file>

It only reads public web pages. Every page it opened is kept in the log file, so the code
that called the agent can check that the links in its answer really came from a page."""
import ipaddress
import json
import logging
import socket
import sys
from pathlib import Path
from urllib.parse import urljoin, urlparse

MAX_TEXT = 14000
MAX_LINKS = 120


def is_public(url: str) -> bool:
    """http(s) on a public address: never this PC or the home network."""
    parts = urlparse(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return False
    try:
        found = socket.getaddrinfo(parts.hostname, None)
    except (socket.gaierror, UnicodeError):
        return False
    return all(ipaddress.ip_address(info[4][0].split("%")[0]).is_global for info in found)


def links_of(soup, url: str) -> list:
    base = soup.find("base", href=True)
    base = base["href"] if base else url
    seen, links = set(), []
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if href.startswith(("#", "javascript:", "tel:")):
            continue
        target = href if href.startswith("mailto:") else urljoin(base, href)
        if target.startswith(("http", "mailto:")) and target not in seen:
            seen.add(target)
            links.append({"text": " ".join(a.get_text(" ").split())[:90], "url": target})
    return links


def read_page(url: str) -> dict:
    """{"url", "text", "links"} or {"url", "error"}."""
    import job_scraper as js
    # The scraper's clean-up closes every Chrome window, the user's own too. Not while they work.
    js.kill_orphan_chromes = lambda log: None
    log = logging.getLogger("agent.browser")
    if not is_public(url):
        return {"url": url, "error": "not a public web address"}
    if any(d in urlparse(url).netloc.lower() for d in js.BLOCKED_DOMAINS):
        return {"url": url, "error": "this site doesn't allow automated reading"}
    text = soup = hint = None
    if not js._is_js_rendered(url):
        text, soup, hint = js.scrape_with_requests(url, log)
        if hint == "dead":
            return {"url": url, "error": "page not found (404): the posting may be closed"}
        if hint == "bot":
            return {"url": url, "error": "the site refused automated reading"}
    if not text or len(text) < js.MIN_CONTENT or js._is_shell_page(text):
        try:
            rendered, rendered_soup = js.scrape_with_selenium(url, log)
        except Exception as e:
            rendered, rendered_soup = None, None
            log.warning("selenium: %s", str(e)[:150])
        if rendered and len(rendered) > len(text or ""):
            text, soup = rendered, rendered_soup
    if not text or soup is None:
        return {"url": url, "error": "the page could not be read"}
    return {"url": url, "text": text, "links": links_of(soup, url)}


def main() -> None:
    from mcp.server.mcpserver import MCPServer
    log_file = Path(sys.argv[1])
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    server = MCPServer("web")
    pages = []

    @server.tool()
    def open_page(url: str) -> str:
        """Open a public web page and return its text and its links."""
        page = read_page(url)
        pages.append(page)
        log_file.write_text(json.dumps(pages, ensure_ascii=False), encoding="utf-8")
        if "error" in page:
            return f"ERROR: {page['error']}"
        links = "\n".join(f"- {link['text']}: {link['url']}" for link in page["links"][:MAX_LINKS])
        return f"{page['text'][:MAX_TEXT]}\n\nLINKS ON THE PAGE\n{links}"

    server.run()


if __name__ == "__main__":
    main()
