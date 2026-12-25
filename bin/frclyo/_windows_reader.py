"""Windows 原生只读句柄。固定每段父目录，拒绝目录联接、设备和重解析点。"""
from contextlib import contextmanager, ExitStack
import ctypes
from ctypes import wintypes
import msvcrt
import os
from pathlib import Path
import re
import stat


# 只使用系统库。句柄不继承，不允许共享删除，已核验的目录在读取期间不能被换名。
_kernel = ctypes.WinDLL("kernel32", use_last_error=True)
_open = _kernel.CreateFileW
_open.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                  wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
_open.restype = wintypes.HANDLE
_close = _kernel.CloseHandle
_close.argtypes = (wintypes.HANDLE,)
_close.restype = wintypes.BOOL
_info = _kernel.GetFileInformationByHandleEx
_info.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD)
_info.restype = wintypes.BOOL
_INVALID = wintypes.HANDLE(-1).value
_OPEN_EXISTING, _OPEN_REPARSE, _BACKUP_SEMANTICS = 3, 0x00200000, 0x02000000
_READ_ATTRS, _GENERIC_READ, _SHARE_READ_WRITE = 0x80, 0x80000000, 3


def single_name(name):
    # 兼顾 ADS、DOS 设备名和 Win32 会自动折叠的文件名后缀。
    if (not isinstance(name, str) or not name or name.endswith((" ", "."))
            or re.search(r'[\\/:*?"<>|\x00-\x1f]', name)
            or re.fullmatch(r"(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[0-9¹²³])",
                            name.partition(".")[0].rstrip(" ").upper())):
        raise ValueError("需要普通的单段文件名")
    return name


def local_path(path):
    path = Path(path)
    if not path.is_absolute() or not re.fullmatch(r"[a-zA-Z]:", path.drive):
        raise ValueError("仅支持本机盘符绝对路径")
    for part in path.parts[1:]:
        single_name(part)
    return path


def _handle(path, folder, *, metadata=False):
    # 不跟随最后一段重解析点。父目录由调用者持有，目录类型以句柄的实际属性为准。
    handle = _open(str(path), _READ_ATTRS if folder or metadata else _GENERIC_READ, _SHARE_READ_WRITE,
                   None, _OPEN_EXISTING, _OPEN_REPARSE | _BACKUP_SEMANTICS, None)
    if handle == _INVALID:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        # FileAttributeTagInfo 由两个 DWORD 组成，首项为文件属性。
        attributes = (wintypes.DWORD * 2)()
        if not _info(handle, 9, attributes, ctypes.sizeof(attributes)):
            raise ctypes.WinError(ctypes.get_last_error())
        if (attributes[0] & stat.FILE_ATTRIBUTE_REPARSE_POINT
                or bool(attributes[0] & stat.FILE_ATTRIBUTE_DIRECTORY) != folder):
            raise ValueError("重解析点或文件类型不符")
        return handle
    except BaseException:
        _close(handle)
        raise


@contextmanager
def _pinned(path):
    handle = _handle(path, True)
    try:
        yield path
    finally:
        _close(handle)


@contextmanager
def directory(path):
    path = local_path(path)
    current = Path(path.anchor)
    with ExitStack() as held:
        held.enter_context(_pinned(current))
        for name in path.parts[1:]:
            current /= name
            held.enter_context(_pinned(current))
        yield current


def child_directory(parent, name):
    return _pinned(parent / single_name(name))


def stat_entry(parent, name):
    # 正文和输出文件只取元数据，绝不为了显示文件名打开其内容。
    entry = (parent / single_name(name)).lstat()
    if entry.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError("不读取重解析点")
    return entry


def file_stat(parent, name):
    # lstat 与 fstat 在不同版本 Python / NTFS 上的字段来源可能不同。
    # 两次比对统一走句柄，对结果文件仅申请 FILE_READ_ATTRIBUTES 权限。
    fd = read_fd(parent, name, metadata=True)
    try:
        return os.fstat(fd)
    finally:
        os.close(fd)


def read_fd(parent, name, *, metadata=False):
    handle = _handle(parent / single_name(name), False, metadata=metadata)
    try:
        return msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        _close(handle)
        raise
