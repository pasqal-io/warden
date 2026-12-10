import ctypes
import ctypes.util
from enum import IntEnum

# Load library
libname = ctypes.util.find_library("munge")
if not libname:
    raise RuntimeError("libmunge not found")

# The ctypes signatures and EMUNGE values below match the libmunge.so.2 ABI only.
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

lib.munge_ctx_strerror.argtypes = [munge_ctx_t]
lib.munge_ctx_strerror.restype = ctypes.c_char_p


class EMUNGE(IntEnum):
    """
    munge_err_t values from munge.h
    see: `man munge_decode`
    """

    SOCKET = 6
    BAD_CRED = 8
    CRED_EXPIRED = 15
    CRED_REPLAYED = 17
    CRED_UNAUTHORIZED = 18


class MungeError(Exception):
    """munged or libmunge failed, regardless of the credential."""


class MungeUnavailableError(MungeError):
    """munged could not be reached."""


class MungeCredentialError(MungeError):
    """munged rejected the credential itself."""


class MungeReplayError(MungeCredentialError):
    pass


class MungeExpiredError(MungeCredentialError):
    pass


class MungeUnauthorizedError(MungeCredentialError):
    """The credential is restricted to a UID/GID other than this process's."""


def decode_munge(token: bytes) -> tuple[bytes, int]:
    """Decode and validate a munge credential with the local munged.

    Args:
        token: The credential string, e.g. the value of the X-Munge-Cred header.

    Returns:
        A ``(payload, uid)`` tuple: the payload embedded in the credential
        (``b""`` if it has none) and the UID of the process that encoded it.

    Raises:
        MungeExpiredError: The credential is older than its TTL.
        MungeReplayError: The credential was already decoded.
        MungeUnauthorizedError: The credential is restricted to another UID/GID.
        MungeCredentialError: munged rejected the credential for another reason.
        MungeUnavailableError: munged could not be reached.
        MungeError: munged or libmunge failed for another reason.
        RuntimeError: The munge context could not be created.
    """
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
            # The context message is more detailed, e.g. it names the client UID
            # when the credential is restricted to another UID.
            detail = lib.munge_ctx_strerror(ctx) or lib.munge_strerror(rc)
            msg = detail.decode() if detail else f"munge error {rc}"
            if rc == EMUNGE.CRED_EXPIRED:
                raise MungeExpiredError(msg)
            if rc == EMUNGE.CRED_REPLAYED:
                raise MungeReplayError(msg)
            if rc == EMUNGE.CRED_UNAUTHORIZED:
                raise MungeUnauthorizedError(msg)
            if EMUNGE.BAD_CRED <= rc < EMUNGE.CRED_UNAUTHORIZED:
                raise MungeCredentialError(msg)
            if rc == EMUNGE.SOCKET:
                raise MungeUnavailableError(msg)
            raise MungeError(msg)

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
