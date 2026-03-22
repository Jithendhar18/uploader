import pdfplumber
import requests
import os

# =========================
# CONFIG
# =========================
BOOKSTACK_URL = "http://localhost:6875/api"
API_TOKEN = "Token AvUOq804EWpq21ltE2BwTYmgFVDxpN74:tQ4NvSeAsS17Ki2py9Wwd7WNyKZ3zafe"   # format: token_id:token_secret
BOOK_ID = 2               # change this
CHAPTER_ID = None         # optional (set if you want inside chapter)

PDF_PATH = "Ramayana.pdf"

# Chunk size (characters per page)
CHUNK_SIZE = 4000


# =========================
# EXTRACT TEXT FROM PDF
# =========================
def extract_pdf_text(pdf_path):
    full_text = ""

    with pdfplumber.open(pdf_path) as pdf:
        for page_num, page in enumerate(pdf.pages):
            text = page.extract_text()
            if text:
                full_text += f"\n\n--- Page {page_num + 1} ---\n\n"
                full_text += text

    return full_text


# =========================
# SPLIT INTO CHUNKS
# =========================
def split_text(text, chunk_size):
    chunks = []
    start = 0

    while start < len(text):
        end = start + chunk_size
        chunks.append(text[start:end])
        start = end

    return chunks


# =========================
# CREATE PAGE IN BOOKSTACK
# =========================
def create_page(name, html):
    url = f"{BOOKSTACK_URL}/pages"

    headers = {
        "Authorization": f"Token {API_TOKEN}",
        "Content-Type": "application/json"
    }

    payload = {
        "book_id": BOOK_ID,
        "name": name,
        "html": html
    }

    if CHAPTER_ID:
        payload["chapter_id"] = CHAPTER_ID

    response = requests.post(url, json=payload, headers=headers)

    if response.status_code != 200:
        print("❌ Failed:", response.text)
    else:
        print(f"✅ Created: {name}")


# =========================
# MAIN FUNCTION
# =========================
def upload_pdf():
    print("📄 Extracting PDF...")
    text = extract_pdf_text(PDF_PATH)

    print("✂️ Splitting into chunks...")
    chunks = split_text(text, CHUNK_SIZE)

    print(f"📚 Total chunks/pages: {len(chunks)}")

    for i, chunk in enumerate(chunks):
        page_name = f"{os.path.basename(PDF_PATH)} - Part {i+1}"

        html_content = f"""
        <h2>{page_name}</h2>
        <pre>{chunk}</pre>
        """

        create_page(page_name, html_content)


# =========================
# RUN
# =========================
if __name__ == "__main__":
    upload_pdf()