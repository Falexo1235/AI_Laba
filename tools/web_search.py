"""Public web results and text from supported documentation sites."""
from html.parser import HTMLParser
import json
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import build_opener, HTTPRedirectHandler, Request

DUCK = "https://lite.duckduckgo.com/lite/"
BRAVE = "https://api.search.brave.com/res/v1/web/search"
DOCS = {"docs.bepinex.dev", "harmony.pardeike.net", "docs.unity3d.com", "docs.fabricmc.net",
        "docs.minecraftforge.net", "docs.neoforged.net", "learn.microsoft.com", "archipelago.gg",
        "github.com", "raw.githubusercontent.com"}
LIMIT = 1024 * 1024


def public_url(url):
    parts = urlsplit(url)
    if (parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.password
            or any(ord(char) < 33 for char in url)):
        return ""
    return url


class RestrictedRedirect(HTTPRedirectHandler):
    def __init__(self, domains):
        self.domains = domains

    def redirect_request(self, req, fp, code, message, headers, new_url):
        parsed = urlsplit(new_url)
        if (not public_url(new_url) or parsed.scheme != "https" or parsed.hostname not in self.domains
                or parsed.port not in {None, 443}):
            raise ValueError("Документация перенаправила запрос на неподдерживаемый сайт.")
        return super().redirect_request(req, fp, code, message, headers, new_url)


def fetch(url, headers, domains):
    request = Request(url, headers=headers)
    try:
        with build_opener(RestrictedRedirect(domains)).open(request, timeout=16) as response:
            body = response.read(LIMIT + 1)
            if len(body) > LIMIT:
                raise ValueError("Страница превышает 1 МиБ.")
            return body.decode(response.headers.get_content_charset() or "utf-8", errors="replace")
    except (OSError, LookupError) as error:
        raise ValueError("Сайт не ответил или ограничил запрос. Повторите позже.") from error


class DuckResults(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.items = []
        self.collect = None
        self.current = None
        self.parts = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = attrs.get("class", "").split()
        if tag == "a" and "result-link" in classes:
            href = attrs.get("href", "")
            url = urlsplit(href)
            if url.hostname == "duckduckgo.com" and url.path == "/l/":
                href = parse_qs(url.query).get("uddg", [""])[0]
            address = public_url(href)
            self.current = {"url": address, "title": "", "snippet": ""} if address else None
            if self.current:
                self.items.append(self.current)
                self.collect, self.parts = ("a", "title"), []
        if tag == "td" and "result-snippet" in classes and self.current:
            self.collect, self.parts = ("td", "snippet"), []

    def handle_data(self, data):
        if self.collect:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if self.collect and self.collect[0] == tag:
            self.current[self.collect[1]] = " ".join("".join(self.parts).split())[:500]
            self.collect = None


def search(query, provider="duck", key=""):
    query = query.strip()
    if not 2 <= len(query) <= 180 or any(ord(char) < 32 for char in query):
        raise ValueError("Введите публичный поисковый запрос длиной от 2 до 180 символов.")
    if provider == "brave":
        if not key:
            raise ValueError("Добавьте ключ Brave Search в настройках Комодера.")
        raw = fetch(BRAVE + "?" + urlencode({"q": query, "count": 6, "text_decorations": "false"}),
                    {"Accept": "application/json", "X-Subscription-Token": key}, set())
        items = [{"title": item["title"][:220], "url": public_url(item["url"]),
                  "snippet": item.get("description", "")[:500]} for item in json.loads(raw).get("web", {}).get("results", [])]
    else:
        raw = fetch(DUCK + "?" + urlencode({"q": query}), {"User-Agent": "Mozilla/5.0"}, {"lite.duckduckgo.com"})
        parser = DuckResults()
        parser.feed(raw)
        if not parser.items and ("anomaly" in raw or "captcha" in raw):
            raise ValueError("DuckDuckGo ограничил автоматический поиск. Повторите позже или выберите Brave Search.")
        items = parser.items
    return {"provider": provider, "results": [item for item in items if item["url"] and item["title"]][:6]}


class DocumentText(HTMLParser):
    ignored = {"script", "style", "nav", "svg", "header", "footer", "noscript"}
    breaks = {"p", "pre", "li", "td", "tr", "h1", "h2", "h3", "h4", "section"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.skip = []
        self.output = []

    def handle_starttag(self, tag, attrs):
        if tag in self.ignored:
            self.skip.append(tag)
        if not self.skip and tag in self.breaks:
            self.output.append("\n")

    def handle_endtag(self, tag):
        if self.skip and self.skip[-1] == tag:
            self.skip.pop()

    def handle_data(self, data):
        if not self.skip:
            self.output.append(data)


def checked_doc(url):
    parsed = urlsplit(url)
    if (not public_url(url) or parsed.scheme != "https" or parsed.hostname not in DOCS or parsed.port not in {None, 443}
            or len(url) > 1000):
        raise ValueError("Инструмент читает HTTPS-страницы проверенных сайтов документации.")
    return url


def documentation(url, offset=0):
    url = checked_doc(url)
    if not 0 <= offset <= LIMIT:
        raise ValueError("Неверное смещение страницы.")
    raw = fetch(url, {"User-Agent": "Komoder-documentation-reader", "Accept": "text/html,text/plain"}, DOCS)
    if raw.lstrip().startswith("<"):
        parser = DocumentText()
        parser.feed(raw)
        raw = "".join(parser.output)
    content = "\n".join(part for line in raw.splitlines() if (part := " ".join(line.split())))
    return {"url": url, "text": content[offset:offset + 6500],
            "next_offset": offset + 6500 if len(content) > offset + 6500 else None}
