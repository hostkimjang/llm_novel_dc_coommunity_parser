"""새로 만든 불변 장부에 쓰는 Windows 읽기 lease와 디렉터리 변경 알림."""
import ctypes
import hashlib
import os
import struct
import uuid
from ctypes import wintypes


class _Overlapped(ctypes.Structure):
    _fields_ = [("internal", ctypes.c_size_t), ("internal_high", ctypes.c_size_t),
                ("offset", wintypes.DWORD), ("offset_high", wintypes.DWORD), ("event", wintypes.HANDLE)]


class FrameReadLeases:
    """검증한 frame을 쓰기·삭제하지 못하게 잡아 두고, writer lock 안에서 이름 공간의 변화를 확인한다."""

    @classmethod
    def open(cls, path):
        if os.name != "nt":
            return None
        try:
            return cls(path)
        except OSError:
            return None

    def __init__(self, path):
        self.leases = {}
        self.directory = self.event = None
        self.pending = False
        self.path = path
        self.api = ctypes.WinDLL("kernel32", use_last_error=True)
        ptr, h, dw = ctypes.c_void_p, wintypes.HANDLE, wintypes.DWORD
        specs = {
            "CreateFileW": (h, [wintypes.LPCWSTR, dw, dw, ptr, dw, dw, h]),
            "CreateEventW": (h, [ptr, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]),
            "CloseHandle": (wintypes.BOOL, [h]),
            "ResetEvent": (wintypes.BOOL, [h]),
            "WaitForSingleObject": (dw, [h, dw]),
            "CancelIoEx": (wintypes.BOOL, [h, ptr]),
            "GetOverlappedResult": (wintypes.BOOL, [h, ptr, ctypes.POINTER(dw), wintypes.BOOL]),
            "ReadDirectoryChangesW": (wintypes.BOOL, [h, ptr, dw, wintypes.BOOL, dw, ptr, ptr, ptr]),
        }
        for name, (result, args) in specs.items():
            function = getattr(self.api, name)
            function.restype, function.argtypes = result, args
        self.buffer = ctypes.create_string_buffer(65536)
        self.ov = _Overlapped()
        try:
            # 디렉터리 접근은 이 장부로 한정한다. 감시 중인 디렉터리는 옮기지 못하게 막는다.
            self.directory = self._open(path, 1, 3, 0x42000000)
            self.event = self.api.CreateEventW(None, True, False, None)
            if not self.event:
                raise ctypes.WinError(ctypes.get_last_error())
            self._arm()
        except BaseException:
            self.close()
            raise

    def _open(self, path, access, sharing, flags):
        handle = self.api.CreateFileW(str(path), access, sharing, None, 3, flags, None)
        if handle == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        return handle

    def _arm(self):
        self.api.ResetEvent(self.event)
        self.ov = _Overlapped(event=self.event)
        if not self.api.ReadDirectoryChangesW(self.directory, self.buffer, len(self.buffer), False,
                                              3, None, ctypes.byref(self.ov), None):
            raise ctypes.WinError(ctypes.get_last_error())
        self.pending = True

    def pin(self, path, digest):
        if path.name in self.leases:
            return
        # NT 공유 계약은 다른 디렉터리에 있는 것까지 모든 hard link에 적용된다.
        handle = self._open(path, 0x80000000, 1, 0x00200000)  # OPEN_REPARSE_POINT
        try:
            if path.lstat().st_file_attributes & 0x400:
                raise OSError("cannot lease a reparse point")
            if hashlib.sha256(path.read_bytes()).digest() != digest:
                raise OSError("frame changed before its verified read lease")
        except BaseException:
            self.api.CloseHandle(handle)
            raise
        self.leases[path.name] = handle

    def changed_names(self):
        # 고유한 파일 생성이 FIFO 장벽 역할을 한다. event만 polling하면 이미 끝난 rename의 알림이
        # 아직 오는 중일 때 이를 놓칠 수 있다.
        marker = self.path / (".frame-watch-" + uuid.uuid4().hex + ".tmp")
        marker.touch(exist_ok=False)
        try:
            names = set()
            while True:
                if self.api.WaitForSingleObject(self.event, 1000) != 0:
                    raise OSError("directory notification unavailable")
                used = wintypes.DWORD()
                if not self.api.GetOverlappedResult(self.directory, ctypes.byref(self.ov), ctypes.byref(used), False):
                    raise ctypes.WinError(ctypes.get_last_error())
                self.pending = False
                if not used.value:
                    raise OSError("directory notification overflow")
                data = self.buffer.raw[:used.value]
                self._arm()
                off, reached = 0, False
                while True:
                    if off + 12 > len(data):
                        raise OSError("truncated directory notification")
                    jump, action, size = struct.unpack_from("<III", data, off)
                    if off + 12 + size > len(data) or (jump and jump < 12 + size):
                        raise OSError("invalid directory notification")
                    name = data[off+12:off+12+size].decode("utf-16-le")
                    reached |= name == marker.name and action == 1
                    if not (name.startswith(".") and name.endswith(".tmp")):
                        names.add(name)
                    if not jump:
                        break
                    off += jump
                if reached:
                    return names
        finally:
            marker.unlink(missing_ok=True)

    def close(self):
        if self.pending:
            self.api.CancelIoEx(self.directory, ctypes.byref(self.ov))
            used = wintypes.DWORD()
            self.api.GetOverlappedResult(self.directory, ctypes.byref(self.ov), ctypes.byref(used), True)
            self.pending = False
        for handle in self.leases.values():
            self.api.CloseHandle(handle)
        self.leases.clear()
        for name in ("directory", "event"):
            handle = getattr(self, name)
            if handle:
                self.api.CloseHandle(handle)
                setattr(self, name, None)

    def __del__(self):
        if getattr(self, "directory", None):
            self.close()
