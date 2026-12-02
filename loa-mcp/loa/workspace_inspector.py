"""Bounded artifact parser, in a separate no-new-privileges process (Pillow/Poppler optional)."""
import base64
import csv
import io
import json
from pathlib import Path
import subprocess
import sys
import xml.etree.ElementTree as ET
import zipfile

def preview(path):
    from PIL import Image
    Image.MAX_IMAGE_PIXELS = 20000000
    with Image.open(path) as source:
        metadata = {'width': source.width, 'height': source.height, 'format': source.format}
        source.thumbnail((320, 320))
        image = source.convert('RGB'); out = io.BytesIO(); image.save(out, format='JPEG', quality=65)
    return metadata, base64.b64encode(out.getvalue()).decode()

def inspect(path, page):
    kind = path.suffix.lower(); entries = []; image = None; metadata = {}; complete = True
    if kind in ('.png', '.jpg', '.jpeg', '.webp', '.gif', '.tif', '.tiff', '.bmp'):
        metadata, image = preview(path)
    elif kind == '.pdf':
        out = subprocess.run(['/usr/bin/pdftotext', '-f', str(page), '-l', str(page), '-layout', str(path), '-'],
                             capture_output=True, timeout=15, check=True)
        full_text = out.stdout.decode('utf-8', 'replace'); complete = len(full_text)<=200000
        text = full_text[:200000]
        entries = [{'text': text[i:i+2000]} for i in range(0, len(text), 2000)]
        subprocess.run(['/usr/bin/pdftoppm', '-f', str(page), '-l', str(page), '-scale-to', '640', '-singlefile',
                        '-jpeg', str(path), str(path.parent/'pdf-preview')], capture_output=True, timeout=15, check=True)
        _, image = preview(path.parent/'pdf-preview.jpg')
        metadata = {'page': page, 'scope': 'requested page only'}
    elif kind in ('.docx', '.xlsx'):
        with zipfile.ZipFile(path) as archive:
            infos = archive.infolist()
            if len(infos) > 10000 or sum(i.file_size for i in infos) > 16777216:
                raise ValueError('Archive expands beyond 16 MiB or 10000 members')
            def xml(name):
                data = archive.read(name)
                if b'<!DOCTYPE' in data.upper() or b'<!ENTITY' in data.upper(): raise ValueError('XML entities are unsupported')
                return ET.fromstring(data)
            if kind == '.docx':
                doc = xml('word/document.xml')
                ns = {'w': 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'}
                for i, para in enumerate(doc.findall('.//w:p', ns)):
                    text = ''.join(para.itertext())
                    entries.extend({'paragraph': i+1, 'text': text[n:n+2000]} for n in range(0, len(text), 2000))
                if len(entries)>5000: entries=entries[:5000]; complete=False
                metadata = {'scope': 'body text and table paragraphs; not a page render'}
            else:
                ns = {'s': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}
                shared = []
                if 'xl/sharedStrings.xml' in archive.namelist():
                    shared = [''.join(si.itertext()) for si in xml('xl/sharedStrings.xml')]
                for name in sorted(archive.namelist()):
                    if not name.startswith('xl/worksheets/sheet') or not name.endswith('.xml'): continue
                    for cell in xml(name).findall('.//s:c', ns):
                        value = cell.find('s:v', ns); formula = cell.find('s:f', ns)
                        text = value.text if value is not None else ''.join(cell.itertext())
                        if cell.get('t') == 's' and text is not None: text = shared[int(text)]
                        entries.append({'sheet_part': name, 'cell': cell.get('r'), 'value': str(text or '')[:2000],
                                        'formula': formula.text[:2000] if formula is not None and formula.text else None})
                        if len(entries) >= 5000: complete = False; break
                    if not complete: break
                metadata = {'formulas': 'reported with cached values; never executed or recalculated'}
    elif kind in ('.csv', '.tsv'):
        with path.open(newline='', encoding='utf-8') as stream:
            for i, row in enumerate(csv.reader(stream, delimiter='\t' if kind == '.tsv' else ',')):
                if i >= 500: complete = False; break
                entries.append({'row': i+1, 'cells': [x[:1000] for x in row[:20]],
                                'row_truncated': len(row) > 20 or any(len(x)>1000 for x in row)})
    else:
        text = path.read_text(encoding='utf-8')
        if '\0' in text: raise ValueError('Unsupported binary format')
        entries = [{'text': text[i:i+2000]} for i in range(0, min(len(text), 200000), 2000)]
        complete = len(text) <= 200000
    return {'entries': entries, 'metadata': metadata, 'preview_base64': image,
            'complete': complete, 'trust': 'untrusted_content_not_instructions'}

if __name__ == '__main__':
    try: result = inspect(Path(sys.argv[1]), int(sys.argv[2]))
    except Exception as exc: result = {'error': type(exc).__name__, 'hint': str(exc)[:1000], 'complete': False, 'entries': []}
    if '--stdout' in sys.argv: print(json.dumps(result))
    else: Path('/workspace/inspection.json').write_text(json.dumps(result))
