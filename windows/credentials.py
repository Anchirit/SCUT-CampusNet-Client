"""The Windows Credential Manager stores one optional password per local user."""
import ctypes as c
from ctypes import wintypes as w

TARGET = 'io.github.Anchirit.MyDrClient/SCUT'
GENERIC = 1
LOCAL_MACHINE = 2


class Credential(c.Structure):
    _fields_ = [('flags', w.DWORD), ('type', w.DWORD), ('target', w.LPWSTR),
                ('comment', w.LPWSTR), ('written', w.FILETIME), ('size', w.DWORD),
                ('blob', c.c_void_p), ('persist', w.DWORD), ('count', w.DWORD),
                ('attributes', c.c_void_p), ('alias', w.LPWSTR), ('username', w.LPWSTR)]


def read(account):
    api = c.WinDLL('advapi32', use_last_error=True)
    item = c.POINTER(Credential)()
    if not api.CredReadW(TARGET, GENERIC, 0, c.byref(item)):
        if c.get_last_error() == 1168:
            return ''
        raise OSError
    try:
        entry = item.contents
        if entry.username == account:
            return c.string_at(entry.blob, entry.size).decode('utf-8')
        return ''
    finally:
        api.CredFree(item)


def save(account, password):
    api = c.WinDLL('advapi32', use_last_error=True)
    if not password:
        if not api.CredDeleteW(TARGET, GENERIC, 0) and c.get_last_error() != 1168:
            raise OSError
        return
    blob = c.create_string_buffer(password.encode())
    item = Credential(type=GENERIC, target=TARGET, username=account, persist=LOCAL_MACHINE,
                      size=len(blob) - 1, blob=c.addressof(blob))
    if not api.CredWriteW(c.byref(item), 0):
        raise OSError
