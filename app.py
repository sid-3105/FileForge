import json, io, os, re, shutil, subprocess, tempfile, zipfile, difflib
from pathlib import Path
from flask import Flask, request, render_template_string, send_file, jsonify
from werkzeug.exceptions import RequestEntityTooLarge
import pymupdf as fitz
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from pypdf import PdfReader, PdfWriter
from PIL import Image

app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = 30 * 1024 * 1024
MAX_PAGES = 150
MAX_FILES = 20
limiter = Limiter(get_remote_address, app=app, default_limits=['60 per hour'], storage_uri=os.getenv('RATELIMIT_STORAGE_URI','memory://'))

def uploaded(name='files'):
    fs = [f for f in request.files.getlist(name) if f and f.filename]
    if not fs: raise ValueError('Choose at least one file.')
    if len(fs)>MAX_FILES: raise ValueError('Maximum 20 files per operation.')
    return fs

def pdf_bytes(f):
    b=f.read()
    if not b.startswith(b'%PDF-'): raise ValueError('Only valid PDF files are accepted.')
    return b

def doc(b):
    d=fitz.open(stream=b,filetype='pdf')
    if d.needs_pass: d.close(); raise ValueError('Password-protected PDFs are not supported in this tool.')
    if d.page_count==0: d.close(); raise ValueError('PDF contains no pages.')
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
        if not indices: raise ValueError('No pages found.')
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
                if im.width*im.height>20_000_000: raise ValueError('Image exceeds 35 megapixels.')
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
                if len(ids)>MAX_PAGES or not ids or any(i<1 or i>len(r.pages) for i in ids):raise ValueError('Invalid page range.')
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
    if action=='visual-edit':
        d=doc(pdf_bytes(uploaded()[0]))
        try:
            edits=json.loads(request.form.get('edits','[]'))
            if not isinstance(edits,list) or not 0<len(edits)<=60:raise ValueError('Add between 1 and 60 text items.')
            for item in edits:
                n=int(item['page'])-1
                if not 0<=n<d.page_count:raise ValueError('Invalid page.')
                page=d[n];text=str(item['text']).strip()
                if not text or len(text)>250 or '\n' in text:raise ValueError('Use one line of text (up to 250 characters).')
                x=float(item['x']);y=float(item['y']);size=float(item.get('size',12))
                if not (0<=x<page.rect.width and 0<=y<page.rect.height and 8<=size<=36):raise ValueError('Text position or size is invalid.')
                color=str(item.get('color','#24343b'))
                if len(color)!=7 or color[0]!='#' or any(c not in '0123456789abcdefABCDEF' for c in color[1:]):raise ValueError('Invalid color.')
                rgb=tuple(int(color[i:i+2],16)/255 for i in (1,3,5))
                page.insert_text((x,min(page.rect.height-1,y+size)),text,fontsize=size,color=rgb)
            result=d.tobytes(garbage=4,deflate=True)
        finally:d.close()
        return output(result,'fileforge-edited.pdf')
    if action=='edit':
        d=doc(pdf_bytes(uploaded()[0]));page_no=int(request.form.get('page','1'))-1
        if not 0<=page_no<d.page_count:raise ValueError('Page number out of range.')
        p=d[page_no];mode=request.form.get('mode','add');text=request.form.get('text','').strip()
        if not text:raise ValueError('Enter text.')
        if len(text)>250:raise ValueError('Text is limited to 250 characters.')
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
        import zipfile as _zip
        raw=f.read()
        if not _zip.is_zipfile(io.BytesIO(raw)):raise ValueError('Invalid DOCX document.')
        f.stream.seek(0)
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
}.hint{font-size:13px;color:#71817B;margin:12px 0}#previewbox{margin-top:18px}#pagepreview{display:block;max-height:650px;object-fit:contain}#studio{margin-top:30px;background:white;padding:24px;border:1px solid #dbe8e1;border-radius:18px}.studio-head{display:flex;justify-content:space-between;align-items:center;gap:15px}.studio-controls{display:flex;flex-wrap:wrap;align-items:end;gap:12px;padding:15px;background:#f5faf7;border-radius:12px}.studio-controls label{flex:1;min-width:120px}.studio-controls button,.studio-nav button,#backtools{border:1px solid #a8ccc0;background:white;color:#246d68;border-radius:9px;padding:11px;cursor:pointer}.studio-nav{display:flex;justify-content:center;align-items:center;gap:20px;margin:16px}#studio-stage{background:#eaf0ed;padding:22px;overflow:auto;min-height:280px}#studio-sheet{position:relative;width:max-content;max-width:100%;margin:auto;box-shadow:0 8px 25px #223a3329}#studioimage{display:block;max-width:100%;height:auto}#studio-overlay{position:absolute;inset:0;overflow:hidden}.text-item{position:absolute;white-space:pre;cursor:grab;touch-action:none;border:1px dashed #26837c;background:#ffffff33;padding:0 2px;line-height:1.1;user-select:none}.text-item.selected{outline:2px solid #26837c}#studiocolor{height:43px;padding:3px}#studio[hidden]{display:none}</style></head><body><header><h1>⚒ FileForge</h1><p>Convert, organize, inspect, and edit documents. No AI required.</p></header><main class="wrap"><div class="intro"><h2>Your document toolbox</h2><p>Select a tool below. Files are processed on the server. Avoid uploading confidential documents; this beta has not undergone an independent security audit.</p></div><div class="grid" id="cards"></div><section id="work" hidden><h2 id="title"></h2><form id="form"><label for="files">Choose file(s)</label><input id="files" name="files" type="file" required><div id="options"></div><div id="previewbox" hidden><p class="hint">Click the preview to choose where to add text. Preview is for positioning only.</p><img id="pagepreview" alt="PDF page preview" style="max-width:100%;border:1px solid #ceddd4;border-radius:10px;cursor:crosshair"><p id="coords" class="hint"></p></div><p><button class="primary" type="submit">Process & download</button></p></form><div id="status" role="status" aria-live="polite"></div></section><section id="studio" hidden><div class="studio-head"><div><h2>Visual PDF editor</h2><p>Add text directly onto your document. Drag to move it.</p></div><button id="backtools" type="button">Back to tools</button></div><div class="studio-controls"><label>PDF file <input id="studiofile" type="file" accept=".pdf"></label><label>Text <input id="studiotext" placeholder="Type text to add" maxlength="250"></label><label>Size <select id="studiosize"><option>12</option><option>16</option><option>20</option><option>24</option><option>32</option></select></label><label>Color <input id="studiocolor" type="color" value="#24343b"></label><button type="button" id="addtext">Add text</button><button type="button" id="undoedit">Undo</button></div><div class="studio-nav"><button type="button" id="prevpage">Previous page</button><span id="pageinfo">Upload a PDF to begin</span><button type="button" id="nextpage">Next page</button></div><div id="studio-stage"><div id="studio-sheet"><img id="studioimage" alt="PDF page" draggable="false"><div id="studio-overlay"></div></div></div><p class="hint">Text overlays are previews. Save & Download applies them to the PDF. Existing PDF text cannot be rewritten here.</p><button type="button" class="primary" id="saveedit">Save & Download PDF</button><p id="studiostatus" role="status" aria-live="polite"></p></section><footer>Beta limits: 30 MB per request, 150 PDF pages, 20 files. Rate limits apply. Text comparison does not detect visual-only changes. For sensitive documents, consider local processing rather than uploading to any public service.</footer></main><script>
const tools=[['pdf-images','PDF → Images','Download a single page directly, or all pages as a ZIP.','.pdf',false],['images-pdf','Images → PDF','Combine JPG/PNG images into one PDF.','image/*',true],['merge','Merge PDFs','Combine PDFs in the selected file order.','.pdf',true],['split','Extract Pages','Select pages or ranges from a PDF.','.pdf',false],['rotate','Rotate PDF','Rotate every page by 90°, 180°, or 270°.','.pdf',false],['edit','Edit PDF','Add text, highlight a phrase, or permanently redact matched text.','.pdf',false],['compare','Compare PDFs','Download a text-based difference report.','.pdf',true],['privacy','Privacy Inspector','Inspect metadata, links, annotations, and attachments.','.pdf',false],['word-pdf','Word → PDF','Convert DOCX using server-side LibreOffice.','.docx',false]];
let current='';const cards=document.querySelector('#cards'),work=document.querySelector('#work'),form=document.querySelector('#form'),files=document.querySelector('#files'),options=document.querySelector('#options'),status=document.querySelector('#status');
for(const [id,title,desc] of tools){const c=document.createElement('article');c.className='card';const h=document.createElement('h3');h.textContent=title;const p=document.createElement('p');p.textContent=desc;const b=document.createElement('button');b.type='button';b.textContent='Open tool';b.addEventListener('click',()=>choose(id));c.append(h,p,b);cards.append(c)}
function choose(id){if(id==='edit'){studio.hidden=false;work.hidden=true;document.querySelector('.grid').hidden=true;document.querySelector('.intro').hidden=true;studio.scrollIntoView();return;}studio.hidden=true;document.querySelector('.grid').hidden=false;document.querySelector('.intro').hidden=false;current=id;const t=tools.find(x=>x[0]===id);work.hidden=false;document.querySelector('#title').textContent=t[1];form.reset();files.accept=t[3];files.multiple=t[4];options.innerHTML='';document.querySelector('#previewbox').hidden=true;status.textContent='';status.className='';const add=(label,html)=>{const l=document.createElement('label');l.textContent=label;options.append(l);const holder=document.createElement('div');holder.innerHTML=html;options.append(holder)};
if(id==='pdf-images')add('Image format and optional page number','<select name="format"><option value="png">PNG</option><option value="jpg">JPG</option></select><input name="page" type="number" min="1" placeholder="Leave blank for all pages">');
if(id==='split')add('Pages to extract','<input name="pages" placeholder="e.g. 1,3-5" required>');
if(id==='rotate')add('Rotation','<select name="angle"><option>90</option><option>180</option><option>270</option></select>');
if(id==='edit')add('Editing options','<select name="mode"><option value="add">Add text</option><option value="highlight">Highlight matching text</option><option value="redact">Redact matching text</option></select><input name="page" type="number" min="1" value="1" required><input name="text" placeholder="Text to add or find" required><small>For Add Text: coordinates in PDF points from top-left</small><input name="x" type="number" value="50" placeholder="X coordinate"><input name="y" type="number" value="50" placeholder="Y coordinate">');
if(id==='edit')document.querySelector('#previewbox').hidden=false;work.scrollIntoView({behavior:'smooth',block:'start'});}

async function updatePreview(){
if(current!=='edit'||!files.files.length)return;
const box=document.querySelector('#previewbox'),img=document.querySelector('#pagepreview');
const fd=new FormData();fd.append('files',files.files[0]);fd.append('page',form.querySelector('[name=page]').value||'1');
try{const r=await fetch('/api/preview',{method:'POST',body:fd});if(!r.ok)throw Error((await r.json()).error);const b=await r.blob();if(img.dataset.url)URL.revokeObjectURL(img.dataset.url);const u=URL.createObjectURL(b);img.dataset.url=u;img.src=u;img.dataset.w=r.headers.get('X-Page-Width');img.dataset.h=r.headers.get('X-Page-Height');box.hidden=false;}catch(err){document.querySelector('#coords').textContent=err.message;}
}
files.addEventListener('change',()=>{if(current==='edit')updatePreview();});
options.addEventListener('change',e=>{if(e.target.name==='page'&&current==='edit')updatePreview();});
document.querySelector('#pagepreview').addEventListener('click',e=>{const img=e.currentTarget,rect=img.getBoundingClientRect();const x=Math.round((e.clientX-rect.left)/rect.width*Number(img.dataset.w));const y=Math.round((e.clientY-rect.top)/rect.height*Number(img.dataset.h));form.querySelector('[name=x]').value=x;form.querySelector('[name=y]').value=y;document.querySelector('#coords').textContent=`Selected position: X ${x}, Y ${y}`;});

form.addEventListener('submit',async e=>{e.preventDefault();status.textContent='Processing…';status.className='';const fd=new FormData(form);if(current==='compare'&&files.files.length!==2){status.textContent='Choose exactly two PDFs.';status.className='error';return}try{const r=await fetch('/api/'+current,{method:'POST',body:fd});if(!r.ok){const j=await r.json();throw Error(j.error||'Processing failed')}if(current==='privacy'){const j=await r.json();status.textContent=JSON.stringify(j,null,2);status.className='ok';return}const blob=await r.blob();const url=URL.createObjectURL(blob);const a=document.createElement('a');a.href=url;const disp=r.headers.get('Content-Disposition')||'';const m=disp.match(/filename\*?=(?:UTF-8''|\")?([^;\"]+)/i);a.download=m?decodeURIComponent(m[1]):'fileforge-download';document.body.append(a);a.click();a.remove();setTimeout(()=>URL.revokeObjectURL(url),30000);status.textContent='Download ready.';status.className='ok'}catch(err){status.textContent=err.message;status.className='error'}});

const studio=document.querySelector('#studio'),studioFile=document.querySelector('#studiofile'),sheet=document.querySelector('#studio-sheet'),overlay=document.querySelector('#studio-overlay'),studioImg=document.querySelector('#studioimage'),studioStatus=document.querySelector('#studiostatus');
let studioPage=1,studioPages=1,studioW=1,studioH=1,studioItems=[],selectedItem=null;
function studioInfo(){document.querySelector('#pageinfo').textContent=`Page ${studioPage} of ${studioPages}`;}
async function studioPreview(){if(!studioFile.files.length)return;studioStatus.textContent='Loading page...';let fd=new FormData();fd.append('files',studioFile.files[0]);fd.append('page',studioPage);try{let r=await fetch('/api/preview',{method:'POST',body:fd});if(!r.ok)throw Error((await r.json()).error);let blob=await r.blob();if(studioImg.dataset.url)URL.revokeObjectURL(studioImg.dataset.url);studioImg.dataset.url=URL.createObjectURL(blob);studioW=Number(r.headers.get('X-Page-Width'));studioH=Number(r.headers.get('X-Page-Height'));await new Promise(resolve=>{studioImg.onload=resolve;studioImg.src=studioImg.dataset.url});studioInfo();studioDraw();studioStatus.textContent='';}catch(e){studioStatus.textContent=e.message;}}
function studioDraw(){overlay.replaceChildren();for(let item of studioItems.filter(i=>i.page===studioPage)){let el=document.createElement('div');el.className='text-item'+(item===selectedItem?' selected':'');el.textContent=item.text;el.style.left=(item.x/studioW*100)+'%';el.style.top=(item.y/studioH*100)+'%';el.style.fontSize=(item.size/studioH*studioImg.clientHeight)+'px';el.style.color=item.color;overlay.append(el);el.addEventListener('pointerdown',e=>{e.preventDefault();selectedItem=item;el.setPointerCapture(e.pointerId);let sx=e.clientX,sy=e.clientY,ox=item.x,oy=item.y;const move=ev=>{item.x=Math.max(0,Math.min(studioW-1,ox+(ev.clientX-sx)*studioW/overlay.clientWidth));item.y=Math.max(0,Math.min(studioH-1,oy+(ev.clientY-sy)*studioH/overlay.clientHeight));el.style.left=item.x/studioW*100+'%';el.style.top=item.y/studioH*100+'%';};const stop=()=>{el.removeEventListener('pointermove',move);el.removeEventListener('pointerup',stop);studioDraw()};el.addEventListener('pointermove',move);el.addEventListener('pointerup',stop);studioDrawSelection(el);});}}
function studioDrawSelection(el){overlay.querySelectorAll('.text-item').forEach(x=>x.classList.remove('selected'));el.classList.add('selected');}
document.querySelector('#backtools').onclick=()=>{studio.hidden=true;document.querySelector('.grid').hidden=false;document.querySelector('.intro').hidden=false;};
studioFile.onchange=async()=>{studioItems=[];studioPage=1;studioPages=1;if(!studioFile.files.length)return;let fd=new FormData();fd.append('files',studioFile.files[0]);fd.append('page','1');await studioPreview();};
document.querySelector('#prevpage').onclick=()=>{if(studioPage>1){studioPage--;studioPreview()}};
document.querySelector('#nextpage').onclick=async()=>{studioPage++;let fd=new FormData();fd.append('files',studioFile.files[0]);fd.append('page',studioPage);let r=await fetch('/api/preview',{method:'POST',body:fd});if(!r.ok){studioPage--;studioStatus.textContent='This is the last page.';return}studioPages=Math.max(studioPages,studioPage);studioPreview()};
document.querySelector('#addtext').onclick=()=>{let text=document.querySelector('#studiotext').value.trim();if(!studioFile.files.length||!studioImg.src){studioStatus.textContent='Choose a PDF first.';return}if(!text){studioStatus.textContent='Type the text you want to add.';return}let item={page:studioPage,text,x:studioW*.15,y:studioH*.2,size:Number(document.querySelector('#studiosize').value),color:document.querySelector('#studiocolor').value};studioItems.push(item);selectedItem=item;studioDraw();studioStatus.textContent='Drag the text into position.'};
document.querySelector('#undoedit').onclick=()=>{if(selectedItem){studioItems=studioItems.filter(i=>i!==selectedItem);selectedItem=null}else studioItems.pop();studioDraw()};
document.querySelector('#saveedit').onclick=async()=>{if(!studioFile.files.length||!studioItems.length){studioStatus.textContent='Add some text first.';return}studioStatus.textContent='Preparing download...';let fd=new FormData();fd.append('files',studioFile.files[0]);fd.append('edits',JSON.stringify(studioItems));try{let r=await fetch('/api/visual-edit',{method:'POST',body:fd});if(!r.ok)throw Error((await r.json()).error);let url=URL.createObjectURL(await r.blob()),a=document.createElement('a');a.href=url;a.download='fileforge-edited.pdf';a.click();setTimeout(()=>URL.revokeObjectURL(url),30000);studioStatus.textContent='Download ready.'}catch(e){studioStatus.textContent=e.message}};
</script></body></html>'''

@app.post('/api/preview')
@limiter.limit('15 per minute')
def preview():
    try:
        d=doc(pdf_bytes(uploaded()[0]))
        page_no=int(request.form.get('page','1'))-1
        if not 0<=page_no<d.page_count:raise ValueError('Page number out of range.')
        page=d[page_no]
        scale=min(1.0, 850/max(page.rect.width,page.rect.height))
        pix=page.get_pixmap(matrix=fitz.Matrix(scale,scale),alpha=False)
        data=pix.tobytes('png')
        response=send_file(io.BytesIO(data),mimetype='image/png')
        response.headers['X-Page-Width']=str(page.rect.width)
        response.headers['X-Page-Height']=str(page.rect.height)
        d.close()
        return response
    except (ValueError,TypeError,fitz.FileDataError) as e:return jsonify(error=str(e)),400

@app.after_request
def security_headers(response):
    response.headers['X-Content-Type-Options']='nosniff'
    response.headers['Referrer-Policy']='no-referrer'
    response.headers['X-Frame-Options']='DENY'
    response.headers['Cache-Control']='no-store'
    response.headers['Content-Security-Policy']="default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' blob: data:; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
    return response

@app.errorhandler(429)
def rate_limited(e):return jsonify(error='Too many requests. Please try again later.'),429
@app.get('/googleb486be860b3007e8.html')
def google_verification():
    return send_file('googleb486be860b3007e8.html', mimetype='text/html')
@app.get('/')
def home():return render_template_string(HTML)
@app.post('/api/<action>')
@limiter.limit('12 per minute')
def api(action):
    try:return run_action(action)
    except (ValueError,KeyError,TypeError,OverflowError,fitz.FileDataError) as e:return jsonify(error=str(e)),400
    except (subprocess.SubprocessError,OSError) as e:return jsonify(error='Processing failed. Please check the file and try again.'),422
    except Exception:
        app.logger.exception('Document processing failed')
        return jsonify(error='Unable to process this document.'),422
@app.errorhandler(RequestEntityTooLarge)
def too_big(e):return jsonify(error='Upload exceeds 30 MB.'),413
if __name__=='__main__':app.run(debug=False)
