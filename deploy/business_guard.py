"""Let the business UID borrow only three read-only, already locked descriptors."""
from array import array
from contextlib import contextmanager
import os
import socket
import stat
import struct
import threading

from server.quote_deployment import QuoteDeploymentBusy, local_guard


class GuardBroker:
    def __init__(self, prefix):
        from deploy.business_access import account
        self.uid, gid = account()
        self.prefix = prefix
        self.path = prefix/'.business'/'quote-guard.sock'
        self.listener = socket.socket(socket.AF_UNIX)
        try:
            directory = self.path.parent
            if directory.resolve()!=directory or directory.stat().st_uid!=0 or directory.stat().st_mode & 0o022:
                raise ValueError('BUSINESS_GUARD_PATH_UNSAFE')
            if os.path.lexists(self.path):
                if not stat.S_ISSOCK(self.path.lstat().st_mode):
                    raise ValueError('BUSINESS_GUARD_PATH_UNSAFE')
                self.path.unlink()
            self.listener.bind(str(self.path))
            os.chown(self.path,0,gid)
            self.path.chmod(0o660)
            self.listener.listen(8)
            self.listener.settimeout(.5)
            self.stopped=threading.Event()
            self.thread=threading.Thread(target=self.serve,daemon=True)
            self.thread.start()
        except BaseException:
            self.listener.close()
            raise

    def serve(self):
        while not self.stopped.is_set():
            try:
                client, _ = self.listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            with client:
                try:
                    _, uid, _ = struct.unpack('3i',client.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))
                    if uid!=self.uid:
                        continue
                    client.settimeout(1)
                    with local_guard(self.prefix) as locks:
                        client.sendmsg([b'G'],[(socket.SOL_SOCKET,socket.SCM_RIGHTS,array('i',locks))])
                except (OSError, ValueError):
                    pass  # Closing without descriptors leaves the requester blocked.

    def close(self):
        self.stopped.set()
        self.listener.close()
        self.thread.join(2)
        self.path.unlink(missing_ok=True)


@contextmanager
def borrow_locks(prefix):
    fds=array('i')
    try:
        try:
            with socket.socket(socket.AF_UNIX) as client:
                client.settimeout(3)
                client.connect(str(prefix/'.business/quote-guard.sock'))
                _,uid,_=struct.unpack('3i',client.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))
                if uid!=0:
                    raise QuoteDeploymentBusy()
                data,ancillary,flags,_=client.recvmsg(1,socket.CMSG_SPACE(3*fds.itemsize),socket.MSG_CMSG_CLOEXEC)
                for level,kind,payload in ancillary:
                    if level==socket.SOL_SOCKET and kind==socket.SCM_RIGHTS:
                        fds.frombytes(payload)
                if data!=b'G' or flags & socket.MSG_CTRUNC or len(fds)!=3:
                    raise QuoteDeploymentBusy()
        except OSError:
            raise QuoteDeploymentBusy() from None
        yield
    finally:
        for fd in fds:os.close(fd)
