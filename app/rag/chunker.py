"""Split regulation markdown (OCR output) into citable chunks.

One pass over the lines tracks the structural context a citation needs:
  part     sub-document title (a notice may bundle several measures)
  chapter  第X章
  section  numbered section of a standard ("4 总体要求") or notice ("一、…")
  article  第X条 — always its own chunk
Paragraphs outside articles accumulate per section and are flushed at
structural boundaries or when they exceed max_chars; oversized chunks are split
on sentence boundaries.
"""
from __future__ import annotations

from app.observability.runtime import traced

import hashlib
import re
from dataclasses import dataclass, field, asdict

CN_NUM = "一二三四五六七八九十百零〇"
CHAPTER_RE = re.compile(rf"^第[{CN_NUM}]+章\s*(.*)$")
ARTICLE_RE = re.compile(rf"^(第[{CN_NUM}]+条)\s*")
NUMBERED_SECTION_RE = re.compile(r"^(\d+(?:\.\d+)*)\s*([^\d.\s].*)$")
BARE_NUMBER_RE = re.compile(r"^\d+(?:\.\d+)*$")
CN_SECTION_RE = re.compile(rf"^[{CN_NUM}]+、")
PART_TITLE_RE = re.compile(r"(办法|规定|制度|规则|标准|方法|通知|细则|条例)（?[^）]*）?$")
SENTENCE_RE = re.compile(r"(?<=[。；！？])")


@dataclass
class Chunk:
    chunk_id: str
    doc_id: str
    seq: int
    text: str
    part: str = ""
    chapter: str = ""
    section: str = ""
    article_no: str = ""
    text_hash: str = ""
    metadata: dict = field(default_factory=dict)

    def citation(self) -> str:
        parts = [p for p in (self.part if self.part != self.metadata.get("title") else "", self.chapter, self.section, self.article_no) if p]
        return " ".join(parts)

    def embed_text(self) -> str:
        """Text used for embedding and BM25: title + structural path + body."""
        return f"《{self.metadata.get('title', '')}》{self.citation()}\n{self.text}"

    def to_dict(self) -> dict:
        data = asdict(self)
        data["citation"] = self.citation()
        return data


def _normalize_chapter(line: str) -> str:
    m = CHAPTER_RE.match(line)
    head = line[: line.index("章") + 1]
    rest = (m.group(1) if m else "").replace(" ", "")
    return f"{head} {rest}".strip()


TABLE_RE = re.compile(r"<table>.*?</table>", re.S)
ROW_RE = re.compile(r"<tr>(.*?)</tr>", re.S)
CELL_RE = re.compile(r"<t[dh][^>]*>(.*?)</t[dh]>", re.S)
TABLE_ROW_SEP = " | "


def _tables_to_text(markdown: str) -> str:
    """Render OCR HTML tables as one 'cell | cell' line per row, dropping empty rows."""
    def render(match: re.Match) -> str:
        rows = []
        for row in ROW_RE.findall(match.group(0)):
            cells = [re.sub(r"<[^>]+>", "", c).replace("&lt;", "<").replace("&gt;", ">").strip() for c in CELL_RE.findall(row)]
            if any(cells):
                rows.append(TABLE_ROW_SEP.join(cells))
        return "\n" + "\n".join(rows) + "\n"
    return TABLE_RE.sub(render, markdown)


def _split_long(text: str, max_chars: int) -> list[str]:
    """Split on lines, then sentences; table pieces repeat the table header row."""
    if len(text) <= max_chars:
        return [text]
    units: list[str] = []
    for line in text.split("\n"):
        units.extend(s for s in SENTENCE_RE.split(line) if s) if len(line) > max_chars else units.append(line)
    header = next((u for u in units if TABLE_ROW_SEP in u), None)
    pieces, current = [], ""
    for unit in units:
        if current and len(current) + len(unit) + 1 > max_chars:
            pieces.append(current)
            current = header + "\n" if header and TABLE_ROW_SEP in unit and unit != header else ""
        current += (unit if not current or current.endswith("\n") else "\n" + unit)
    if current.strip():
        pieces.append(current)
    return pieces


@traced('rag.chunker.chunk_document', '按法规结构切分文档')
def chunk_document(markdown: str, doc_meta: dict, max_chars: int = 600, min_chars: int = 15) -> list[Chunk]:
    doc_id = doc_meta["doc_id"]
    title = doc_meta.get("title", "")
    skip_headings = {title, doc_meta.get("doc_no", ""), *doc_meta.get("skip_headings", [])}
    chunks: list[Chunk] = []
    state = {"part": doc_meta.get("title", ""), "chapter": "", "section": "", "article": ""}
    buffer: list[str] = []
    in_toc = False

    def flush() -> None:
        text = "\n".join(buffer).strip()
        buffer.clear()
        if len(text) < min_chars:
            return
        for piece in _split_long(text, max_chars):
            seq = len(chunks)
            chunks.append(Chunk(
                chunk_id=f"{doc_id}#{seq:04d}", doc_id=doc_id, seq=seq, text=piece,
                part=state["part"], chapter=state["chapter"], section=state["section"], article_no=state["article"],
                text_hash=hashlib.sha1(piece.encode("utf-8")).hexdigest(), metadata=dict(doc_meta),
            ))

    for raw in _tables_to_text(markdown).splitlines():
        is_heading = raw.lstrip().startswith("#")
        line = raw.strip().lstrip("#").strip()
        if not line:
            continue
        if in_toc:
            if is_heading:
                in_toc = False
            else:
                continue
        if line in ("目次", "目录"):
            flush()
            in_toc = True
            continue
        if re.fullmatch(r"[A-Za-z ,.\-()]+", line):  # English title of a standard
            continue

        if CHAPTER_RE.match(line):
            flush()
            state.update(chapter=_normalize_chapter(line), section="", article="")
            continue
        article = ARTICLE_RE.match(line)
        if article:
            flush()
            state["article"] = article.group(1)
            buffer.append(line)
            continue
        if is_heading:
            if BARE_NUMBER_RE.match(line):  # term number in a standard, e.g. "# 3.1"
                buffer.append(line)
                continue
            if line in skip_headings or (title and title in line):  # wrapper headings repeating the title
                continue
            flush()
            numbered = NUMBERED_SECTION_RE.match(line)
            if numbered or CN_SECTION_RE.match(line):
                state.update(section=line, article="")
            elif line.startswith("附件") or (len(line) > 8 and PART_TITLE_RE.search(line)):
                state.update(part=line, chapter="", section="", article="")
            else:
                state.update(section=line, article="")
            continue
        buffer.append(line)
        if not state["article"] and sum(len(b) for b in buffer) > max_chars:
            flush()
    flush()
    return chunks
