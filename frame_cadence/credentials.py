import ctypes
from ctypes import wintypes


class Credential(ctypes.Structure):
    _fields_ = [
        ("Flags", wintypes.DWORD), ("Type", wintypes.DWORD),
        ("TargetName", wintypes.LPWSTR), ("Comment", wintypes.LPWSTR),
        ("LastWritten", wintypes.FILETIME), ("BlobSize", wintypes.DWORD),
        ("Blob", ctypes.c_void_p), ("Persist", wintypes.DWORD),
        ("AttributeCount", wintypes.DWORD), ("Attributes", ctypes.c_void_p),
        ("TargetAlias", wintypes.LPWSTR), ("UserName", wintypes.LPWSTR),
    ]


class WindowsCredentials:
    def __init__(self):
        api = ctypes.WinDLL("Advapi32.dll", use_last_error=True)
        self.write = api.CredWriteW
        self.write.argtypes = [ctypes.POINTER(Credential), wintypes.DWORD]
        self.read = api.CredReadW
        self.read.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                              ctypes.POINTER(ctypes.POINTER(Credential))]
        self.free = api.CredFree
        self.free.argtypes = [ctypes.c_void_p]
        self.free.restype = None
        self.remove = api.CredDeleteW
        self.remove.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]

    def set(self, identity, secret):
        raw = secret.encode("utf-16-le")
        if len(raw) > 2560:
            raise ValueError("API Key 长度超出系统凭据库限制")
        buffer = ctypes.create_string_buffer(raw)
        entry = Credential(Type=1, TargetName=f"FrameCadence/{identity}",
                           BlobSize=len(raw), Blob=ctypes.addressof(buffer), Persist=2,
                           UserName="Frame Cadence")
        if not self.write(ctypes.byref(entry), 0):
            raise OSError("写入 Windows 凭据管理器失败")

    def get(self, identity):
        entry = ctypes.POINTER(Credential)()
        if not self.read(f"FrameCadence/{identity}", 1, 0, ctypes.byref(entry)):
            if ctypes.get_last_error() == 1168:
                return None
            raise OSError("读取 Windows 凭据管理器失败")
        try:
            return ctypes.string_at(entry.contents.Blob, entry.contents.BlobSize).decode("utf-16-le")
        finally:
            self.free(entry)

    def delete(self, identity):
        if not self.remove(f"FrameCadence/{identity}", 1, 0) and ctypes.get_last_error() != 1168:
            raise OSError("删除 Windows 凭据失败")

