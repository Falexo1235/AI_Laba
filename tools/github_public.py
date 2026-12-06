"""Read public GitHub metadata without credentials, redirects or artifact downloads."""
import json
import re
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import build_opener, HTTPRedirectHandler, Request

API = "https://api.github.com"
REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}")
MAX_REPLY = 1024 * 1024


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


HTTP = build_opener(NoRedirect())


def get(path, params=None):
    url = API + path + ("?" + urlencode(params) if params else "")
    request = Request(url, headers={"Accept": "application/vnd.github+json", "User-Agent": "Komoder-public-reader"})
    try:
        with HTTP.open(request, timeout=15) as response:
            data = response.read(MAX_REPLY + 1)
            if len(data) > MAX_REPLY:
                raise ValueError("Ответ GitHub слишком большой.")
            return json.loads(data)
    except HTTPError as error:
        if error.code in {403, 429}:
            raise ValueError("GitHub ограничил публичные запросы. Повторите позже.") from None
        if error.code == 404:
            raise ValueError("Публичный ресурс GitHub не найден.") from None
        raise ValueError(f"GitHub вернул HTTP {error.code}.") from None
    except OSError:
        raise ValueError("Публичный GitHub API недоступен.") from None


def repo_summary(data):
    return {"name": data["full_name"], "url": data["html_url"], "description": (data["description"] or "")[:400],
            "language": data["language"], "stars": data["stargazers_count"], "updated": data["pushed_at"],
            "archived": data["archived"], "default_branch": data["default_branch"]}


def search_repos(query):
    query = query.strip()
    if not 2 <= len(query) <= 180 or any(ord(char) < 32 for char in query):
        raise ValueError("Введите публичный поисковый запрос длиной от 2 до 180 символов.")
    results = get("/search/repositories", {"q": query, "per_page": 8})
    return {"repositories": [repo_summary(item) for item in results["items"]], "total": results["total_count"],
            "incomplete": results.get("incomplete_results", False)}


def releases(repository):
    if not REPO.fullmatch(repository):
        raise ValueError("Укажите имя публичного репозитория в формате owner/repo.")
    data = get("/repos/" + repository + "/releases", {"per_page": 5})
    return {"repository": "https://github.com/" + repository, "releases": [
        {"tag": item["tag_name"], "name": item["name"], "url": item["html_url"],
         "published": item["published_at"], "prerelease": item["prerelease"],
         "notes": (item["body"] or "")[:650],
         "assets": [{"name": asset["name"], "bytes": asset["size"]} for asset in item["assets"][:12]]}
        for item in data if not item["draft"]]}
