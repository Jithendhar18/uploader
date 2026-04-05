# BookStack Content Uploader

Extracts content from multiple file formats and uploads to BookStack with full hierarchy:
**Shelf → Book → Chapter → Page**

Produces clean semantic HTML optimized for downstream RAG ingestion.

## Setup

```bash
python3 -m venv venv
source venv/bin/activate

# Core (PDF support)
pip install pdfplumber requests

# Optional (for additional formats)
pip install python-docx markdown beautifulsoup4
```

## Supported Formats

| Format | Extension | Required Package |
|--------|-----------|-----------------|
| PDF | `.pdf` | pdfplumber (core) |
| Word | `.docx` | python-docx |
| Markdown | `.md` | markdown, beautifulsoup4 |
| Plain Text | `.txt` | (stdlib) |
| HTML | `.html`, `.htm` | beautifulsoup4 |
| CSV | `.csv` | (stdlib) |

## Usage

```bash
# Upload a single file (creates Book with Chapters automatically)
python3 sc.py document.pdf

# Upload to a shelf
python3 sc.py document.pdf --shelf "AWS Documentation"

# Upload all files in a directory (each file becomes a Book)
python3 sc.py ./docs/ --shelf "Knowledge Base" --recursive

# Preview without uploading
python3 sc.py document.pdf --dry-run

# Upload into an existing book
python3 sc.py notes.md --book-id 5

# Override the book name
python3 sc.py data.csv --book-name "Q1 Sales Report"

# Flat upload (no chapters, just pages)
python3 sc.py document.pdf --no-chapters

# Re-upload everything (ignore resume state)
python3 sc.py document.pdf --force

# Clear saved upload state
python3 sc.py --clear-state
```

## How It Works

1. **Extract** — Reads content from the source file, detecting headings and tables
2. **Structure** — Splits content into logical sections using heading detection:
   - PDFs: Font size analysis (large/bold text = headings)
   - DOCX: Word heading styles (Heading 1, Heading 2, etc.)
   - Markdown: `#` headers
   - TXT: ALL CAPS lines, `===`/`---` underlines
   - HTML: `<h1>`-`<h3>` tags
3. **Create hierarchy** — Creates Shelf → Book → Chapters in BookStack
4. **Upload** — Chunks content at sentence boundaries and uploads as Pages

## Configuration

| Environment Variable | Default | Description |
|---|---|---|
| `BOOKSTACK_URL` | `http://localhost:6875/api` | BookStack API URL |
| `BOOKSTACK_API_TOKEN` | (hardcoded fallback) | API token (`id:secret`) |
| `CHUNK_SIZE` | `4000` | Max characters per page |

## Features

- Full BookStack hierarchy: Shelf → Book → Chapter → Page
- Multi-format support (PDF, DOCX, MD, TXT, HTML, CSV)
- PDF heading detection via font size analysis
- Table extraction and HTML table output
- Sentence-aware chunking (never splits mid-word)
- Duplicate detection (reuses existing shelves/books/chapters)
- Resume support (skips already-uploaded content on re-run)
- Retry with backoff on server errors and rate limits
- Dry-run mode for previewing uploads
- Directory batch upload with recursive option
- Connection and auth validation before uploading
