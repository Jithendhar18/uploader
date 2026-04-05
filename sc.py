"""
BookStack Content Uploader

Extracts content from multiple file formats (PDF, DOCX, Markdown, TXT, HTML, CSV)
and uploads to BookStack with full hierarchy: Shelf → Book → Chapter → Page.

Produces clean semantic HTML optimized for downstream RAG ingestion.
"""

import pdfplumber
import requests
import os
import sys
import html as html_module
import re
import csv
import argparse
import time
import hashlib
import json
import statistics
from pathlib import Path
from collections import defaultdict

# Optional dependencies — fail gracefully with clear messages
try:
    from docx import Document as DocxDocument
    HAS_DOCX = True
except ImportError:
    HAS_DOCX = False

try:
    import markdown as md_lib
    HAS_MARKDOWN = True
except ImportError:
    HAS_MARKDOWN = False

try:
    from bs4 import BeautifulSoup
    HAS_BS4 = True
except ImportError:
    HAS_BS4 = False

# Supported file extensions
SUPPORTED_EXTENSIONS = {".pdf", ".docx", ".md", ".txt", ".html", ".htm", ".csv"}

# =========================
# CONFIG (env vars with fallbacks)
# =========================
BOOKSTACK_URL = os.environ.get("BOOKSTACK_URL", "http://localhost:6875/api")
API_TOKEN = os.environ.get(
    "BOOKSTACK_API_TOKEN",
    "kafguueweamHVmVM7YIlKKDl76dKX3CU:Cl402zxjjMG9rPv1T4N5khu4WgeZ8ItU",
)
CHUNK_SIZE = int(os.environ.get("CHUNK_SIZE", 4000))

STATE_FILE = Path(__file__).parent / ".upload_state.json"


# =========================
# STATE MANAGEMENT (resume support)
# =========================
def load_state():
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except (json.JSONDecodeError, OSError):
            return {}
    return {}


def save_state(state):
    STATE_FILE.write_text(json.dumps(state, indent=2))


def content_hash(text):
    return hashlib.sha256(text.encode()).hexdigest()[:16]


# =========================
# BOOKSTACK API CLIENT
# =========================
class BookStackClient:
    def __init__(self, base_url, token, retries=3, retry_delay=2):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.retries = retries
        self.retry_delay = retry_delay
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Authorization": f"Token {self.token}",
                "Content-Type": "application/json",
            }
        )

    def _request(self, method, endpoint, **kwargs):
        """Make an API request with retry logic."""
        kwargs.setdefault("timeout", 30)
        url = f"{self.base_url}/{endpoint.lstrip('/')}"

        for attempt in range(1, self.retries + 1):
            try:
                resp = self.session.request(method, url, **kwargs)

                if resp.status_code in (200, 201):
                    return resp

                if resp.status_code == 422:
                    detail = resp.text[:300]
                    print(f"  VALIDATION ERROR: {detail}")
                    return resp

                if resp.status_code == 429:
                    wait = int(resp.headers.get("Retry-After", self.retry_delay * attempt))
                    print(f"  Rate limited. Waiting {wait}s...")
                    time.sleep(wait)
                    continue

                if resp.status_code >= 500:
                    print(f"  Server error {resp.status_code} (attempt {attempt}/{self.retries})")
                    if attempt < self.retries:
                        time.sleep(self.retry_delay * attempt)
                        continue
                    return resp

                return resp

            except requests.Timeout:
                print(f"  Timeout (attempt {attempt}/{self.retries})")
                if attempt < self.retries:
                    time.sleep(self.retry_delay * attempt)
                    continue
                return None

            except requests.ConnectionError:
                print(f"  Connection lost (attempt {attempt}/{self.retries})")
                if attempt < self.retries:
                    time.sleep(self.retry_delay * attempt)
                    continue
                return None

        return None

    # --- Connection ---

    def check_connection(self):
        """Verify BookStack is reachable and token is valid."""
        try:
            resp = self.session.get(f"{self.base_url}/books", timeout=10)
            if resp.status_code == 403:
                print("ERROR: Invalid API token. Check BOOKSTACK_API_TOKEN.")
                return False
            if resp.status_code == 401:
                print("ERROR: Unauthorized. Check API token format (id:secret).")
                return False
            if resp.status_code != 200:
                print(f"ERROR: BookStack responded with {resp.status_code}: {resp.text[:200]}")
                return False
            return True
        except requests.ConnectionError:
            print(f"ERROR: Cannot connect to BookStack at {self.base_url}")
            print("Is BookStack running? Check BOOKSTACK_URL.")
            return False
        except requests.Timeout:
            print(f"ERROR: Connection to {self.base_url} timed out.")
            return False

    # --- Shelves ---

    def list_shelves(self):
        """List all shelves."""
        resp = self._request("GET", "/shelves")
        if resp and resp.status_code == 200:
            return resp.json().get("data", [])
        return []

    def find_shelf_by_name(self, name):
        """Find a shelf by exact name. Returns shelf_id or None."""
        shelves = self.list_shelves()
        for s in shelves:
            if s.get("name", "").strip().lower() == name.strip().lower():
                return s["id"]
        return None

    def create_shelf(self, name, description=""):
        """Create a new shelf. Returns (ok, shelf_id)."""
        resp = self._request("POST", "/shelves", json={
            "name": name[:255],
            "description": description[:1000] if description else "",
        })
        if resp and resp.status_code in (200, 201):
            shelf_id = resp.json().get("id")
            print(f"  Created shelf: \"{name}\" (ID: {shelf_id})")
            return True, shelf_id
        print(f"  FAIL: Could not create shelf \"{name}\"")
        return False, None

    def get_or_create_shelf(self, name, description=""):
        """Find existing shelf or create new one."""
        shelf_id = self.find_shelf_by_name(name)
        if shelf_id:
            print(f"  Using existing shelf: \"{name}\" (ID: {shelf_id})")
            return True, shelf_id
        return self.create_shelf(name, description)

    def assign_book_to_shelf(self, shelf_id, book_id):
        """Add a book to a shelf (preserves existing books on shelf)."""
        resp = self._request("GET", f"/shelves/{shelf_id}")
        if not resp or resp.status_code != 200:
            return False

        existing_books = resp.json().get("books", [])
        book_ids = [b["id"] for b in existing_books]
        if book_id in book_ids:
            return True  # already assigned

        book_ids.append(book_id)
        resp = self._request("PUT", f"/shelves/{shelf_id}", json={
            "books": book_ids,
        })
        return resp and resp.status_code in (200, 201)

    # --- Books ---

    def list_books(self):
        """List all books."""
        resp = self._request("GET", "/books")
        if resp and resp.status_code == 200:
            return resp.json().get("data", [])
        return []

    def find_book_by_name(self, name):
        """Find a book by exact name. Returns book_id or None."""
        books = self.list_books()
        for b in books:
            if b.get("name", "").strip().lower() == name.strip().lower():
                return b["id"]
        return None

    def create_book(self, name, description=""):
        """Create a new book. Returns (ok, book_id)."""
        resp = self._request("POST", "/books", json={
            "name": name[:255],
            "description": description[:1000] if description else "",
        })
        if resp and resp.status_code in (200, 201):
            book_id = resp.json().get("id")
            print(f"  Created book: \"{name}\" (ID: {book_id})")
            return True, book_id
        print(f"  FAIL: Could not create book \"{name}\"")
        return False, None

    def get_or_create_book(self, name, description=""):
        """Find existing book or create new one."""
        book_id = self.find_book_by_name(name)
        if book_id:
            print(f"  Using existing book: \"{name}\" (ID: {book_id})")
            return True, book_id
        return self.create_book(name, description)

    # --- Chapters ---

    def find_chapter_by_name(self, book_id, name):
        """Find a chapter by name within a book. Returns chapter_id or None."""
        resp = self._request("GET", f"/books/{book_id}")
        if not resp or resp.status_code != 200:
            return None
        contents = resp.json().get("contents", [])
        for item in contents:
            if item.get("type") == "chapter":
                if item.get("name", "").strip().lower() == name.strip().lower():
                    return item["id"]
        return None

    def create_chapter(self, book_id, name, description=""):
        """Create a new chapter. Returns (ok, chapter_id)."""
        resp = self._request("POST", "/chapters", json={
            "book_id": book_id,
            "name": name[:255],
            "description": description[:1000] if description else "",
        })
        if resp and resp.status_code in (200, 201):
            chapter_id = resp.json().get("id")
            print(f"  Created chapter: \"{name}\" (ID: {chapter_id})")
            return True, chapter_id
        print(f"  FAIL: Could not create chapter \"{name}\"")
        return False, None

    def get_or_create_chapter(self, book_id, name, description=""):
        """Find existing chapter or create new one."""
        chapter_id = self.find_chapter_by_name(book_id, name)
        if chapter_id:
            print(f"  Using existing chapter: \"{name}\" (ID: {chapter_id})")
            return True, chapter_id
        return self.create_chapter(book_id, name, description)

    # --- Pages ---

    def create_page(self, name, html_content, book_id, chapter_id=None):
        """Create a page. Returns (ok, page_id)."""
        payload = {"book_id": book_id, "name": name[:255], "html": html_content}
        if chapter_id:
            payload["chapter_id"] = int(chapter_id)

        resp = self._request("POST", "/pages", json=payload)
        if resp and resp.status_code in (200, 201):
            page_id = resp.json().get("id", "?")
            return True, page_id
        return False, None


# =========================
# HTML FORMATTING
# =========================
def table_to_html(rows):
    """Convert table rows to an HTML table."""
    if not rows:
        return ""
    lines = ["<table>"]
    for i, row in enumerate(rows):
        lines.append("  <tr>")
        tag = "th" if i == 0 else "td"
        for cell in row:
            escaped = html_module.escape(str(cell))
            lines.append(f"    <{tag}>{escaped}</{tag}>")
        lines.append("  </tr>")
    lines.append("</table>")
    return "\n".join(lines)


def text_to_html(text):
    """Convert plain text to semantic HTML paragraphs."""
    escaped = html_module.escape(text)
    paragraphs = re.split(r"\n{2,}", escaped)
    parts = []
    for para in paragraphs:
        para = para.strip()
        if not para:
            continue
        para = para.replace("\n", "<br>")
        parts.append(f"<p>{para}</p>")
    return "\n".join(parts)


def parts_to_html(parts):
    """Convert extracted parts (text + tables) into HTML."""
    html_sections = []
    for part in parts:
        if part["type"] == "text":
            html_sections.append(text_to_html(part["content"]))
        elif part["type"] == "table":
            html_sections.append(table_to_html(part["rows"]))
        elif part["type"] == "html":
            html_sections.append(part["content"])
    return "\n".join(html_sections)


def parts_to_plain_text(parts):
    """Convert parts to plain text for chunking."""
    texts = []
    for part in parts:
        if part["type"] == "text":
            texts.append(part["content"])
        elif part["type"] == "table":
            for row in part["rows"]:
                texts.append(" | ".join(str(c) for c in row))
        elif part["type"] == "html":
            if HAS_BS4:
                soup = BeautifulSoup(part["content"], "html.parser")
                texts.append(soup.get_text(separator="\n"))
            else:
                texts.append(re.sub(r"<[^>]+>", "", part["content"]))
    return "\n\n".join(texts)


# =========================
# TEXT CHUNKING (boundary-aware)
# =========================
def split_text_smart(text, chunk_size):
    """Split text at natural boundaries. Never mid-line.
    Tries in order: paragraph breaks, blank lines, line breaks, then words.
    """
    if len(text) <= chunk_size:
        return [text] if text.strip() else []

    chunks = []

    # Split by double newlines (paragraphs) first
    paragraphs = re.split(r"\n{2,}", text)

    # If that didn't help (single giant block), split by single newlines
    if len(paragraphs) <= 1:
        paragraphs = text.split("\n")

    current_chunk = ""

    for para in paragraphs:
        para = para.strip()
        if not para:
            continue

        if len(para) > chunk_size:
            if current_chunk:
                chunks.append(current_chunk.strip())
                current_chunk = ""
            # Try sentences, then lines, then words
            sub_chunks = _split_by_lines_or_sentences(para, chunk_size)
            chunks.extend(sub_chunks)
            continue

        if len(current_chunk) + len(para) + 2 > chunk_size and current_chunk:
            chunks.append(current_chunk.strip())
            current_chunk = para
        else:
            current_chunk = f"{current_chunk}\n\n{para}" if current_chunk else para

    if current_chunk.strip():
        chunks.append(current_chunk.strip())

    return chunks


def _split_by_lines_or_sentences(text, chunk_size):
    """Split long text at line breaks first (for verse/poetry), then sentence boundaries."""
    # Try splitting by lines first — works for verse, poetry, code
    lines = text.split("\n")
    if len(lines) > 1:
        return _accumulate_parts(lines, chunk_size, separator="\n")

    # Fall back to sentence splitting for prose
    sentences = re.split(r"(?<=[.!?;])\s+", text)
    if len(sentences) > 1:
        return _accumulate_parts(sentences, chunk_size, separator=" ")

    # Last resort: word boundaries
    return _split_by_words(text, chunk_size)


def _accumulate_parts(parts, chunk_size, separator):
    """Accumulate parts (lines or sentences) into chunks without exceeding chunk_size."""
    chunks = []
    current = ""
    for part in parts:
        part = part.strip()
        if not part:
            continue
        if len(part) > chunk_size:
            if current:
                chunks.append(current.strip())
                current = ""
            chunks.extend(_split_by_words(part, chunk_size))
            continue
        if len(current) + len(part) + len(separator) > chunk_size and current:
            chunks.append(current.strip())
            current = part
        else:
            current = f"{current}{separator}{part}" if current else part
    if current.strip():
        chunks.append(current.strip())
    return chunks


def _split_by_words(text, chunk_size):
    words = text.split()
    chunks = []
    current = ""
    for word in words:
        if len(current) + len(word) + 1 > chunk_size and current:
            chunks.append(current.strip())
            current = word
        else:
            current = f"{current} {word}" if current else word
    if current.strip():
        chunks.append(current.strip())
    return chunks


# =========================
# PDF HEADING DETECTION
# =========================
def detect_pdf_headings(pdf_path):
    """Analyze PDF character data to detect headings by font size.
    Returns a list of (page_num, line_text, heading_level) tuples.
    heading_level: 1 = chapter (H1), 2 = section (H2), 0 = body text.
    """
    all_chars = []
    page_lines = defaultdict(list)  # page_num -> [(text, avg_size, is_bold)]

    try:
        with pdfplumber.open(pdf_path) as pdf:
            for page_num, page in enumerate(pdf.pages):
                chars = page.chars or []
                if not chars:
                    continue

                # Group characters into lines by y-position (top coordinate)
                lines_by_y = defaultdict(list)
                for ch in chars:
                    y_key = round(ch.get("top", 0), 1)
                    lines_by_y[y_key].append(ch)

                for y_key in sorted(lines_by_y.keys()):
                    line_chars = sorted(lines_by_y[y_key], key=lambda c: c.get("x0", 0))
                    text = "".join(c.get("text", "") for c in line_chars).strip()
                    if not text or len(text) < 2:
                        continue

                    sizes = [c.get("size", 0) for c in line_chars if c.get("size")]
                    avg_size = statistics.mean(sizes) if sizes else 0
                    fontnames = [c.get("fontname", "") for c in line_chars]
                    is_bold = any("bold" in f.lower() for f in fontnames)

                    all_chars.extend(sizes)
                    page_lines[page_num].append((text, avg_size, is_bold))
    except Exception:
        return []

    if not all_chars:
        return []

    median_size = statistics.median(all_chars)
    headings = []

    for page_num in sorted(page_lines.keys()):
        for text, avg_size, is_bold in page_lines[page_num]:
            level = 0

            # H1: significantly larger font
            if avg_size >= median_size * 1.5 and len(text) < 120:
                level = 1
            # H2: moderately larger or bold + short
            elif avg_size >= median_size * 1.3 and len(text) < 120:
                level = 2
            elif is_bold and len(text) < 80 and avg_size >= median_size:
                level = 2
            # ALL CAPS short lines at normal+ size
            elif text.isupper() and len(text) < 100 and avg_size >= median_size and len(text) > 3:
                level = 2

            if level > 0:
                headings.append((page_num, text, level))

    return headings


# =========================
# CONTENT EXTRACTORS
# =========================

def extract_pdf(file_path):
    """Extract structured sections from a PDF file.
    Returns list of sections: [{"title": str, "parts": [...]}]
    """
    headings = detect_pdf_headings(file_path)
    pages_raw = _extract_pdf_pages(file_path)

    if not pages_raw:
        return []

    # Build full text with heading markers
    # Check if we found any real headings (level > 0)
    has_headings = any(level > 0 for _, _, level in headings)

    if has_headings:
        return _build_sections_from_headings(headings, pages_raw)
    else:
        return _build_sections_fallback(pages_raw)


def _extract_pdf_pages(pdf_path):
    """Raw page extraction from PDF with table handling."""
    pages = []
    try:
        with pdfplumber.open(pdf_path) as pdf:
            total = len(pdf.pages)
            if total == 0:
                return pages

            for page_num, page in enumerate(pdf.pages):
                parts = []

                # Extract tables
                tables = page.extract_tables() or []
                table_bboxes = []
                found_tables = page.find_tables() or []
                for t in found_tables:
                    table_bboxes.append(t.bbox)

                for table in tables:
                    if not table:
                        continue
                    rows = []
                    for row in table:
                        cells = [str(cell).strip() if cell else "" for cell in row]
                        rows.append(cells)
                    if rows:
                        parts.append({"type": "table", "rows": rows})

                # Extract text outside tables
                try:
                    if table_bboxes:
                        text_page = page
                        for bbox in table_bboxes:
                            text_page = text_page.outside_bbox(bbox)
                        text = text_page.extract_text() or ""
                    else:
                        text = page.extract_text() or ""
                except Exception:
                    text = page.extract_text() or ""

                text = text.strip()
                if text:
                    parts.insert(0, {"type": "text", "content": text})

                if parts:
                    pages.append({"page_num": page_num, "parts": parts})

                if total > 20 and (page_num + 1) % 20 == 0:
                    print(f"  Extracted {page_num + 1}/{total} PDF pages...")

    except Exception as e:
        print(f"ERROR: Failed to read PDF: {e}")
        return []

    return pages


def _build_sections_from_headings(headings, pages_raw):
    """Build sections using detected headings as chapter boundaries."""
    # Find H1 headings as chapter boundaries
    h1_headings = [(pg, text) for pg, text, level in headings if level == 1]

    # If no H1s, use H2s as chapter boundaries
    if not h1_headings:
        h1_headings = [(pg, text) for pg, text, level in headings if level == 2]

    if not h1_headings:
        return _build_sections_fallback(pages_raw)

    # Build page_num -> text mapping from raw pages
    page_texts = {}
    page_parts = {}
    for p in pages_raw:
        pnum = p["page_num"]
        page_parts[pnum] = p["parts"]
        texts = []
        for part in p["parts"]:
            if part["type"] == "text":
                texts.append(part["content"])
        page_texts[pnum] = "\n".join(texts)

    all_page_nums = sorted(page_texts.keys())
    if not all_page_nums:
        return []

    # Create sections between heading boundaries
    sections = []
    for i, (heading_page, heading_text) in enumerate(h1_headings):
        next_page = h1_headings[i + 1][0] if i + 1 < len(h1_headings) else all_page_nums[-1] + 1

        section_parts = []
        for pnum in all_page_nums:
            if heading_page <= pnum < next_page:
                if pnum in page_parts:
                    section_parts.extend(page_parts[pnum])

        if section_parts:
            sections.append({
                "title": heading_text.strip()[:255],
                "parts": section_parts,
            })

    # Handle pages before first heading
    first_heading_page = h1_headings[0][0] if h1_headings else 0
    pre_parts = []
    for pnum in all_page_nums:
        if pnum < first_heading_page and pnum in page_parts:
            pre_parts.extend(page_parts[pnum])
    if pre_parts:
        sections.insert(0, {"title": "Introduction", "parts": pre_parts})

    return sections


def _build_sections_fallback(pages_raw, pages_per_section=10):
    """Fallback: group pages into sections of N pages each."""
    if not pages_raw:
        return []

    sections = []
    for i in range(0, len(pages_raw), pages_per_section):
        batch = pages_raw[i:i + pages_per_section]
        start = batch[0]["page_num"] + 1
        end = batch[-1]["page_num"] + 1

        all_parts = []
        for p in batch:
            all_parts.extend(p["parts"])

        title = f"Pages {start}-{end}" if start != end else f"Page {start}"
        sections.append({"title": title, "parts": all_parts})

    return sections


def extract_docx(file_path):
    """Extract structured sections from a DOCX file."""
    if not HAS_DOCX:
        print("ERROR: python-docx is required for .docx files.")
        print("  Install with: pip install python-docx")
        return []

    try:
        doc = DocxDocument(file_path)
    except Exception as e:
        print(f"ERROR: Failed to read DOCX: {e}")
        return []

    sections = []
    current_title = None
    current_parts = []

    for element in doc.element.body:
        tag = element.tag.split("}")[-1] if "}" in element.tag else element.tag

        if tag == "p":
            # Find the matching paragraph object
            para = None
            for p in doc.paragraphs:
                if p._element is element:
                    para = p
                    break

            if para is None:
                continue

            style_name = para.style.name if para.style else ""
            text = para.text.strip()

            if not text:
                continue

            # Heading styles mark chapter boundaries
            if style_name.startswith("Heading"):
                if current_parts:
                    sections.append({
                        "title": current_title or "Introduction",
                        "parts": current_parts,
                    })
                current_title = text
                current_parts = []
            else:
                current_parts.append({"type": "text", "content": text})

        elif tag == "tbl":
            # Find matching table object
            for table in doc.tables:
                if table._element is element:
                    rows = []
                    for row in table.rows:
                        cells = [cell.text.strip() for cell in row.cells]
                        rows.append(cells)
                    if rows:
                        current_parts.append({"type": "table", "rows": rows})
                    break

    # Final section
    if current_parts:
        sections.append({
            "title": current_title or "Content",
            "parts": current_parts,
        })

    # If no headings found, return everything as one section
    if not sections:
        all_text = "\n\n".join(p.text.strip() for p in doc.paragraphs if p.text.strip())
        if all_text:
            sections = [{"title": "Content", "parts": [{"type": "text", "content": all_text}]}]

    return sections


def extract_markdown(file_path):
    """Extract structured sections from a Markdown file."""
    if not HAS_MARKDOWN:
        print("ERROR: markdown is required for .md files.")
        print("  Install with: pip install markdown")
        return []
    if not HAS_BS4:
        print("ERROR: beautifulsoup4 is required for .md files.")
        print("  Install with: pip install beautifulsoup4")
        return []

    try:
        text = Path(file_path).read_text(encoding="utf-8")
    except UnicodeDecodeError:
        try:
            text = Path(file_path).read_text(encoding="latin-1")
            print("  WARNING: File is not UTF-8, using latin-1 fallback.")
        except Exception as e:
            print(f"ERROR: Failed to read markdown: {e}")
            return []

    # Convert markdown to HTML
    html_content = md_lib.markdown(text, extensions=["tables", "fenced_code"])
    soup = BeautifulSoup(html_content, "html.parser")

    # Split at h1/h2 boundaries
    sections = []
    current_title = None
    current_parts = []

    for element in soup.children:
        if not hasattr(element, "name") or element.name is None:
            # NavigableString
            t = str(element).strip()
            if t:
                current_parts.append({"type": "text", "content": t})
            continue

        if element.name in ("h1", "h2"):
            if current_parts:
                sections.append({
                    "title": current_title or "Introduction",
                    "parts": current_parts,
                })
            current_title = element.get_text().strip()
            current_parts = []
        elif element.name == "table":
            rows = []
            for tr in element.find_all("tr"):
                cells = [td.get_text().strip() for td in tr.find_all(["td", "th"])]
                rows.append(cells)
            if rows:
                current_parts.append({"type": "table", "rows": rows})
        elif element.name == "pre":
            # Convert code blocks to paragraphs for RAG compatibility
            code_text = element.get_text()
            current_parts.append({"type": "text", "content": code_text})
        else:
            inner_html = str(element)
            # Keep as semantic HTML (p, ul, ol, etc.)
            current_parts.append({"type": "html", "content": inner_html})

    if current_parts:
        sections.append({
            "title": current_title or "Content",
            "parts": current_parts,
        })

    return sections


def extract_txt(file_path):
    """Extract structured sections from a plain text file."""
    for encoding in ("utf-8", "latin-1"):
        try:
            text = Path(file_path).read_text(encoding=encoding)
            if encoding != "utf-8":
                print(f"  WARNING: File is not UTF-8, using {encoding} fallback.")
            break
        except UnicodeDecodeError:
            continue
    else:
        print(f"ERROR: Cannot decode {file_path}")
        return []

    if not text.strip():
        return []

    lines = text.split("\n")
    sections = []
    current_title = None
    current_lines = []

    i = 0
    while i < len(lines):
        line = lines[i]

        # Detect heading: line followed by === or ---
        is_underline_heading = False
        if i + 1 < len(lines) and line.strip():
            next_line = lines[i + 1].strip()
            if next_line and len(next_line) >= 3:
                if all(c == "=" for c in next_line):
                    is_underline_heading = True
                elif all(c == "-" for c in next_line):
                    is_underline_heading = True

        # Detect heading: ALL CAPS short line surrounded by blank lines
        is_caps_heading = False
        if (line.strip().isupper()
                and 3 < len(line.strip()) < 100
                and (i == 0 or not lines[i - 1].strip())
                and (i + 1 >= len(lines) or not lines[i + 1].strip())):
            is_caps_heading = True

        if is_underline_heading or is_caps_heading:
            if current_lines:
                content = "\n".join(current_lines).strip()
                if content:
                    sections.append({
                        "title": current_title or "Introduction",
                        "parts": [{"type": "text", "content": content}],
                    })
            current_title = line.strip()
            current_lines = []
            if is_underline_heading:
                i += 2  # skip underline
            else:
                i += 1
            continue

        current_lines.append(line)
        i += 1

    # Final section
    if current_lines:
        content = "\n".join(current_lines).strip()
        if content:
            sections.append({
                "title": current_title or "Content",
                "parts": [{"type": "text", "content": content}],
            })

    # If only one untitled section, keep as-is (will become one chapter)
    return sections


def extract_html_file(file_path):
    """Extract structured sections from an HTML file."""
    if not HAS_BS4:
        print("ERROR: beautifulsoup4 is required for .html files.")
        print("  Install with: pip install beautifulsoup4")
        return []

    for encoding in ("utf-8", "latin-1"):
        try:
            raw = Path(file_path).read_text(encoding=encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        print(f"ERROR: Cannot decode {file_path}")
        return []

    soup = BeautifulSoup(raw, "html.parser")

    # Remove script and style tags
    for tag in soup.find_all(["script", "style"]):
        tag.decompose()

    # Find the body or use whole document
    body = soup.find("body") or soup

    sections = []
    current_title = None
    current_parts = []

    for element in body.children:
        if not hasattr(element, "name") or element.name is None:
            t = str(element).strip()
            if t:
                current_parts.append({"type": "text", "content": t})
            continue

        if element.name in ("h1", "h2", "h3"):
            if current_parts:
                sections.append({
                    "title": current_title or "Introduction",
                    "parts": current_parts,
                })
            current_title = element.get_text().strip()
            current_parts = []
        elif element.name == "table":
            rows = []
            for tr in element.find_all("tr"):
                cells = [td.get_text().strip() for td in tr.find_all(["td", "th"])]
                rows.append(cells)
            if rows:
                current_parts.append({"type": "table", "rows": rows})
        elif element.name == "pre":
            # Convert pre to text for RAG compatibility
            current_parts.append({"type": "text", "content": element.get_text()})
        else:
            inner = str(element).strip()
            if inner:
                current_parts.append({"type": "html", "content": inner})

    if current_parts:
        sections.append({
            "title": current_title or "Content",
            "parts": current_parts,
        })

    return sections


def extract_csv_file(file_path):
    """Extract structured sections from a CSV file."""
    for encoding in ("utf-8", "latin-1"):
        try:
            with open(file_path, "r", encoding=encoding) as f:
                reader = csv.reader(f)
                all_rows = list(reader)
            break
        except UnicodeDecodeError:
            continue
    else:
        print(f"ERROR: Cannot decode {file_path}")
        return []

    if not all_rows:
        return []

    # Split large CSVs into sections of 50 rows each
    rows_per_section = 50
    sections = []

    if len(all_rows) <= rows_per_section + 1:  # +1 for header
        sections.append({
            "title": "Data",
            "parts": [{"type": "table", "rows": all_rows}],
        })
    else:
        header = all_rows[0]
        data_rows = all_rows[1:]

        for i in range(0, len(data_rows), rows_per_section):
            batch = data_rows[i:i + rows_per_section]
            start = i + 1
            end = i + len(batch)
            section_rows = [header] + batch
            sections.append({
                "title": f"Rows {start}-{end}",
                "parts": [{"type": "table", "rows": section_rows}],
            })

    return sections


# =========================
# FORMAT DISPATCHER
# =========================
def extract_file(file_path):
    """Extract sections from any supported file format.
    Returns list of sections: [{"title": str, "parts": [...]}]
    """
    ext = Path(file_path).suffix.lower()

    extractors = {
        ".pdf": extract_pdf,
        ".docx": extract_docx,
        ".md": extract_markdown,
        ".txt": extract_txt,
        ".html": extract_html_file,
        ".htm": extract_html_file,
        ".csv": extract_csv_file,
    }

    extractor = extractors.get(ext)
    if not extractor:
        print(f"ERROR: Unsupported format: {ext}")
        print(f"  Supported: {', '.join(sorted(SUPPORTED_EXTENSIONS))}")
        return []

    return extractor(str(file_path))


# =========================
# UPLOAD ORCHESTRATOR
# =========================
def upload_file(file_path, client, chunk_size, shelf_name=None, book_name=None,
                book_id=None, no_chapters=False, dry_run=False, force=False):
    """Upload a single file to BookStack with full hierarchy."""
    file_path = Path(file_path)

    if not file_path.exists():
        print(f"ERROR: File not found: {file_path}")
        return False

    ext = file_path.suffix.lower()
    if ext not in SUPPORTED_EXTENSIONS:
        print(f"SKIP: Unsupported format: {file_path.name}")
        return False

    file_size_mb = file_path.stat().st_size / (1024 * 1024)
    name = book_name or file_path.stem
    print(f"\n{'='*50}")
    print(f"File: {file_path.name} ({file_size_mb:.1f} MB)")
    print(f"{'='*50}")

    # Extract content
    print("Extracting content...")
    sections = extract_file(file_path)
    if not sections:
        print("No content extracted.")
        return False

    total_parts = sum(len(s["parts"]) for s in sections)
    print(f"  {len(sections)} sections, {total_parts} content blocks extracted.")

    if dry_run:
        return _dry_run_report(name, sections, chunk_size, shelf_name, no_chapters)

    # Load state
    state = load_state()
    file_key = str(file_path.resolve())

    # Create/find book
    if book_id:
        print(f"  Using provided book ID: {book_id}")
        ok = True
    else:
        ok, book_id = client.get_or_create_book(name)
    if not ok or not book_id:
        print("ERROR: Could not create/find book.")
        return False

    # Assign to shelf if requested
    shelf_id = None
    if shelf_name:
        ok, shelf_id = client.get_or_create_shelf(shelf_name)
        if ok and shelf_id:
            client.assign_book_to_shelf(shelf_id, book_id)

    # Upload sections
    file_state = state.get(file_key, {})
    file_state["book_id"] = book_id
    file_state.setdefault("chapters", {})
    if shelf_id:
        file_state["shelf_id"] = shelf_id

    success_total = 0
    skipped_total = 0
    failed_total = 0

    for section in sections:
        section_title = section["title"]
        chapter_id = None

        if not no_chapters:
            ok, chapter_id = client.get_or_create_chapter(book_id, section_title)
            if not ok:
                print(f"  WARNING: Could not create chapter \"{section_title}\", uploading pages to book directly.")
                chapter_id = None

        # Get plain text for chunking
        plain_text = parts_to_plain_text(section["parts"])
        if not plain_text.strip():
            continue

        chunks = split_text_smart(plain_text, chunk_size)

        # Track state for this chapter
        chapter_state_key = section_title
        chapter_state = file_state.get("chapters", {}).get(chapter_state_key, {"uploaded_hashes": []})
        if chapter_id:
            chapter_state["chapter_id"] = chapter_id
        uploaded_hashes = chapter_state.get("uploaded_hashes", [])

        for i, chunk in enumerate(chunks):
            if len(chunks) == 1:
                page_name = section_title
            else:
                page_name = f"{section_title} - Part {i + 1}"

            h = content_hash(chunk)

            if not force and h in uploaded_hashes:
                print(f"    SKIP (already uploaded): {page_name}")
                skipped_total += 1
                continue

            print(f"    Uploading: {page_name} ({len(chunk)} chars)")
            page_html = text_to_html(chunk)
            if not page_html.strip():
                print(f"    SKIP (empty after formatting): {page_name}")
                skipped_total += 1
                continue
            ok, page_id = client.create_page(page_name, page_html, book_id, chapter_id)

            if ok:
                success_total += 1
                uploaded_hashes.append(h)
                chapter_state["uploaded_hashes"] = uploaded_hashes
                file_state.setdefault("chapters", {})[chapter_state_key] = chapter_state
                state[file_key] = file_state
                save_state(state)
            else:
                failed_total += 1

    print(f"\nResults: {success_total} created, {skipped_total} skipped, {failed_total} failed")
    return failed_total == 0


def _dry_run_report(book_name, sections, chunk_size, shelf_name, no_chapters):
    """Print what would be uploaded without uploading."""
    print(f"\n[DRY RUN] Plan:")
    if shelf_name:
        print(f"  Shelf: \"{shelf_name}\"")
    print(f"  Book: \"{book_name}\"")

    total_pages = 0
    for section in sections:
        plain = parts_to_plain_text(section["parts"])
        chunks = split_text_smart(plain, chunk_size)

        if no_chapters:
            for i, chunk in enumerate(chunks):
                page_name = f"{section['title']} - Part {i+1}" if len(chunks) > 1 else section["title"]
                print(f"    Page: \"{page_name}\" ({len(chunk)} chars)")
                total_pages += 1
        else:
            print(f"  Chapter: \"{section['title']}\"")
            for i, chunk in enumerate(chunks):
                page_name = f"{section['title']} - Part {i+1}" if len(chunks) > 1 else section["title"]
                print(f"    Page: \"{page_name}\" ({len(chunk)} chars)")
                total_pages += 1

    print(f"\n[DRY RUN] Total: {len(sections)} chapters, {total_pages} pages")
    return True


def upload_directory(dir_path, client, chunk_size, shelf_name=None,
                     no_chapters=False, recursive=False, dry_run=False, force=False):
    """Upload all supported files in a directory."""
    dir_path = Path(dir_path)

    if recursive:
        files = sorted(f for f in dir_path.rglob("*") if f.is_file() and f.suffix.lower() in SUPPORTED_EXTENSIONS)
    else:
        files = sorted(f for f in dir_path.iterdir() if f.is_file() and f.suffix.lower() in SUPPORTED_EXTENSIONS)

    if not files:
        print(f"No supported files found in {dir_path}")
        print(f"Supported: {', '.join(sorted(SUPPORTED_EXTENSIONS))}")
        return False

    print(f"Found {len(files)} files in {dir_path}")
    for f in files:
        print(f"  - {f.name}")

    # If no shelf name given and it's a directory, use directory name
    effective_shelf = shelf_name or dir_path.name

    all_ok = True
    for file_path in files:
        ok = upload_file(
            file_path, client, chunk_size,
            shelf_name=effective_shelf,
            no_chapters=no_chapters,
            dry_run=dry_run,
            force=force,
        )
        if not ok:
            all_ok = False

    return all_ok


# =========================
# CLI
# =========================
def parse_args():
    parser = argparse.ArgumentParser(
        description="Upload documents to BookStack with full hierarchy (Shelf > Book > Chapter > Page).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Supported formats: PDF, DOCX, Markdown, TXT, HTML, CSV

Examples:
  python3 sc.py "document.pdf"
  python3 sc.py "document.pdf" --shelf "My Shelf"
  python3 sc.py ./docs/ --shelf "Documentation" --recursive
  python3 sc.py "data.csv" --book-name "Sales Data" --dry-run
        """,
    )
    parser.add_argument(
        "path",
        nargs="?",
        default=os.environ.get("UPLOAD_PATH", None),
        help="File or directory to upload",
    )
    parser.add_argument(
        "--shelf",
        type=str,
        default=None,
        help="Create/reuse a shelf and assign books to it",
    )
    parser.add_argument(
        "--book-name",
        type=str,
        default=None,
        help="Override book name (default: filename stem)",
    )
    parser.add_argument(
        "--book-id",
        type=int,
        default=None,
        help="Upload into an existing book by ID (skips book creation)",
    )
    parser.add_argument(
        "--chunk-size",
        type=int,
        default=CHUNK_SIZE,
        help=f"Max characters per page (default: {CHUNK_SIZE})",
    )
    parser.add_argument(
        "--no-chapters",
        action="store_true",
        help="Upload flat pages without chapter creation",
    )
    parser.add_argument(
        "--recursive",
        action="store_true",
        help="Recurse into subdirectories",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview what would be uploaded without uploading",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-upload even if already uploaded (ignore resume state)",
    )
    parser.add_argument(
        "--clear-state",
        action="store_true",
        help="Clear saved upload state and exit",
    )
    return parser.parse_args()


# =========================
# RUN
# =========================
if __name__ == "__main__":
    args = parse_args()

    if args.clear_state:
        if STATE_FILE.exists():
            STATE_FILE.unlink()
            print("Upload state cleared.")
        else:
            print("No state file found.")
        sys.exit(0)

    if not args.path:
        print("ERROR: No path specified. Usage: python3 sc.py <file_or_directory>")
        print("  Run with --help for full usage.")
        sys.exit(1)

    target = Path(args.path)
    client = BookStackClient(BOOKSTACK_URL, API_TOKEN)

    # Validate connection (skip for dry-run)
    if not args.dry_run:
        if not client.check_connection():
            sys.exit(1)

    if target.is_dir():
        ok = upload_directory(
            target, client, args.chunk_size,
            shelf_name=args.shelf,
            no_chapters=args.no_chapters,
            recursive=args.recursive,
            dry_run=args.dry_run,
            force=args.force,
        )
    elif target.is_file():
        ok = upload_file(
            target, client, args.chunk_size,
            shelf_name=args.shelf,
            book_name=args.book_name,
            book_id=args.book_id,
            no_chapters=args.no_chapters,
            dry_run=args.dry_run,
            force=args.force,
        )
    else:
        print(f"ERROR: Path not found: {target}")
        sys.exit(1)

    sys.exit(0 if ok else 1)
