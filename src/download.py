"""Download a document to a temporary file with size limits and a file-type check."""
from __future__ import annotations

import os
import tempfile
from urllib.parse import unquote, urlparse

import httpx

from .formats import sniff_extension

USER_AGENT = "Mozilla/5.0 (compatible; PDFtoMarkdownPro/1.0; +https://apify.com)"


class DownloadError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(code, message)
        self.code = code
        self.message = message

    def __str__(self) -> str:
        return self.message


def looks_like_pdf(head: bytes) -> bool:
    """PDF files start with %PDF (some have a little junk first, so search the first 1 KB)."""
    return b"%PDF-" in head[:1024]


def file_name_from_url(url: str) -> str:
    name = os.path.basename(unquote(urlparse(url).path)) or "document.pdf"
    return name[:200]


def _auth_headers(url: str) -> dict:
    """Files uploaded through the input form live in an Apify key-value store; private ones need the run's token."""
    token = os.environ.get("APIFY_TOKEN")
    host = urlparse(url).hostname or ""
    if token and (host == "api.apify.com" or host.endswith(".apify.com")) and "/key-value-stores/" in url:
        return {"Authorization": f"Bearer {token}"}
    return {}


async def download_file(client: httpx.AsyncClient, url: str, max_bytes: int, dest_dir: str) -> str:
    """Stream the URL to disk and return the file path, whose extension is the detected file type
    (.pdf, .docx, .pptx, .html or an image). Raises DownloadError."""
    if not url.lower().startswith(("http://", "https://")):
        raise DownloadError("INVALID_URL", "Only http(s) URLs are supported.")

    fd, path = tempfile.mkstemp(suffix=".download", dir=dest_dir)
    final = None
    try:
        out, fd = fd, -1  # _stream_to owns and closes it
        resp_headers = await _stream_to(client, url, out, max_bytes, {})
        if resp_headers is None and _auth_headers(url):
            resp_headers = await _stream_to(client, url, os.open(path, os.O_WRONLY | os.O_TRUNC), max_bytes,
                                            _auth_headers(url))
        if resp_headers is None:
            raise DownloadError("DOWNLOAD_FAILED", "The server refused the download (HTTP 401/403).")
        with open(path, "rb") as f:
            head = f.read(2048)
        ext = sniff_extension(path, head, resp_headers.get("content-type", ""))
        if ext is None:
            ctype = resp_headers.get("content-type", "unknown")
            raise DownloadError("UNSUPPORTED_FORMAT", "The URL didn't return a PDF, Word, PowerPoint, HTML or image "
                                                      f"file (content type: {ctype}).")
        final = path[: -len(".download")] + ext
        os.replace(path, final)
        return final
    except httpx.HTTPError as exc:
        raise DownloadError("DOWNLOAD_FAILED", f"Download failed ({type(exc).__name__}).") from exc
    finally:
        if fd != -1:
            os.close(fd)
        if final is None and os.path.exists(path):
            os.remove(path)


async def _stream_to(client: httpx.AsyncClient, url: str, fd: int, max_bytes: int, extra_headers: dict):
    """Write the response body to fd (closing it). Returns the response headers, or None on HTTP 401/403."""
    with os.fdopen(fd, "wb") as f:
        async with client.stream("GET", url, headers={"User-Agent": USER_AGENT, **extra_headers}) as resp:
            if resp.status_code in (401, 403):
                return None
            if resp.status_code >= 400:
                raise DownloadError("DOWNLOAD_FAILED", f"The server answered HTTP {resp.status_code}.")
            declared = resp.headers.get("content-length")
            if declared and declared.isdigit() and int(declared) > max_bytes:
                raise DownloadError("TOO_LARGE", f"The file is larger than the {max_bytes // 1_000_000} MB limit.")
            total = 0
            async for chunk in resp.aiter_bytes(65536):
                total += len(chunk)
                if total > max_bytes:
                    raise DownloadError("TOO_LARGE", f"The file is larger than the {max_bytes // 1_000_000} MB limit.")
                f.write(chunk)
            return dict(resp.headers)


download_pdf = download_file  # old name
