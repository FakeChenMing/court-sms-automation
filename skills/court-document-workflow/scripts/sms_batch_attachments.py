"""Retain the companions in an exactly identified SMS delivery without claiming content review."""
from collections import defaultdict
import hashlib
import json
from pathlib import Path


def batch_inventory(event, ledger):
    case = event['case_number']
    by_path = defaultdict(list)
    for doc in ledger['documents'].values():
        if doc.get('case_number') == case:
            for path in doc.get('paths', []):
                by_path[str(Path(path).resolve())].append(doc)
    sources = {}
    for member in event['receipt_documents']:
        b = member['binding']
        if b.get('binding_kind') == 'download_manifest':
            sources[b['binding_source']] = b
    rows, issues = [], []
    for manifest, binding in sorted(sources.items(), key=lambda item: item[1]['received_at']):
        folder = Path(manifest).resolve().parent
        try:
            contents = json.loads(Path(manifest).read_text())
            if contents.get('received_at') != binding['received_at'] or not isinstance(contents.get('documents'), list):
                raise ValueError('批次与已核收件不符')
        except (OSError, ValueError):
            issues.append(folder.name + '的送达清单需要核对')
            continue
        batch = []
        for item in contents['documents']:
            try:
                path = Path(item['path']).resolve()
                if path.parent != folder or path.suffix.lower() != '.pdf':
                    raise ValueError('材料路径与清单不符')
                matches = [doc for doc in by_path[str(path)] if doc['sha256'] == item['sha256'] and any(
                    d.get('source_rowid') == binding['source_rowid'] and d.get('received_at') == binding['received_at']
                    for d in doc.get('deliveries', []))]
                if len(matches) != 1 or hashlib.sha256(path.read_bytes()).hexdigest() != item['sha256']:
                    raise ValueError('同案文书或文件指纹未核实')
                row = dict(document_id=matches[0]['id'], received_at=binding['received_at'],
                           rowid=binding['source_rowid'], path=str(path), sha=item['sha256'], name=path.name)
                if row not in batch:
                    batch.append(row)
            except (OSError, KeyError, TypeError, ValueError):
                label = Path(str(item.get('name', '材料'))).name if isinstance(item, dict) else '材料'
                issues.append(f'{folder.name}的随附文件需补核：{label}')
        rows.extend(batch)
    return rows, issues


def include_batch_documents(event, ledger):
    rows, issues = batch_inventory(event, ledger)
    paths = event['attachment_paths']
    seen = {hashlib.sha256(Path(path).read_bytes()).hexdigest() for path in paths}
    for row in rows:
        if row['sha'] not in seen:
            paths.append(row['path'])
            seen.add(row['sha'])
    event['sms_delivery_attachments'] = rows
    event['sms_batch_attachment_issues'] = issues


def validate_batch(event, ledger):
    rows, issues = batch_inventory(event, ledger)
    if rows != event['sms_delivery_attachments'] or issues != event.get('sms_batch_attachment_issues', []):
        raise ValueError('同次送达材料发生变化，请重新核对收件组')
    attached = {r['sha256'] for r in event['attachment_manifest']}
    if any(row['sha'] not in attached for row in rows):
        raise ValueError('收件日程尚缺送达清单中已核实的附件')
