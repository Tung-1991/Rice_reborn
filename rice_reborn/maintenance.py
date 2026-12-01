"""Offline launcher operations. Never construct Service, send orders or Telegram."""
import argparse
from contextlib import closing, contextmanager
from copy import deepcopy
import hashlib
import importlib
from importlib import metadata
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sqlite3
import stat
import sys
import tempfile
import time
import uuid
import zipfile
import zlib

from dotenv import dotenv_values
from .config import DEFAULT_RULES, DEFAULT_SETTINGS, RULE_VERSION, Environment, validate_settings
from .execution import FINAL
from .lease import RuntimeLease
from .models import dec
from .store import Store


def runtime_paths():
    home=Path(os.getenv('RICE_HOME',Path.cwd())).resolve()
    env_file=Path(os.getenv('RICE_ENV_FILE',home/'.env')).absolute()
    return home,env_file


def paths():
    home,env_file=runtime_paths()
    values={**(dotenv_values(env_file) if env_file.exists() else {}),
        **{k:v for k,v in os.environ.items() if k.startswith(('RICE_','BINANCE_','TELEGRAM_'))}}
    return home,env_file,values


@contextmanager
def readonly(path):
    db=sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=10)
    db.row_factory=sqlite3.Row
    db.execute('PRAGMA query_only=ON')
    try: yield db
    finally: db.close()


def check_environment(lock=None):
    issues=[]
    if sys.version_info<(3,11): issues.append('Cần Python >= 3.11.')
    for name in ('flask','requests','dotenv','waitress','websocket','openpyxl','sqlite3','ssl'):
        try: importlib.import_module(name)
        except Exception as exc: issues.append(f'IMPORT {name}: {type(exc).__name__}')
    if lock:
        for line in Path(lock).read_text('utf-8').splitlines():
            line=line.strip()
            if not line or line.startswith('#'): continue
            name,expected=line.split('==',1)
            try: actual=metadata.version(name)
            except metadata.PackageNotFoundError: actual='MISSING'
            if actual!=expected: issues.append(f'{name}: {actual}; cần {expected}')
    home,env_file,values=paths()
    print('Python:',sys.version.split()[0],sys.executable)
    print('Runtime:',home/'data'/'v1')
    print('API:', 'CONFIGURED' if values.get('BINANCE_API_KEY') and values.get('BINANCE_API_SECRET') else 'NOT_CONFIGURED')
    print('Password:', 'CONFIGURED' if values.get('RICE_PASSWORD_HASH') else 'NOT_CONFIGURED')
    print('Access:',values.get('RICE_ACCESS_MODE') or 'direct','·',(values.get('RICE_HOST') or '127.0.0.1')+':'+str(values.get('RICE_PORT') or 8080))
    print('App allowlist:', 'SET' if values.get('RICE_ALLOWED_IPS') else 'EMPTY (kiểm tra firewall bên ngoài)')
    if os.name!='nt' and env_file.exists() and stat.S_IMODE(env_file.stat().st_mode)&0o077:
        issues.append('File .env có quyền group/other; cần chmod 600.')
    if real_risk_check(): issues.append('Cần đối soát rủi ro REAL trước khi triển khai bản khóa REAL.')
    for issue in issues: print('[FAIL]',issue)
    print('[CHECK]',len(issues),'lỗi. Không sửa API, dữ liệu hoặc khởi động backend.')
    return 1 if issues else 0


def real_risk_check():
    home,_,_=paths()
    directory=home/'data'/'v1'
    if directory.is_symlink() or directory.parent.is_symlink():
        print('[REAL REVIEW] Đường dẫn runtime không hợp lệ.')
        return 1
    orders=positions=unreadable=0
    for path in sorted(directory.glob('account-*.sqlite3')):
        if path.is_symlink():
            unreadable+=1
            continue
        try:
            with readonly(path) as db:
                for row in db.execute('SELECT kind,payload FROM documents WHERE kind IN ("order","position")'):
                    document=json.loads(row['payload'])
                    if document['mode']!='REAL': continue
                    if row['kind']=='order': orders+=document['status'] not in FINAL
                    else: positions+=bool(document.get('fees_pending'))
        except (sqlite3.Error, OSError, KeyError, ValueError, TypeError, ArithmeticError):
            unreadable+=1
    if orders or positions or unreadable:
        print('[REAL REVIEW] Lệnh đang mở/chưa đối soát:',orders,'· vị thế còn phí chưa đối soát:',positions,'· database không đọc được:',unreadable)
        return 1
    return 0


def check_state_files(files):
    issues=[]
    for path in files:
        if path.is_symlink(): issues.append(path.name+': không đọc symlink.'); continue
        try:
            with readonly(path) as db:
                if db.execute('PRAGMA quick_check').fetchone()[0]!='ok':
                    issues.append(path.name+': SQLite quick_check FAILED')
                    continue
                positions=set()
                for row in db.execute('SELECT id,payload FROM documents WHERE kind="position"'):
                    p=json.loads(row['payload']); positions.add(row['id'])
                    if dec(p['quantity'])<0 or dec(p['original'])<dec(p['quantity']):
                        issues.append(path.name+': quantity vị thế không hợp lệ')
                order_count=unknown=0
                for row in db.execute('SELECT payload FROM documents WHERE kind="order"'):
                    order=json.loads(row['payload']); order_count+=1
                    if dec(order['filled'])+dec(order['remaining'])!=dec(order['quantity']):
                        issues.append(path.name+': lượng lệnh không cân')
                    if order['side']=='SELL' and order['trade_id'] not in positions:
                        issues.append(path.name+': SELL thiếu vị thế liên kết')
                    unknown+=order['status'] in ('UNKNOWN','ACCOUNTING_PENDING')
                fills=db.execute('SELECT COUNT(*) FROM events WHERE kind="FILL"').fetchone()[0]
                print('[STATE]',path.name,'· positions',len(positions),'· orders',order_count,'· fills',fills,'· cần đối soát',unknown)
        except (sqlite3.Error, OSError, KeyError, ValueError, TypeError, ArithmeticError) as exc:
            issues.append(path.name+': dữ liệu không đọc được ('+type(exc).__name__+')')
    for issue in issues: print('[FAIL]',issue)
    return 1 if issues else 0


def state_check():
    home,_,_=paths()
    files=sorted((home/'data'/'v1').glob('account-*.sqlite3'))
    if not files: print('[STATE] Chưa có database LIVE; không tạo database giả.'); return 0
    result=check_state_files(files)
    print('[STATE] Chỉ đọc; không reset lock, nhận fill hoặc phục hồi runtime.')
    return result


def apply_va():
    env=Environment()
    lease=RuntimeLease(env.data/'runtime.lock')
    try:
        key=env.get('BINANCE_API_KEY')
        profile=hashlib.sha256(key.encode()).hexdigest()[:20] if key else 'public'
        store=Store(env.data/('account-'+profile+'.sqlite3'))
        settings=store.get('settings',default=deepcopy(DEFAULT_SETTINGS))
        settings['rules']=deepcopy(DEFAULT_RULES)
        store.put('settings','main',validate_settings(settings))
        store.event('preset:'+uuid.uuid4().hex,'SETTINGS',{'action':'PRESET_VA','version':RULE_VERSION})
        print('[VA]',RULE_VERSION,'· đã nạp ngưỡng cho profile hiện tại. Giữ vốn, watchlist, Priority, API và sổ tài chính.')
    finally: lease.close()


def digest_stream(source,destination=None):
    digest=hashlib.sha256()
    while chunk:=source.read(1024*1024):
        digest.update(chunk)
        if destination is not None: destination.write(chunk)
    return digest.hexdigest()


def verify_archive(path,snapshot_directory=None):
    with zipfile.ZipFile(path) as archive:
        if archive.getinfo('manifest.json').file_size>1024*1024:
            raise ValueError('Manifest backup quá lớn.')
        manifest=json.loads(archive.read('manifest.json'))
        files=manifest.get('files') if isinstance(manifest,dict) else None
        if not isinstance(files,dict) or sorted(archive.namelist())!=sorted([*files,'manifest.json']):
            raise ValueError('Danh sách file backup không khớp manifest.')
        for name,expected in files.items():
            is_database=re.fullmatch(r'data/v1/account-[A-Za-z0-9_-]+\.sqlite3',name) is not None
            if not is_database and name not in ('config/.env','data/v1/session.key'):
                raise ValueError('Backup chứa đường dẫn không hợp lệ.')
            with archive.open(name) as source:
                if snapshot_directory is None or not is_database: actual=digest_stream(source)
                else:
                    with (snapshot_directory/PurePosixPath(name).name).open('xb') as target:
                        actual=digest_stream(source,target)
            if actual!=expected: raise ValueError('Checksum backup không khớp.')


def verify_backup(path):
    try:
        with tempfile.TemporaryDirectory(prefix='rice-restore-check-') as temporary:
            snapshots=Path(temporary)
            verify_archive(path,snapshots)
            files=sorted(snapshots.glob('account-*.sqlite3'))
            if check_state_files(files): return 1
    except (OSError, KeyError, ValueError, RuntimeError, zipfile.BadZipFile, zlib.error) as exc:
        print('[FAIL] Backup không hợp lệ:',type(exc).__name__)
        return 1
    print('[BACKUP] Checksum hợp lệ; đã kiểm tra',len(files),'database trong thư mục tạm.')
    return 0


def backup(directory):
    home,env_file=runtime_paths()
    data=home/'data'/'v1'
    if not data.exists(): raise ValueError('Chưa có runtime LIVE để backup.')
    lock=data/'runtime.lock'
    if any(path.is_symlink() for path in (data,data.parent,lock,env_file)):
        raise ValueError('Không backup runtime, lock hoặc cấu hình symlink.')
    lease=RuntimeLease(lock)
    try:
        if os.name!='nt' and os.geteuid()==0:
            owner=data.stat()
            os.chown(lock,owner.st_uid,owner.st_gid,follow_symlinks=False)
        directory=Path(directory).resolve()
        directory.mkdir(parents=True,exist_ok=True,mode=0o700)
        if os.name!='nt' and stat.S_IMODE(directory.stat().st_mode)&0o077:
            raise ValueError('Thư mục backup phải có quyền 700 vì chứa credentials.')
        target=directory/('rice-backup-'+time.strftime('%Y%m%d-%H%M%S',time.gmtime())+'-'+uuid.uuid4().hex[:8]+'.zip')
        fd,partial=tempfile.mkstemp(prefix='.rice-backup-',dir=directory); os.close(fd)
        try:
            with zipfile.ZipFile(partial,'w',zipfile.ZIP_DEFLATED) as archive:
                manifest={'version':RULE_VERSION,'created_at':time.time(),'files':{}}
                def add(path,name):
                    if path.is_symlink(): raise ValueError('Không backup symlink.')
                    if path.exists():
                        with path.open('rb') as source,archive.open(name,'w',force_zip64=True) as target:
                            manifest['files'][name]=digest_stream(source,target)
                add(env_file,'config/.env'); add(data/'session.key','data/v1/session.key')
                for path in sorted(data.glob('account-*.sqlite3')):
                    if path.is_symlink(): raise ValueError('Database symlink không được backup.')
                    # Runtime lease makes committed DB/WAL stable. Open a private copy
                    # so a root backup never creates root-owned WAL/SHM in app data.
                    with tempfile.TemporaryDirectory(prefix='rice-snapshot-',dir=directory) as temporary:
                        copied=Path(temporary)/path.name
                        shutil.copyfile(path,copied)
                        wal=Path(str(path)+'-wal')
                        if wal.is_symlink(): raise ValueError('WAL symlink không được backup.')
                        if wal.exists(): shutil.copyfile(wal,str(copied)+'-wal')
                        destination=Path(temporary)/('snapshot-'+path.name)
                        with readonly(copied) as source,closing(sqlite3.connect(destination)) as out: source.backup(out)
                        add(destination,'data/v1/'+path.name)
                archive.writestr('manifest.json',json.dumps(manifest,ensure_ascii=False,indent=2))
            verify_archive(partial)
            with open(partial,'rb+') as stream: os.fsync(stream.fileno())
            os.chmod(partial,0o600); os.replace(partial,target)
            if os.name!='nt':
                directory_fd=os.open(directory,os.O_RDONLY|os.O_DIRECTORY)
                try: os.fsync(directory_fd)
                finally: os.close(directory_fd)
            print('[BACKUP]',target)
            print('[BACKUP] Có credentials/session. Quyền 600; không đưa lên Git hoặc gửi công khai. Logs/backtest không nằm trong bản sao này.')
            return target
        finally:
            if os.path.exists(partial): os.unlink(partial)
    finally: lease.close()


def configure_access(mode,allowed_ips='',port=None):
    env=Environment(); lease=RuntimeLease(env.data/'runtime.lock')
    try:
        port=env.port if port is None else port
        env.save_access({'RICE_ACCESS_MODE':mode,'RICE_HOST':'0.0.0.0' if mode=='direct' else '127.0.0.1',
            'RICE_PORT':str(port),'RICE_COOKIE_SECURE':'1' if mode=='https' else '0','RICE_ALLOWED_IPS':allowed_ips})
        print('[ACCESS]',mode,'· port',port,'· đã lưu. Không sửa firewall, SSH hoặc chứng chỉ.')
        if mode=='https': print('[ACCESS] Cần reverse proxy HTTPS được cấu hình riêng; backend chỉ nghe loopback.')
        elif mode=='direct': print('[ACCESS] HTTP chưa mã hóa. Whitelist nguồn truy cập không thay thế TLS/SSH tunnel.')
    finally: lease.close()


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=('check','state-check','real-risk-check','preset-va','backup','backup-verify','access-show','access-set'))
    parser.add_argument('--lock'); parser.add_argument('--directory'); parser.add_argument('--archive')
    parser.add_argument('--mode',choices=('direct','ssh','https')); parser.add_argument('--allow-ips',default='')
    parser.add_argument('--port',type=int)
    args=parser.parse_args()
    if args.action=='check': raise SystemExit(check_environment(args.lock))
    if args.action=='state-check': raise SystemExit(state_check())
    if args.action=='real-risk-check': raise SystemExit(real_risk_check())
    if args.action=='preset-va': apply_va()
    if args.action=='backup':
        if not args.directory: parser.error('backup cần --directory')
        backup(args.directory)
    if args.action=='backup-verify':
        if not args.archive: parser.error('backup-verify cần --archive')
        raise SystemExit(verify_backup(args.archive))
    if args.action=='access-set':
        if not args.mode: parser.error('access-set cần --mode')
        configure_access(args.mode,args.allow_ips,args.port)
    if args.action=='access-show':
        _,_,values=paths()
        mode=values.get('RICE_ACCESS_MODE') or 'direct'
        print('Truy cập:',{'direct':'IP trực tiếp','ssh':'SSH tunnel','https':'HTTPS'}.get(mode,mode))
        print('Web trên VPS:',values.get('RICE_HOST','127.0.0.1')+':'+str(values.get('RICE_PORT') or 8080))
        if mode=='direct':
            print('UI: http://IP-PUBLIC-VPS:'+str(values.get('RICE_PORT') or 8080))
            print('Whitelist IP public nhà ở Cloud Firewall. IP đổi: cập nhật rule cloud; để app allowlist trống nếu chỉ quản lý tại cloud.')
            print('HTTP chưa mã hóa đường truyền. Script không tự sửa firewall.')
        elif mode=='ssh':
            connection=os.environ.get('RICE_SSH_CONNECTION','').split()
            host=connection[2] if len(connection)==4 else 'IP-VPS'
            ssh_port=connection[3] if len(connection)==4 else '22'
            if ':' in host: host='['+host+']'
            login=os.environ.get('RICE_SSH_LOGIN') or 'user'
            print('Trên máy WINDOWS, mở terminal và chạy:')
            print('ssh -N -o ServerAliveInterval=30 -o ExitOnForwardFailure=yes -p '+ssh_port+
                  ' -L 127.0.0.1:18080:127.0.0.1:'+str(values.get('RICE_PORT') or 8080)+' '+login+'@'+host)
            print('Sau đó mở trình duyệt trên máy nhà: http://127.0.0.1:18080')
            print('Giữ cửa sổ tunnel mở khi dùng web. Đóng tunnel thì Rice trên VPS vẫn chạy.')
        else: print('HTTPS proxy/chứng chỉ cấu hình riêng; backend chỉ nghe loopback.')


if __name__=='__main__': main()
