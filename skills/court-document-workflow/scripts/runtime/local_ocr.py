"""Local PDF text, MinerU and PaddleOCR with per-page provenance."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import sys
import tempfile

for vendor in (Path(__file__).resolve().parent.parent / 'vendor',):
    if (vendor / 'pymupdf').is_dir():
        sys.path.insert(0, str(vendor))
import pymupdf as fitz
if __package__:
    from . import ocr_markdown as md
    from .court_schedule_notices import run_guarded_ocr
else:
    import ocr_markdown as md
    from court_schedule_notices import run_guarded_ocr

BIN = Path(os.environ.get('COURT_LOCAL_OCR_BIN',str(Path.home()/'.local/bin')))
PADDLE_ENGINE = 'PaddleOCR/PP-OCRv6_medium'
MINERU_ENGINE = 'MinerU/pipeline'
LOCAL_ENGINES = (PADDLE_ENGINE, MINERU_ENGINE)
CRITICAL = re.compile(r'\d[\d,.，]*\s*(?:年|月|日|时|元|%|号)|[A-Z0-9]{6,}|签收|签名|签字|盖章|印章|手写|落款')
SENSITIVE_OCR_TOKEN = re.compile(
    r'[0-9〇零一二三四五六七八九十百千万年月日时分点元角分号第期不未无免非另'
    r'原告被告上诉申请执行被传唤法庭处所地点提交缴纳交纳预交异议届满截止送达签收冻结查封勘验鉴定]'
)
save = md.atomic


def _poly_bbox(polys, index):
    if not isinstance(polys, list) or index >= len(polys):
        return None
    pts = polys[index]
    try:
        if isinstance(pts, list) and len(pts) == 4 and all(isinstance(v, (int, float)) for v in pts):
            return [round(float(v), 1) for v in pts]
        xs = [float(p[0]) for p in pts]
        ys = [float(p[1]) for p in pts]
        return [round(min(xs), 1), round(min(ys), 1), round(max(xs), 1), round(max(ys), 1)]
    except (TypeError, ValueError, IndexError, KeyError):
        return None


def analyze_ocr_lines(lines, scores, polys=None):
    """Record low-score lines with regions; separate tiny non-semantic seal/edge noise from substantive text."""
    low_lines = []
    high_scores = []
    for idx, (line, score) in enumerate(zip(lines, scores)):
        if score < 0.75:
            low_lines.append({
                'line_index': idx + 1,
                'text': line,
                'score': round(float(score), 4),
                'bbox': _poly_bbox(polys, idx),
            })
        else:
            high_scores.append(float(score))
    if not low_lines:
        return False, []
    cleaned_lengths = [len(re.sub(r'[\s\W_]+', '', item['text'])) for item in low_lines]
    benign_noise = (
        len(low_lines) <= 2
        and len(high_scores) >= 3
        and min(high_scores) >= 0.82
        and all(length <= 2 and not SENSITIVE_OCR_TOKEN.search(item['text']) for item, length in zip(low_lines, cleaned_lengths))
    )
    for item in low_lines:
        item['classification'] = 'benign_edge_or_seal_fragment' if benign_noise else 'substantive_uncertain'
    return (not benign_noise), low_lines

def complete_layer(page,text):
    if not text.strip() or re.search(r'[\ufffd\x00-\x08\ue000-\uf8ff]',text):
        return False
    stamp_rects=[a.rect for a in (page.annots() or []) if a.type[1]=='Stamp']
    words=page.get_text('words')
    if not words:
        return False
    for item in page.get_image_info():
        rect=fitz.Rect(item['bbox']) & page.rect
        if rect.is_empty: continue
        fraction=rect.get_area()/max(page.rect.get_area(),1)
        # Small square QR codes and seal graphics still need original-page review.
        if fraction<0.06 and any(r.contains(rect) or (r & rect).get_area()>rect.get_area()*0.9 for r in stamp_rects): continue
        if fraction<0.018 and 0.7<rect.width/max(rect.height,1)<1.4: continue
        if fraction<0.001: continue
        overlay=[w for w in words if rect.contains(fitz.Point((w[0]+w[2])/2,(w[1]+w[3])/2))]
        if not overlay or fraction>0.2:
            # For a scanned background with a text overlay, check for uncovered
            # printed lines instead of treating a page number as a complete layer.
            pix=page.get_pixmap(matrix=fitz.Matrix(1,1),colorspace=fitz.csGRAY,clip=rect,alpha=False)
            from PIL import Image, ImageDraw
            mask=Image.frombytes('L',(pix.width,pix.height),pix.samples)
            draw=ImageDraw.Draw(mask)
            for w in overlay:
                r=fitz.Rect(w[:4])*page.rotation_matrix
                draw.rectangle((r.x0-pix.x-2,r.y0-pix.y-2,r.x1-pix.x+2,r.y1-pix.y+2),fill=255)
            if sum(mask.histogram()[:155])>max(20,rect.get_area()*0.0005): return False
    # Numerous outlined glyphs can represent text absent from the native layer.
    if sum(len(d['items']) for d in page.get_drawings() if d['type'] in ('f','fs'))>160 and len(text.strip())<40:
        return False
    return True

def paddle(page, directory, *, with_scores=False):
    raster = directory / 'page.png'
    page.get_pixmap(dpi=200, colorspace=fitz.csRGB, alpha=False).save(raster)
    result = run_guarded_ocr([
        os.environ.get('COURT_PADDLE_BIN',str(BIN / 'paddleocr-local')), 'ocr', '-i', str(raster),
        '--text_detection_model_name', 'PP-OCRv6_medium_det',
        '--text_recognition_model_name', 'PP-OCRv6_medium_rec',
        '--use_doc_orientation_classify', 'False', '--use_doc_unwarping', 'False',
        '--use_textline_orientation', 'False', '--device', 'cpu', '--save_path', str(directory)
    ])
    if result.returncode:
        raise RuntimeError(f'本地 PaddleOCR 执行失败，退出码 {result.returncode}')
    results = list(directory.rglob('*_res.json'))
    if len(results) != 1:
        raise ValueError('本地 PaddleOCR 未生成唯一页结果')
    data = json.loads(results[0].read_text())
    lines = data['rec_texts']
    scores = data.get('rec_scores', [])
    polys = data.get('rec_polys') or data.get('dt_polys') or data.get('rec_boxes') or []
    if not isinstance(lines, list) or not all(isinstance(line, str) for line in lines):
        raise ValueError('本地 PaddleOCR 返回格式不正确')
    if len(scores) == len(lines) and all(type(s) in (int, float) and 0 <= s <= 1 for s in scores):
        anomaly, low_details = analyze_ocr_lines(lines, scores, polys)
    else:
        anomaly, low_details = any(score < 0.75 for score in scores), []
    if with_scores:
        if len(scores) != len(lines) or any(type(s) not in (int, float) or not 0 <= s <= 1 for s in scores):
            raise ValueError('本地 PaddleOCR 缺少可信的逐行分数')
        return lines, scores, anomaly, low_details
    return '\n'.join(lines).strip(), anomaly, low_details


def mineru(page, directory):
    single = directory / 'page.pdf'
    with fitz.open() as pdf:
        pdf.insert_pdf(page.parent, from_page=page.number, to_page=page.number)
        pdf.save(single)
    result = run_guarded_ocr([os.environ.get('COURT_MINERU_BIN',str(BIN / 'mineru-local')), '-p', str(single),
                              '-o', str(directory), '-b', 'pipeline'])
    if result.returncode:
        return ''
    markdown = list(directory.rglob('page.md'))
    if len(markdown) != 1:
        return ''
    # Its image links point to the temporary parse directory; preserve actual text.
    return re.sub(r'!\[[^\]]*\]\([^)]*\)|<img\b[^>]*>', '',
                  markdown[0].read_text(), flags=re.I).strip()


def recognize_page(page, structured=False, *, line_evidence=None, diagnostics=None):
    lock_path = Path(tempfile.gettempdir()) / f'court-local-ocr-{os.getuid()}.lock'
    with lock_path.open('a') as lock, tempfile.TemporaryDirectory(prefix='local-ocr-') as root:
        fcntl.flock(lock, fcntl.LOCK_EX)
        directory = Path(root)
        if structured and Path(os.environ.get('COURT_MINERU_BIN', str(BIN / 'mineru-local'))).is_file():
            try:
                text = mineru(page, directory)
            except (FileNotFoundError, TimeoutError):
                text = ''
            if re.sub(r'<[^>]+>|[\s|*-]', '', text):
                return text, MINERU_ENGINE, len(text.strip()) < 8
        paddle_output = directory / 'paddle'
        paddle_output.mkdir()
        if line_evidence is None:
            text, low_confidence, low_details = paddle(page, paddle_output)
        else:
            lines, scores, low_confidence, low_details = paddle(page, paddle_output, with_scores=True)
            line_evidence.extend(zip(lines, scores))
            text = '\n'.join(lines).strip()
        if diagnostics is not None and low_details:
            diagnostics['low_score_lines'] = low_details
        if not text:
            raise ValueError(f'第 {page.number + 1} 页本地 OCR 返回空正文，待核对原件')
        return text, PADDLE_ENGINE, low_confidence or len(text.strip()) < 8


def read(source, kind='auto', allow_new=True):
    source = Path(source).absolute()
    with md.writing(source):
        digest = md.fingerprint(source)
        target = md.target(source)
        pages = md.read_companion(target, source, digest, kind)
        if pages is None and kind == 'auto':
            pages = md.cached_court(digest)
        with fitz.open(source) as original:
            if original.is_pdf:
                pages = read_pages(original, source, digest, kind, allow_new, pages)
            else:
                with fitz.open('pdf', original.convert_to_pdf()) as pdf:
                    pages = read_pages(pdf, source, digest, kind, allow_new, pages)
        md.publish(target, source, digest, kind, pages)
        return pages


def read_pages(pdf, source, digest, kind, allow_new, previous=None):
    cache = source.parent / 'OCR文本' / '.缓存' / digest / kind
    cache.mkdir(parents=True, exist_ok=True)
    structured = kind in ('structured', 'hotel') or (kind == 'auto' and re.search('发票|清单|表格|明细|报表', source.stem))
    pages = []
    for number in range(1, len(pdf) + 1):
        row = previous[number - 1] if previous and len(previous) == len(pdf) else {}
        if row.get('page') != number or row.get('source_sha256') != digest:
            row = {}
        saved = cache / f'{number}.json'
        if not md.page_complete(row) and saved.is_file():
            candidate = json.loads(saved.read_text())
            if candidate.get('page') == number and candidate.get('source_sha256') == digest:
                row = candidate
        if not md.page_complete(row) and row.get('status') != 'failed':
            row = dict(page=number, source_sha256=digest, status='pending', text='')
        pages.append(row)

    target = md.target(source)
    missing = [i for i, row in enumerate(pages) if not md.page_complete(row)]
    if missing:
        md.publish(target, source, digest, kind, pages)
    first_success = not any(md.page_complete(row) for row in pages)
    since_publish = 0
    try:
        for index in missing:
            number = index + 1
            try:
                row = extract_page(pdf[index], number, source, digest, structured, allow_new)
            except Exception as exc:
                if not allow_new or isinstance(exc, MemoryError) or 'OCR内存' in str(exc):
                    raise
                row = dict(page=number, source_sha256=digest, status='failed', text='',
                           needs_visual_review=True, error=f'{type(exc).__name__}: {exc}')
            save(cache / f'{number}.json', json.dumps(row, ensure_ascii=False))
            pages[index] = row
            since_publish += 1
            success = md.page_complete(row)
            if (first_success and success) or since_publish >= 5 or not success:
                md.publish(target, source, digest, kind, pages)
                since_publish = 0
            if success:
                first_success = False
    finally:
        if since_publish:
            md.publish(target, source, digest, kind, pages)
    incomplete = [str(row['page']) for row in pages if not md.page_complete(row)]
    if incomplete:
        raise RuntimeError(f'文字稿已保存，OCR 待补页：{", ".join(incomplete)}')
    return pages


def extract_page(page, number, source, digest, structured, allow_new):
    native = page.get_text(sort=True).strip()
    if complete_layer(page,native):
        text, engine, anomaly = native, 'PDF文字层', False
    else:
        if not allow_new:
            raise RuntimeError(f'第 {number} 页等待本地识别')
        text, engine, anomaly = recognize_page(page, structured)
    graphics = any(0.002 < (fitz.Rect(item['bbox']) & page.rect).get_area()/max(page.rect.get_area(),1) < 0.3
                   for item in page.get_image_info())
    review = bool(anomaly or CRITICAL.search(text) or page.first_annot is not None or graphics
                  or re.search('签收|签章|手写', source.stem))
    row = dict(page=number, text=text, engine=engine, source_sha256=digest, needs_visual_review=review,
               ocr_anomaly=anomaly, fields={})
    return row


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('path', type=Path)
    parser.add_argument('--kind', choices=['auto','structured','hotel','rail'], default='auto')
    parser.add_argument('--review-record', type=Path)
    args = parser.parse_args()
    if args.review_record:
        md.record_review(args.path, json.loads(args.review_record.read_text()))
    print(json.dumps(read(args.path, args.kind), ensure_ascii=False, indent=2))
