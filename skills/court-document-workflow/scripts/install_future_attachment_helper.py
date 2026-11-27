"""Build a separate Calendar helper and activate it after a native read-only probe."""
import argparse
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import subprocess
import sys
import tempfile

from sms_model_guard import atomic

SOURCE = Path(__file__).resolve().parent / 'runtime' / 'court_event_attachment.m'
APP = 'CourtSMSFutureAttachments.app'
ENTRY = Path('Contents/MacOS/court_event_attachment')


def digest(path):
    with path.open('rb') as stream:
        hasher = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            hasher.update(chunk)
    return hasher.hexdigest()


def run(args, **kwargs):
    return subprocess.run([str(arg) for arg in args], check=True, **kwargs)


def app_info(bundle_id):
    usage = '读取所选日历核验原件与同步状态，按本机工作流授权登记或重传已确认的附件。'
    return {'CFBundleIdentifier': bundle_id, 'CFBundleName': '法院短信附件同步',
            'CFBundleDisplayName': '法院短信附件同步', 'CFBundleExecutable': ENTRY.name,
            'CFBundlePackageType': 'APPL', 'CFBundleInfoDictionaryVersion': '6.0',
            'CFBundleShortVersionString': '1.0', 'CFBundleVersion': '1', 'LSUIElement': True,
            'NSCalendarsFullAccessUsageDescription': usage, 'NSCalendarsUsageDescription': usage}


def verify_build(app, bundle_id):
    if app.is_symlink() or (app / ENTRY).resolve() != app / ENTRY:
        raise ValueError('构建目录或可执行文件指向了其他位置')
    info = plistlib.loads((app / 'Contents/Info.plist').read_bytes())
    if info != app_info(bundle_id):
        raise ValueError('应用标识或版本配置不匹配')
    run(['/usr/bin/codesign', '--verify', '--strict', app])
    return digest(app / ENTRY)


def install(state, bundle_id):
    settings = plistlib.dumps(app_info(bundle_id))
    build_id = hashlib.sha256(SOURCE.read_bytes() + settings).hexdigest()
    base = state / 'Applications' / build_id
    base.mkdir(parents=True, exist_ok=True)
    app = base / APP
    if app.exists():
        expected = (base / 'executable.sha256').read_text().strip()
        if verify_build(app, bundle_id) != expected:
            raise ValueError('已安装的可执行文件与本次构建指纹不符')
        return app, expected
    with tempfile.TemporaryDirectory(prefix='.attachment-build-', dir=base) as temp:
        staged = Path(temp) / APP
        (staged / ENTRY).parent.mkdir(parents=True)
        (staged / 'Contents/Info.plist').write_bytes(settings)
        run(['/usr/bin/xcrun', 'clang', '-O2', '-fobjc-arc', '-fblocks', '-framework', 'Foundation',
             '-framework', 'EventKit', SOURCE, '-o', staged / ENTRY])
        run(['/usr/bin/codesign', '--force', '--sign', '-', '--timestamp=none', staged])
        expected = verify_build(staged, bundle_id)
        stamp = Path(temp) / 'executable.sha256'
        stamp.write_text(expected + '\n')
        os.replace(stamp, base / 'executable.sha256')
        os.rename(staged, app)
    if verify_build(app, bundle_id) != expected:
        raise ValueError('落盘后的签名或二进制发生变化')
    return app, expected


def probe(app, calendar, uid, pdf):
    with pdf.open('rb') as stream:
        if pdf.suffix.lower() != '.pdf' or stream.read(5) != b'%PDF-':
            raise ValueError('请选择可读取的原件 PDF')
    expected = digest(pdf)
    with tempfile.TemporaryDirectory(prefix='court-helper-verification-') as temp:
        folder = Path(temp)
        packet, output, diagnostic = (folder / name for name in ('probe.json', 'result.json', 'stderr'))
        packet.write_text(json.dumps({'uid': uid, 'calendar': calendar, 'source_path': str(pdf)}))
        print('正在请求日历完全访问，并读取指定日程的附件。', flush=True)
        launch = subprocess.run(['/usr/bin/open', '-n', '-W', '--stdout', str(output), '--stderr', str(diagnostic),
                                 str(app), '--args', 'verify-install', str(packet)], capture_output=True, timeout=180)
        message = diagnostic.read_text().strip() if diagnostic.is_file() else ''
        if message or not output.is_file() or not output.stat().st_size:
            raise ValueError(message or f'日历应用未返回验收回执（启动状态 {launch.returncode}）')
        proof = json.loads(output.read_text())
    if not (isinstance(proof, dict) and proof.get('native_readback') is True
            and proof.get('uid') == uid and proof.get('source_sha256') == expected
            and proof.get('remote_url_registered') is True and digest(pdf) == expected):
        raise ValueError('日历回执与本次指定的 UID、PDF 或云端状态不一致')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state-dir', type=Path, default=Path(os.environ.get('COURT_STATE_DIR',
                        Path.home() / 'Library/Application Support/CourtSMSMonitor')))
    parser.add_argument('--build-only', action='store_true', help='only compile/sign; does not request access or mark ready')
    parser.add_argument('--calendar', help='name of the iCloud calendar containing the verification event')
    parser.add_argument('--uid', help='UID of one existing event in that calendar')
    parser.add_argument('--pdf', type=Path, help='original PDF already attached to the verification event')
    args = parser.parse_args(argv)
    supplied = (args.calendar, args.uid, args.pdf)
    if (args.build_only and any(supplied)) or (not args.build_only and not all(supplied)):
        parser.error('请使用 --build-only，或同时提供 --calendar、--uid、--pdf')
    if sys.platform != 'darwin':
        parser.error('需要安装 Xcode 或 Command Line Tools 的 macOS')
    bundle_id = os.environ.get('COURT_ATTACHMENT_BUNDLE_ID', 'org.courtworkflow.attachments')
    if not re.fullmatch(r'[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+', bundle_id):
        parser.error('COURT_ATTACHMENT_BUNDLE_ID 应是有效的点分应用标识')
    os.umask(0o077)
    state = args.state_dir.expanduser().resolve()
    state.mkdir(parents=True, exist_ok=True)
    with (state / 'future_attachment_install.lock').open('a+') as install_lock:
        fcntl.flock(install_lock, fcntl.LOCK_EX)
        app, expected = install(state, bundle_id)
        if args.build_only:
            print('编译与签名已完成。可执行文件 SHA-256', expected)
            return
        probe(app, args.calendar, args.uid, args.pdf.expanduser().resolve(strict=True))
        with (state / 'calendar_review.lock').open('a+') as calendar_lock:
            fcntl.flock(calendar_lock, fcntl.LOCK_EX)
            if verify_build(app, bundle_id) != expected:
                raise ValueError('验收期间应用发生变化')
            atomic(state / 'attachment_future_helper.json', {
                'ready': True, 'bundle_id': bundle_id, 'verified_at': datetime.now(timezone.utc).isoformat(),
                'executable_sha256': expected, 'executable_path': str(app / ENTRY),
            })
    print('原日程、PDF 内容及 iCloud 远端登记已核验，新版助手已就绪。')


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        sys.exit(str(error))
