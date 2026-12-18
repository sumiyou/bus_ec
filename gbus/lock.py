"""같은 기록 폴더에 수집기 두 개가 동시에 쓰지 않게 한다. 강제로 꺼진 경우에는 운영체제가 잠금을 풀어준다."""
import hashlib
import os
import sys


def acquire(data_dir):
    """잠그면 들고 있어야 할 값을, 이미 누가 쓰고 있으면 None을 돌려준다."""
    if sys.platform == "win32":
        # collect.ps1과 같은 이름의 잠금을 써서 두 버전도 서로 겹치지 않는다
        import ctypes
        digest = hashlib.sha1(os.path.abspath(data_dir).lower().encode()).hexdigest().upper()
        name = "Local\\Gbus-" + "-".join(digest[i:i + 2] for i in range(0, 40, 2))
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateMutexW.restype = ctypes.c_void_p
        k.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
        k.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        k.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = k.CreateMutexW(None, False, name)
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        if k.WaitForSingleObject(handle, 0) in (0x0, 0x80):  # 얻음, 전 주인이 강제로 꺼짐
            return handle
        k.CloseHandle(handle)
        return None
    import fcntl
    f = open(os.path.join(data_dir, ".collect.lock"), "w")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        f.close()
        return None
    return f
