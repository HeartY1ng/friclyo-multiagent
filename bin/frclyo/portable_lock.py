"""跨进程短锁。Windows 用本地文件的字节锁，保留 POSIX 的共享读锁行为。"""
from contextlib import contextmanager
import errno
import os
import time

if os.name == "nt":
    import msvcrt
else:
    import fcntl


@contextmanager
def locked(stream, write=True):
    """调用方打开独立的锁文件。进程退出时系统释放锁，无需记录或探测 PID。"""
    fd = stream.fileno()
    if os.name != "nt":
        fcntl.flock(fd, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
        return

    # Windows 字节锁可以越过文件结尾。读者也串行进入，空文件无需写入占位字节。
    # 锁从当前位置开始，a+b 打开的位置可能在文件尾，故申请和释放前都定位到零。
    deadline = time.monotonic() + 40
    while True:
        stream.seek(0)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            break
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise
            if time.monotonic() >= deadline:
                raise TimeoutError("等待文件锁超时，请稍后重试") from exc
            time.sleep(0.025)
    try:
        yield
    finally:
        stream.seek(0)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
