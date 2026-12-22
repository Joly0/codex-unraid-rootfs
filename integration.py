"""Run a disposable copy of the managed server on the initial Unraid rootfs."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
import base64
import ctypes as C
import json
import os
import select
import signal
import socket
import struct
from pathlib import Path
import subprocess
import sys
import tempfile
import time


BASE = Path(os.environ.get("CODEX_TEST_BASE", "/mnt/cache")).resolve()
LIB = C.CDLL(None, use_errno=True)
NS = "/proc/self/ns/mnt"
MS_PRIVATE_REC = (1 << 18) | 16384

def checked(function, *args):
    rc = function(*args)
    if rc < 0:
        e = C.get_errno()
        raise OSError(e, function.__name__ + ': ' + os.strerror(e))
    return rc


def initial(data):
    for row in data.splitlines():
        left, _, right = row.partition(b' - ')
        fields = left.split()
        if (len(fields) >= 5 and fields[0] == fields[1]
                and fields[4] == b'/' and right.startswith(b'rootfs ')):
            return True
    return False


def isolate():
    original = os.readlink(NS)
    os.unshare(os.CLONE_NEWNS)
    if os.readlink(NS) == original:
        raise RuntimeError('No new mount namespace')
    checked(LIB.mount, None, b'/', None, C.c_ulong(MS_PRIVATE_REC), None)
    if any(b'shared:' in line.partition(b' - ')[0]
           for line in Path('/proc/self/mountinfo').read_bytes().splitlines()):
        raise RuntimeError('Unexpected shared mount')


@contextmanager
def connect(path):
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(35)
        sock.connect(str(path))
        key = base64.b64encode(os.urandom(16)).decode()
        sock.sendall(('GET / HTTP/1.1\r\nHost: localhost\r\nConnection: Upgrade\r\n'
                      'Upgrade: websocket\r\nSec-WebSocket-Version: 13\r\n'
                      f'Sec-WebSocket-Key: {key}\r\n\r\n').encode())
        with sock.makefile('rb') as stream:
            status = stream.readline()
            if b' 101 ' not in status:
                raise RuntimeError(status)
            while stream.readline() not in (b'\r\n', b''):
                pass

            def send(payload, opcode=1):
                mask = os.urandom(4)
                n = len(payload)
                size = bytes([128+n]) if n < 126 else struct.pack('!BH', 254, n)
                sock.sendall(bytes([128+opcode])+size+mask+
                             bytes(b ^ mask[i%4] for i,b in enumerate(payload)))

            def receive():
                buf = bytearray()
                while True:
                    op,n = struct.unpack('BB',stream.read(2))
                    if n == 126:
                        n = int.from_bytes(stream.read(2),'big')
                    elif n == 127:
                        n = int.from_bytes(stream.read(8),'big')
                    if n > 4000000 or op & 15 == 8:
                        raise RuntimeError('Invalid frame or server disconnected')
                    data = stream.read(n)
                    if op & 15 == 9:
                        send(data,10)
                    elif op & 15 != 10:
                        buf.extend(data)
                        if op & 128:
                            return bytes(buf)
            yield send,receive

def client(send,receive):
    def request(i,method,params):
        send(json.dumps(dict(id=i,method=method,params=params)).encode())
        while True:
            response = json.loads(receive())
            if response.get('id') == i:
                if 'error' in response:
                    raise RuntimeError(response['error'])
                return response['result']
    request(1,'initialize',dict(clientInfo=dict(name='unraid_check',version='1')))
    send(b'{"method":"initialized"}')
    return request

def probe(request,cwd):
    result = request(2,'command/exec',dict(command=['/bin/pwd'],cwd=cwd,timeoutMs=10000,
        sandboxPolicy=dict(type='workspaceWrite',networkAccess=False)))
    if result.get('exitCode') != 0 or result.get('stdout','').strip() != cwd:
        raise RuntimeError(result)
    print('Sandbox passed',cwd,flush=True)

def stop_test_updater(home):
    if home.parent != BASE or not home.name.startswith('cdx-test-'):
        raise ValueError('Expected an isolated test directory')
    prefix = os.fsencode(home/'packages/app-server-daemon') + b'/'
    for path in Path('/proc').glob('[0-9]*/cmdline'):
        try:
            args = path.read_bytes().split(b'\0')
            if not args[0].startswith(prefix) or args[1:4] != [b'app-server',b'daemon',b'pid-update-loop']:
                continue
            fd = os.pidfd_open(int(path.parent.name))
            try:
                if path.read_bytes().split(b'\0') != args:
                    continue
                signal.pidfd_send_signal(fd,signal.SIGTERM)
                if not select.select([fd],[],[],10)[0]:
                    raise RuntimeError('Test updater still running')
            finally:
                os.close(fd)
        except (FileNotFoundError,ProcessLookupError):
            continue
    print('Test updater cleanup complete.')

def check_storage(base):
    pool = Path('/mnt/cache')
    if not pool.is_mount() or base.stat().st_dev != pool.stat().st_dev:
        raise SystemExit('Cache pool is not mounted at the expected location.')
    stats = os.statvfs(base)
    if stats.f_bavail * stats.f_frsize < 2 * 1024**3:
        raise SystemExit('Less than 2 GiB free on the cache pool. Test skipped.')

POLICY = dict(type='workspaceWrite', networkAccess=False)

def execute(request, ident, cwd, command, *, writable_root=None):
    policy = POLICY.copy()
    if writable_root is not None:
        policy['writableRoots'] = [str(writable_root)]
    response = request(ident,'command/exec',dict(command=list(map(str,command)),cwd=str(cwd),
                       timeoutMs=15000,sandboxPolicy=policy))
    if response['exitCode'] != 0:
        raise RuntimeError(response)
    return response['stdout'].strip()

@contextmanager
def connected(path):
    with connect(path) as connection:
        yield client(*connection)

def daemon_checks(path,root):
    workspace = root/'workspace'
    workspace.mkdir()
    view = root/'view'
    view.mkdir()
    with ExitStack() as stack:
        clients = [stack.enter_context(connected(path)) for _ in range(2)]
        for idx,value in enumerate(('original','replacement')):
            source = root/value
            source.mkdir()
            (source/'marker').write_text(value)
            subprocess.run(['/bin/mount','--bind',source,view],check=True)
            try:
                with ThreadPoolExecutor(max_workers=2) as pool:
                    futures = [pool.submit(execute,request,2+idx,workspace,
                                           ['/bin/cat',view/'marker']) for request in clients]
                    if [f.result() for f in futures] != [value,value]:
                        raise RuntimeError('Stale view in one or both clients')
            finally:
                subprocess.run(['/bin/umount',view],check=True)
            print('Concurrent clients read',value,'and normal unmount passed',flush=True)
        allowed = workspace/'allow'
        blocked = root/'deny'
        code = """import errno, pathlib, sys
try:
    pathlib.Path(sys.argv[1]).touch(exist_ok=False)
except OSError as err:
    if err.errno not in (errno.EROFS,errno.EACCES,errno.EPERM):
        raise
    print('denied')
else:
    print('allowed')
"""
        # A request cwd need not be the app-server's policy cwd. Grant only
        # the fixture workspace explicitly and test both sides of that boundary.
        for request, target, expected in ((clients[0],allowed,'allowed'),(clients[1],blocked,'denied')):
            result = execute(request,4,workspace,['/usr/bin/python3','-IB','-c',code,target],
                             writable_root=workspace)
            if result != expected or target.is_file() != (expected == 'allowed'):
                raise RuntimeError(f'{target}: expected {expected}, got {result!r}')
            print(target.name, 'write:', result,flush=True)
    with connected(path) as request:
        probe(request,'/root')
    print('Client reconnect passed',flush=True)

def main(binary):
    os.umask(0o077)
    if os.geteuid() or not initial(Path('/proc/self/mountinfo').read_bytes()):
        sys.exit('Run from a regular Unraid root terminal')
    check_storage(BASE)
    if not BASE.is_relative_to("/mnt/cache") or BASE.stat().st_uid or BASE.stat().st_mode & 0o022:
        sys.exit("Use a root-owned cache directory without group or public write access")
    if len(os.fsencode(BASE)) > 44:
        sys.exit("Use a shorter cache path for the daemon socket")
    isolate()
    if not initial(Path('/proc/self/mountinfo').read_bytes()):
        sys.exit('Expected initial rootfs in outer test namespace')
    with (
        tempfile.TemporaryDirectory(prefix='cdx-test-', dir=BASE) as h,
        tempfile.TemporaryDirectory(prefix='cdx-fixture-', dir=BASE) as r,
    ):
        home,root=Path(h),Path(r)
        tmp = root/'temp'
        tmp.mkdir()
        env=dict(HOME=h,CODEX_HOME=h,LANG='C',TMPDIR=str(tmp),XDG_RUNTIME_DIR=h,
                 PATH='/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin',USER='root')
        sock = home/'app-server-control/app-server-control.sock'
        def cli(*args):
            return subprocess.run([binary,*args],env=env,cwd='/root',check=True,timeout=90)
        cli('--version')
        cli('sandbox','-c','sandbox_mode="workspace-write"','--','/bin/pwd')
        try:
            cli('app-server','daemon','start')
            for _ in range(200):
                if sock.is_socket():
                    break
                time.sleep(.1)
            if not sock.is_socket():
                raise RuntimeError('No socket in isolated home')
            daemon_checks(sock,root)
        finally:
            try:
                if sock.is_socket():
                    cli('app-server','daemon','stop')
            finally:
                stop_test_updater(home)
        if sock.is_socket():
            raise RuntimeError('Daemon socket still present')
    print('Isolated integration checks passed')

if __name__ == '__main__':
    if len(sys.argv) != 2 or sys.argv[1] in ("-h", "--help"):
        print("Usage: CODEX_TEST_BASE=/mnt/cache/codex-test python3 -IB ./integration.py /absolute/path/to/bin/codex")
        sys.exit(0 if len(sys.argv) == 2 else 2)
    main(Path(sys.argv[1]).resolve(strict=True))
