# FileForge V2 beta

This is a **separate, locally testable update** of your FileForge V1. It does not automatically change your live Render service.

## Included
- Preserves the existing teal-and-white design and conversion endpoints.
- Adds request limits (30 MB, 150 pages, 20 files), basic file validation, response security headers, per-IP rate limits, and generic error handling.
- Adds a PDF page preview for Edit PDF. Click a location on the preview to populate X/Y coordinates for adding text.
- Adds automated tests for the home page, conversion, merge, split, rotate, edit, compare, privacy inspection, preview, invalid input and headers.
- Updates deprecated `fitz` import to `import pymupdf as fitz`.

## Run on Windows (PowerShell)
From the extracted FileForge_V2 folder:
```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe app.py
```
Open http://127.0.0.1:5000 (or use `python -m flask --app app run --port 5001` if port 5000 is busy).

## Deploy after testing
Back up your existing GitHub `app.py` and `requirements.txt`. Upload the V2 versions to the same repository root. Render's existing build command `pip install -r requirements.txt` and start command `gunicorn app:app` remain unchanged. Monitor deployment logs and test with non-sensitive documents. To avoid accidental public rollout, use a separate GitHub branch or Render staging service first.

## Important limitations before unrestricted public use
- **Not independently security audited.** Rate limiting uses in-memory storage by default, so limits reset on restart and are not shared across multiple workers. For a larger deployment use a shared Redis-backed rate limit store, isolated workers, timeouts, malware scanning, and resource quotas.
- PDF parsers and LibreOffice process untrusted input. Run with least privileges in an isolated container and apply dependency security updates.
- Word-to-PDF still requires a separately installed LibreOffice executable. The Render Python service does not automatically provide it; this tool will return a clear error until configured.
- Image-to-PDF, split, merge, rotate, and preview have resource limits but are not guaranteed to handle every malformed file safely.
- PDF comparison is text-only. Visual differences and scanned text need separate methods.
- The editor's click-to-position applies to **Add text** only; highlighting and redaction still search for exact text.
- Documents are processed on the server. Do not promise complete privacy or zero retention without infrastructure and logging review.
- **PyMuPDF is AGPLv3 or commercially licensed.** Review source-disclosure, notices and all applicable obligations before inviting public use. See https://pymupdf.io/licensing.
- No guarantee that the full suite works on Render's free 512 MB instance; large PDFs may exceed available memory.
