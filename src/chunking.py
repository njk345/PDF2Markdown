"""Split converted pages into retrieval-ready chunks for RAG pipelines.

Chunks follow the document's structure: a new section (heading) starts a new
chunk once the current one has real content, every chunk records the heading
path it sits under and the pages it came from, and long paragraphs or tables
are split on sentence / row boundaries rather than mid-word.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from .extract import PageResult

CHARS_PER_TOKEN = 4  # rough average for English text with common LLM tokenizers


def estimate_tokens(text: str) -> int:
    return max(1, (len(text) + CHARS_PER_TOKEN - 1) // CHARS_PER_TOKEN) if text else 0


@dataclass
class Chunk:
    text: str
    page_start: int
    page_end: int
    headings: list[str]
    tokens: int


def chunk_pages(pages: list[PageResult], chunk_tokens: int = 800, overlap_tokens: int = 100) -> list[Chunk]:
    chunk_tokens = max(50, chunk_tokens)
    overlap_tokens = max(0, min(overlap_tokens, chunk_tokens // 2))

    chunks: list[Chunk] = []
    buf: list[tuple[int, str]] = []  # (page, markdown piece)
    buf_tokens = 0
    buf_has_new = False  # False while the buffer holds only carried-over overlap
    path: list[str] = []  # current heading path
    chunk_path: list[str] = []

    def flush(carry: bool) -> None:
        nonlocal buf, buf_tokens, buf_has_new
        if buf and buf_has_new:
            text = "\n\n".join(t for _, t in buf)
            chunks.append(Chunk(text, buf[0][0], buf[-1][0], list(chunk_path), estimate_tokens(text)))
            if carry and overlap_tokens:
                tail = _tail(text, overlap_tokens * CHARS_PER_TOKEN)
                buf = [(buf[-1][0], tail)] if tail else []
            else:
                buf = []
        elif not carry:
            buf = []
        buf_tokens = sum(estimate_tokens(t) for _, t in buf)
        buf_has_new = False

    for page in pages:
        for block in page.blocks:
            if block.kind == "heading":
                if buf_has_new and buf_tokens >= 0.3 * chunk_tokens:
                    flush(carry=False)  # start each sizeable section in a fresh chunk
                level = max(1, block.level)
                path = path[: level - 1] + [block.text.lstrip("#").strip()]

            pieces = [block.text] if estimate_tokens(block.text) <= chunk_tokens else _split_long(block.text, chunk_tokens)
            for piece in pieces:
                t = estimate_tokens(piece)
                if buf_has_new and buf_tokens + t > chunk_tokens:
                    flush(carry=True)
                if not buf_has_new:
                    chunk_path = list(path)
                buf.append((page.page, piece))
                buf_tokens += t
                buf_has_new = True
    flush(carry=False)
    return chunks


def _tail(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return ""  # the whole chunk would repeat; skip overlap
    tail = text[-max_chars:]
    m = re.search(r"(?<=[.!?])\s+", tail)  # prefer starting at a sentence
    if m and m.end() < len(tail) * 0.6:
        return tail[m.end():].strip()
    space = tail.find(" ")
    return tail[space + 1:].strip() if space != -1 else tail.strip()


def _split_long(text: str, chunk_tokens: int) -> list[str]:
    limit = chunk_tokens * CHARS_PER_TOKEN
    if text.startswith("|"):  # Markdown table: split by rows, repeat the header
        rows = text.split("\n")
        header, body = rows[:2], rows[2:]
        pieces, cur = [], list(header)
        for row in body:
            if len("\n".join(cur + [row])) > limit and len(cur) > 2:
                pieces.append("\n".join(cur))
                cur = list(header)
            cur.append(row)
        pieces.append("\n".join(cur))
        return pieces

    sentences = re.split(r"(?<=[.!?])\s+", text)
    pieces, cur = [], ""
    for s in sentences:
        while len(s) > limit:  # a single giant "sentence": cut at a word boundary
            cut = s.rfind(" ", 0, limit)
            cut = cut if cut > 0 else limit
            if cur:
                pieces.append(cur)
                cur = ""
            pieces.append(s[:cut].strip())
            s = s[cut:].strip()
        if cur and len(cur) + 1 + len(s) > limit:
            pieces.append(cur)
            cur = s
        else:
            cur = f"{cur} {s}".strip()
    if cur:
        pieces.append(cur)
    return pieces
