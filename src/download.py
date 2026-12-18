"""Download a PDF to a temporary file with size limits and a real-PDF check."""
from __future__ import annotations

import os
import tempfile
from urllib.parse import unquote, urlparse

import httpx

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


async def download_pdf(client: httpx.AsyncClient, url: str, max_bytes: int, dest_dir: str) -> str:
    """Stream the URL to disk and return the file path. Raises DownloadError."""
    if not url.lower().startswith(("http://", "https://")):
        raise DownloadError("INVALID_URL", "Only http(s) URLs are supported.")

    fd, path = tempfile.mkstemp(suffix=".pdf", dir=dest_dir)
    ok = False
    try:
        async with client.stream("GET", url, headers={"User-Agent": USER_AGENT}) as resp:
            if resp.status_code >= 400:
                raise DownloadError("DOWNLOAD_FAILED", f"The server answered HTTP {resp.status_code}.")
            declared = resp.headers.get("content-length")
            if declared and declared.isdigit() and int(declared) > max_bytes:
                raise DownloadError("TOO_LARGE", f"The file is larger than the {max_bytes // 1_000_000} MB limit.")
            total = 0
            head = b""
            with os.fdopen(fd, "wb") as f:
                fd = -1
                async for chunk in resp.aiter_bytes(65536):
                    total += len(chunk)
                    if total > max_bytes:
                        raise DownloadError("TOO_LARGE", f"The file is larger than the {max_bytes // 1_000_000} MB limit.")
                    if len(head) < 1024:
                        head += chunk[: 1024 - len(head)]
                    f.write(chunk)
            if not looks_like_pdf(head):
                ctype = resp.headers.get("content-type", "unknown")
                raise DownloadError("NOT_A_PDF", f"The URL didn't return a PDF (content type: {ctype}).")
        ok = True
        return path
    except httpx.HTTPError as exc:
        raise DownloadError("DOWNLOAD_FAILED", f"Download failed ({type(exc).__name__}).") from exc
    finally:
        if fd != -1:
            os.close(fd)
        if not ok and os.path.exists(path):
            os.remove(path)
