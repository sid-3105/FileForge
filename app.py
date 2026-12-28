import io, os, re, shutil, subprocess, tempfile, zipfile, difflib
from pathlib import Path
from flask import Flask, request, render_template_string, send_file, jsonify
from werkzeug.exceptions import RequestEntityTooLarge
import fitz
from pypdf import PdfReader, PdfWriter
from PIL import Image

app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = 30 * 1024 * 1024
MAX_PAGES = 150

def uploaded(name='files'):
    fs = [f for f in request.files.getlist(name) if f and f.filename]
    if not fs: raise ValueError('Choose at least one file.')
    return fs

def pdf_bytes(f):
    b=f.read()
    if not b.startswith(b'%PDF-'): raise ValueError('Only valid PDF files are accepted.')
    return b

def doc(b):
    d=fitz.open(stream=b,filetype='pdf')
    if d.needs_pass: d.close(); raise ValueError('Password-protected PDFs are not supported in this tool.')
    if d.page_count>MAX_PAGES: d.close(); raise ValueError(f'Maximum {MAX_PAGES} pages per PDF.')
    return d

def output(b,name,mime='application/pdf'):
    return send_file(io.BytesIO(b),mimetype=mime,as_attachment=True,download_name=name)

def run_action(action):
    if action=='pdf-images':
        fs=uploaded(); d=doc(pdf_bytes(fs[0])); fmt=request.form.get('format','png').lower()
        if fmt not in ('png','jpg'): raise ValueError('Unsupported image format.')
        page_text=request.form.get('page','').strip()
        indices=[int(page_text)-1] if page_text else list(range(d.page_count))
        if any(i<0 or i>=d.page_count for i in indices): raise ValueError('Page number out of range.')
        files=[]
        for i in indices:
            pix=d[i].get_pixmap(matrix=fitz.Matrix(1.5,1.5),alpha=False)
            files.append((f'page-{i+1}.{fmt}',pix.tobytes('jpeg' if fmt=='jpg' else 'png')))
        d.close()
        if len(files)==1: return output(files[0][1],files[0][0],'image/jpeg' if fmt=='jpg' else 'image/png')
        buf=io.BytesIO()
        with zipfile.ZipFile(buf,'w',zipfile.ZIP_DEFLATED) as z:
            for n,b in files:z.writestr(n,b)
        return output(buf.getvalue(),'fileforge-images.zip','application/zip')
    if action=='images-pdf':
        fs=uploaded(); out=fitz.open()
        for f in fs:
            raw=f.read()
            try:
                im=Image.open(io.BytesIO(raw)); im.verify()
                im=Image.open(io.BytesIO(raw)); im.load()
                if im.width*im.height>35_000_000: raise ValueError('Image exceeds 35 megapixels.')
                im=im.convert('RGB'); b=io.BytesIO(); im.save(b,'JPEG',quality=90)
                page=out.new_page(width=im.width,height=im.height)
                page.insert_image(page.rect,stream=b.getvalue())
            except (OSError,ValueError) as e: raise ValueError(f'Invalid image: {f.filename}. {e}')
        result=out.tobytes(garbage=3,deflate=True);out.close();return output(result,'images.pdf')
    if action in ('merge','split','rotate'):
        fs=uploaded(); writer=PdfWriter()
        if action=='merge':
            if len(fs)<2: raise ValueError('Choose at least two PDFs to merge.')
            total=0
            for f in fs:
                r=PdfReader(io.BytesIO(pdf_bytes(f)))
                if r.is_encrypted: raise ValueError('Encrypted PDFs are not supported.')
                total+=len(r.pages)
                if total>MAX_PAGES: raise ValueError(f'Maximum {MAX_PAGES} pages total.')
                writer.append(r)
        else:
            r=PdfReader(io.BytesIO(pdf_bytes(fs[0])))
            if r.is_encrypted: raise ValueError('Encrypted PDFs are not supported.')
            if len(r.pages)>MAX_PAGES: raise ValueError('Too many pages.')
            if action=='split':
                spec=request.form.get('pages','').strip()
                if not re.fullmatch(r'[0-9,\-\s]+',spec): raise ValueError('Use pages like 1,3-5.')
                ids=[]
                for token in spec.split(','):
                    token=token.strip()
                    if not token:continue
                    if '-' in token:
                        a,b=map(int,token.split('-')); ids.extend(range(a,b+1)) if a<=b else None
                    else: ids.append(int(token))
                if not ids or any(i<1 or i>len(r.pages) for i in ids):raise ValueError('Invalid page range.')
                for i in ids:writer.add_page(r.pages[i-1])
            else:
                angle=int(request.form.get('angle','90'))
                if angle not in (90,180,270):raise ValueError('Invalid rotation angle.')
                for p in r.pages:writer.add_page(p.rotate(angle))
        b=io.BytesIO();writer.write(b);return output(b.getvalue(),f'{action}.pdf')
    if action=='privacy':
        d=doc(pdf_bytes(uploaded()[0])); links=sum(len(p.get_links()) for p in d); annots=sum(sum(1 for _ in (p.annots() or [])) for p in d)
        embedded=d.embfile_count(); metadata={k:v for k,v in (d.metadata or {}).items() if v}
        result={'pages':d.page_count,'metadata':metadata,'links':links,'annotations':annots,'embedded_files':embedded,'note':'Inspection is informational, not a guarantee that all sensitive content is identified.'};d.close();return jsonify(result)
    if action=='compare':
        fs=uploaded()
        if len(fs)!=2:raise ValueError('Choose exactly two PDFs.')
        d1=doc(pdf_bytes(fs[0]));d2=doc(pdf_bytes(fs[1]))
        a='\n'.join(p.get_text() for p in d1).splitlines();b='\n'.join(p.get_text() for p in d2).splitlines()
        d1.close();d2.close()
        delta='\n'.join(difflib.unified_diff(a,b,fromfile='Original',tofile='Revised',lineterm=''))
        return output((delta or 'No extractable text differences detected. Scanned pages and visual changes may not be detected.').encode(),'comparison.txt','text/plain')
    if action=='edit':
        d=doc(pdf_bytes(uploaded()[0]));page_no=int(request.form.get('page','1'))-1
        if not 0<=page_no<d.page_count:raise ValueError('Page number out of range.')
        p=d[page_no];mode=request.form.get('mode','add');text=request.form.get('text','').strip()
        if not text:raise ValueError('Enter text.')
        if mode=='add':
            x=float(request.form.get('x','50'));y=float(request.form.get('y','50'))
            if not (0<=x<=p.rect.width and 0<=y<=p.rect.height):raise ValueError('Coordinates outside page.')
            p.insert_text((x,y),text,fontsize=12,color=(0,0,0))
        elif mode in ('highlight','redact'):
            rects=p.search_for(text)
            if not rects:raise ValueError('Text not found on selected page. Scanned PDFs need OCR.')
            for rect in rects:
                if mode=='highlight':p.add_highlight_annot(rect)
                else:p.add_redact_annot(rect,fill=(1,1,1))
            if mode=='redact':p.apply_redactions()
        else:raise ValueError('Unknown edit mode.')
        b=d.tobytes(garbage=4,deflate=True);d.close();return output(b,'edited.pdf')
    if action=='word-pdf':
        f=uploaded()[0]
        if not f.filename.lower().endswith('.docx'):raise ValueError('Upload a .docx file.')
        if not shutil.which('libreoffice'):raise ValueError('Word conversion requires LibreOffice installed on the server.')
        with tempfile.TemporaryDirectory() as td:
            src=Path(td)/'document.docx';src.write_bytes(f.read());outdir=Path(td)/'out';outdir.mkdir()
            cmd=['libreoffice','-env:UserInstallation=file://'+td+'/lo_profile','--headless','--convert-to','pdf','--outdir',str(outdir),str(src)]
            subprocess.run(cmd,check=True,timeout=45,capture_output=True)
            target=outdir/'document.pdf'
            if not target.exists():raise ValueError('Conversion failed.')
            return output(target.read_bytes(),'document.pdf')
    raise ValueError('Unknown tool.')

HTML=r'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>FileForge | Document Toolkit</title><style>
:root {
    font-family: "Segoe UI", Arial, sans-serif;
    color: #24343B;
    background: #FAFAF8;
}

* {
    box-sizing: border-box;
}

body {
    margin: 0;
    background: #FAFAF8;
    color: #24343B;
    line-height: 1.6;
}

header {
    background: #FFFFFF;
    border-bottom: 1px solid #E5ECE8;
    padding: 26px max(24px, calc((100vw - 1050px)/2));
}

header h1 {
    color: #267C78;
    font-size: 30px;
    margin: 0;
    letter-spacing: -0.8px;
}

header p {
    color: #71817B;
    margin: 5px 0 0;
}

.wrap {
    max-width: 1050px;
    margin: 45px auto;
    padding: 0 22px;
}

.intro {
    margin-bottom: 32px;
}

.intro h2 {
    font-size: 32px;
    letter-spacing: -0.8px;
    margin-bottom: 10px;
}

.intro p {
    color: #71817B;
}

.grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(235px, 1fr));
    gap: 20px;
}

.card {
    display: flex;
    flex-direction: column;
    align-items: flex-start;
    background: #FFFFFF;
    border: 1px solid #E3EBE6;
    border-radius: 18px;
    padding: 25px;
    min-height: 225px;
    box-shadow: 0 5px 20px rgba(36, 52, 59, 0.04);
    transition: 0.2s ease;
}

.card:hover {
    transform: translateY(-4px);
    border-color: #B8DCD0;
    box-shadow: 0 12px 28px rgba(36, 52, 59, 0.09);
}

.card h3 {
    margin: 0 0 10px;
    font-size: 18px;
    color: #24343B;
}

.card p {
    font-size: 14px;
    color: #71817B;
    line-height: 1.6;
    flex: 1;
}

.card button,
button.primary {
    background: #267C78;
    color: white;
    border: none;
    border-radius: 10px;
    padding: 11px 18px;
    font-weight: 600;
    cursor: pointer;
    transition: 0.2s ease;
}

.card button:hover,
button.primary:hover {
    background: #1E625F;
}

section#work {
    margin-top: 35px;
    background: #FFFFFF;
    border: 1px solid #E3EBE6;
    border-radius: 20px;
    padding: 32px;
    box-shadow: 0 5px 25px rgba(36, 52, 59, 0.04);
}

label {
    display: block;
    font-weight: 600;
    margin: 15px 0 7px;
}

input,
select {
    width: 100%;
    padding: 12px;
    border: 1px solid #CEDDD4;
    border-radius: 10px;
    background: white;
    color: #24343B;
}

input[type="file"] {
    padding: 13px;
    background: #F8FCFA;
    border: 1px dashed #A9C9BE;
}

#status {
    white-space: pre-wrap;
    overflow-wrap: anywhere;
    margin-top: 15px;
}

#status.error {
    color: #B4233A;
}

#status.ok {
    color: #267C78;
}

footer {
    margin: 35px 0;
    color: #71817B;
    font-size: 13px;
}

small {
    color: #71817B;
}

button:focus-visible,
input:focus-visible,
select:focus-visible {
    outline: 3px solid #A4D9C8;
    outline-offset: 2px;
}

@media (max-width: 600px) {
    header {
        padding: 20px;
    }

    .wrap {
        margin: 28px auto;
        padding: 0 16px;
    }

    .grid {
        grid-template-columns: 1fr;
    }

    section#work {
        padding: 20px;
    }
}</style></head><body><header><h1>⚒ FileForge</h1><p>Convert, organize, inspect, and edit documents. No AI required.</p></header><main class="wrap"><div class="intro"><h2>Your document toolbox</h2><p>Select a tool below. Files are processed temporarily by this server and are not intentionally stored.</p></div><div class="grid" id="cards"></div><section id="work" hidden><h2 id="title"></h2><form id="form"><label for="files">Choose file(s)</label><input id="files" name="files" type="file" required><div id="options"></div><p><button class="primary" type="submit">Process & download</button></p></form><div id="status" role="status" aria-live="polite"></div></section><footer>Prototype limits: 30 MB per request, 150 PDF pages. Text comparison does not detect visual-only changes. For sensitive documents, consider local processing rather than uploading to any public service.</footer></main><script>
const tools=[['pdf-images','PDF → Images','Download a single page directly, or all pages as a ZIP.','.pdf',false],['images-pdf','Images → PDF','Combine JPG/PNG images into one PDF.','image/*',true],['merge','Merge PDFs','Combine PDFs in the selected file order.','.pdf',true],['split','Extract Pages','Select pages or ranges from a PDF.','.pdf',false],['rotate','Rotate PDF','Rotate every page by 90°, 180°, or 270°.','.pdf',false],['edit','Edit PDF','Add text, highlight a phrase, or permanently redact matched text.','.pdf',false],['compare','Compare PDFs','Download a text-based difference report.','.pdf',true],['privacy','Privacy Inspector','Inspect metadata, links, annotations, and attachments.','.pdf',false],['word-pdf','Word → PDF','Convert DOCX using server-side LibreOffice.','.docx',false]];
let current='';const cards=document.querySelector('#cards'),work=document.querySelector('#work'),form=document.querySelector('#form'),files=document.querySelector('#files'),options=document.querySelector('#options'),status=document.querySelector('#status');
for(const [id,title,desc] of tools){const c=document.createElement('article');c.className='card';const h=document.createElement('h3');h.textContent=title;const p=document.createElement('p');p.textContent=desc;const b=document.createElement('button');b.type='button';b.textContent='Open tool';b.addEventListener('click',()=>choose(id));c.append(h,p,b);cards.append(c)}
function choose(id){current=id;const t=tools.find(x=>x[0]===id);work.hidden=false;document.querySelector('#title').textContent=t[1];form.reset();files.accept=t[3];files.multiple=t[4];options.innerHTML='';status.textContent='';status.className='';const add=(label,html)=>{const l=document.createElement('label');l.textContent=label;options.append(l);const holder=document.createElement('div');holder.innerHTML=html;options.append(holder)};
if(id==='pdf-images')add('Image format and optional page number','<select name="format"><option value="png">PNG</option><option value="jpg">JPG</option></select><input name="page" type="number" min="1" placeholder="Leave blank for all pages">');
if(id==='split')add('Pages to extract','<input name="pages" placeholder="e.g. 1,3-5" required>');
if(id==='rotate')add('Rotation','<select name="angle"><option>90</option><option>180</option><option>270</option></select>');
if(id==='edit')add('Editing options','<select name="mode"><option value="add">Add text</option><option value="highlight">Highlight matching text</option><option value="redact">Redact matching text</option></select><input name="page" type="number" min="1" value="1" required><input name="text" placeholder="Text to add or find" required><small>For Add Text: coordinates in PDF points from top-left</small><input name="x" type="number" value="50" placeholder="X coordinate"><input name="y" type="number" value="50" placeholder="Y coordinate">');
work.scrollIntoView({behavior:'smooth',block:'start'});}
form.addEventListener('submit',async e=>{e.preventDefault();status.textContent='Processing…';status.className='';const fd=new FormData(form);if(current==='compare'&&files.files.length!==2){status.textContent='Choose exactly two PDFs.';status.className='error';return}try{const r=await fetch('/api/'+current,{method:'POST',body:fd});if(!r.ok){const j=await r.json();throw Error(j.error||'Processing failed')}if(current==='privacy'){const j=await r.json();status.textContent=JSON.stringify(j,null,2);status.className='ok';return}const blob=await r.blob();const url=URL.createObjectURL(blob);const a=document.createElement('a');a.href=url;const disp=r.headers.get('Content-Disposition')||'';const m=disp.match(/filename\*?=(?:UTF-8''|\")?([^;\"]+)/i);a.download=m?decodeURIComponent(m[1]):'fileforge-download';document.body.append(a);a.click();a.remove();setTimeout(()=>URL.revokeObjectURL(url),30000);status.textContent='Download ready.';status.className='ok'}catch(err){status.textContent=err.message;status.className='error'}});
</script></body></html>'''

@app.get('/')
def home():return render_template_string(HTML)
@app.post('/api/<action>')
def api(action):
    try:return run_action(action)
    except (ValueError,KeyError,TypeError,OverflowError,fitz.FileDataError) as e:return jsonify(error=str(e)),400
    except (subprocess.SubprocessError,OSError) as e:return jsonify(error='Processing failed. Please check the file and try again.'),422
@app.errorhandler(RequestEntityTooLarge)
def too_big(e):return jsonify(error='Upload exceeds 30 MB.'),413
if __name__=='__main__':app.run(debug=False)
