import ctypes, ctypes.wintypes as wintypes, os, sys

class DATA_BLOB(ctypes.Structure):
    _fields_ = [('cbData', wintypes.DWORD), ('pbData', ctypes.POINTER(ctypes.c_char))]

crypt32 = ctypes.WinDLL('crypt32', use_last_error=True)
kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
crypt32.CryptProtectData.argtypes = [ctypes.POINTER(DATA_BLOB), wintypes.LPCWSTR, ctypes.POINTER(DATA_BLOB), ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(DATA_BLOB)]
crypt32.CryptProtectData.restype = wintypes.BOOL
crypt32.CryptUnprotectData.argtypes = [ctypes.POINTER(DATA_BLOB), ctypes.POINTER(wintypes.LPWSTR), ctypes.POINTER(DATA_BLOB), ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(DATA_BLOB)]
crypt32.CryptUnprotectData.restype = wintypes.BOOL
kernel32.LocalFree.argtypes = [ctypes.c_void_p]
kernel32.LocalFree.restype = ctypes.c_void_p

def _blob(data: bytes):
    buf = ctypes.create_string_buffer(data, len(data))
    b = DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    return b, buf

def protect(data: bytes, entropy: bytes = b'CodexAccountSwitcher:v1') -> bytes:
    inb, _buf = _blob(data)
    ent, _buf2 = _blob(entropy)
    out = DATA_BLOB()
    if not crypt32.CryptProtectData(ctypes.byref(inb), None, ctypes.byref(ent), None, None, 0x1, ctypes.byref(out)):
        raise OSError(f'CryptProtectData failed: {ctypes.get_last_error()}')
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        kernel32.LocalFree(out.pbData)

def unprotect(data: bytes, entropy: bytes = b'CodexAccountSwitcher:v1') -> bytes:
    inb, _buf = _blob(data)
    ent, _buf2 = _blob(entropy)
    out = DATA_BLOB()
    if not crypt32.CryptUnprotectData(ctypes.byref(inb), None, ctypes.byref(ent), None, None, 0x1, ctypes.byref(out)):
        raise OSError(f'CryptUnprotectData failed: {ctypes.get_last_error()}')
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        kernel32.LocalFree(out.pbData)

if __name__ == '__main__':
    data = b'{"hello":"world"}'
    enc = protect(data)
    print('enc len', len(enc), enc[:8].hex())
    print('dec', unprotect(enc))
