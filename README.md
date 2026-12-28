# FileForge V1
A Flask-based document toolkit, with PDF/image conversion, PDF merging, splitting, rotation, text editing, comparison, privacy inspection, and DOCX-to-PDF conversion.

## Run locally (Windows PowerShell)
```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe app.py
```
Open http://127.0.0.1:5000

For Word to PDF, install LibreOffice separately and make its `libreoffice` executable available on PATH. On Windows, add the LibreOffice `program` directory to PATH. Other features work without it.

## Deployment
Run with `gunicorn app:app` on a Python web host. LibreOffice must also be installed on the host for DOCX conversion. Free tiers may not support its installation or memory needs. Deploy only after adding production safeguards such as rate limiting, malware scanning, strict isolation, and resource limits.

## Notes
- 30 MB request limit, 150 PDF pages maximum.
- Multi-page PDF to image exports a ZIP. To download a single image, specify a page number.
- PDF text comparison only compares extractable text, not layout or scanned-image differences.
- Editing adds text or searches for a phrase to highlight/redact. It is not a full WYSIWYG editor.
- Files are processed in memory or a temporary directory and are not intentionally persisted. This does **not** guarantee privacy on third-party hosting.
- Review PyMuPDF licensing and all dependency licenses before public deployment.
- Not yet hardened for untrusted public uploads. Do not launch publicly without security review.
