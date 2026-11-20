"""Resolve detail links using the OA application's URL convention."""
from urllib.parse import urljoin, urlsplit


def detail_url(base_url: str, link: str, context_path: str = "/seeyon") -> str:
    context = "/" + context_path.strip("/") if context_path.strip("/") else ""
    target = urlsplit(link)
    if target.scheme or target.netloc:
        return urljoin(base_url.rstrip("/") + "/", link)
    if context and (link == context or link.startswith(context + "/")):
        return urljoin(base_url.rstrip("/") + "/", link)
    return urljoin(base_url.rstrip("/") + context + "/", link.lstrip("/"))
