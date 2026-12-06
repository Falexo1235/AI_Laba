"""Local secrets are excluded from exports. Windows uses per-user DPAPI."""
import base64
import ctypes
import os
from pathlib import Path
import tempfile


class Blob(ctypes.Structure):
    _fields_=[("size",ctypes.c_ulong),("data",ctypes.POINTER(ctypes.c_ubyte))]


def crypt(data,decrypt=False):
    buffer=ctypes.create_string_buffer(data)
    source=Blob(len(data),ctypes.cast(buffer,ctypes.POINTER(ctypes.c_ubyte)))
    target=Blob()
    function=ctypes.windll.crypt32.CryptUnprotectData if decrypt else ctypes.windll.crypt32.CryptProtectData
    if not function(ctypes.byref(source),None,None,None,None,1,ctypes.byref(target)):
        raise OSError("Не удалось защитить локальный ключ Windows DPAPI.")
    try: return ctypes.string_at(target.data,target.size)
    finally: ctypes.windll.kernel32.LocalFree(target.data)


class Secrets:
    def __init__(self,root): self.root=root

    def read(self,name):
        path=self.root/(name+".secret")
        if not path.exists(): return ""
        data=path.read_bytes()
        if data.startswith(b"DPAPI:"): return crypt(base64.b64decode(data[6:]),True).decode()
        return data.decode()

    def write(self,name,value):
        if not isinstance(value,str) or len(value)>2000 or "\n" in value or "\r" in value:
            raise ValueError("Некорректный ключ.")
        path=self.root/(name+".secret")
        if not value:
            path.unlink(missing_ok=True)
            return
        data=value.encode()
        if os.name=="nt": data=b"DPAPI:"+base64.b64encode(crypt(data))
        with tempfile.NamedTemporaryFile(dir=self.root,delete=False) as f:
            temporary=Path(f.name)
            os.chmod(temporary,0o600)
            f.write(data)
        temporary.replace(path)
