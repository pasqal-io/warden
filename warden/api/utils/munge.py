import ctypes
import ctypes.util

# Load library
libname = ctypes.util.find_library("munge")
if not libname:
    raise RuntimeError("libmunge not found")

lib = ctypes.CDLL(libname)
# munge_decode mallocs the payload buffer; the caller must free it.
libc = ctypes.CDLL(ctypes.util.find_library("c"))
libc.free.argtypes = [ctypes.c_void_p]
libc.free.restype = None

munge_ctx_t = ctypes.c_void_p
uid_t = ctypes.c_uint
gid_t = ctypes.c_uint


lib.munge_ctx_create.argtypes = []
lib.munge_ctx_create.restype = munge_ctx_t

lib.munge_ctx_destroy.argtypes = [munge_ctx_t]
lib.munge_ctx_destroy.restype = None

lib.munge_decode.argtypes = [
    ctypes.c_char_p,  # cred
    munge_ctx_t,  # ctx
    ctypes.POINTER(ctypes.c_void_p),  # buf
    ctypes.POINTER(ctypes.c_int),  # len
    ctypes.POINTER(uid_t),  # uid
    ctypes.POINTER(gid_t),  # gid
]
lib.munge_decode.restype = ctypes.c_int

lib.munge_strerror.argtypes = [ctypes.c_int]
lib.munge_strerror.restype = ctypes.c_char_p


class MungeError(Exception):
    pass


class MungeReplayError(MungeError):
    pass


class MungeExpiredError(MungeError):
    pass


def decode_munge(token: bytes) -> tuple[bytes, int]:
    """Decode a munge token."""
    ctx = lib.munge_ctx_create()
    if not ctx:
        raise RuntimeError("munge_ctx_create failed")

    buf = ctypes.c_void_p()
    length = ctypes.c_int()
    uid = uid_t()
    gid = gid_t()

    try:
        rc = lib.munge_decode(
            token,
            ctx,
            ctypes.byref(buf),
            ctypes.byref(length),
            ctypes.byref(uid),
            ctypes.byref(gid),
        )

        if rc != 0:
            msg = lib.munge_strerror(rc).decode()
            # rc: 15
            if "expired" in msg.lower():
                raise MungeExpiredError(msg)
            # rc: 17
            elif "replayed" in msg.lower():
                raise MungeReplayError(msg)
            else:
                raise MungeError(msg if msg else f"munge error {rc}")

        if buf.value is None:
            if length.value == 0:
                return b"", uid.value
            raise MungeError("munge_decode returned an empty payload pointer")

        payload = ctypes.string_at(buf.value, length.value)
        return payload, uid.value

    finally:
        if buf.value:
            libc.free(buf)
        lib.munge_ctx_destroy(ctx)
