"""crypt(3) of libxcrypt, the system's password hashing, through ctypes.

Python 3.13 has no crypt module. The control page hashes a typed login
password with it (imager_password, pi-forge#118), and the reference test of
pi-forge#111 (shared/imager_reference.py) checks with it that the hashes of
Imager's cryptPassword verify as a Raspberry Pi OS or NixOS login would
check them.
"""
import ctypes
import ctypes.util
import functools

# sizeof(struct crypt_data) of libxcrypt 4: crypt_rn refuses a smaller one.
CRYPT_DATA_SIZE = 32768
# libxcrypt's sonames: libcrypt.so.2 without the glibc-compatible API, as the
# control image builds it, and libcrypt.so.1 with it, as Debian, Ubuntu and
# Fedora ship it. They are loaded by name first: on musl, as in the control
# image, ctypes.util.find_library finds nothing (no ldconfig -p, no gcc).
SONAMES = ("libcrypt.so.2", "libcrypt.so.1")


class Unavailable(RuntimeError):
    """libxcrypt cannot be loaded."""


def _load(names):
    for name in names:
        try:
            return name, ctypes.CDLL(name, use_errno=True)
        except OSError:
            continue
    return None, None


@functools.cache
def _library():
    found = ctypes.util.find_library("crypt")
    name, library = _load(SONAMES + ((found,) if found else ()))
    if library is None:
        raise Unavailable(f"libxcrypt ({' or '.join(SONAMES)}) is not installed")
    try:
        crypt_rn = library.crypt_rn
    except AttributeError:
        raise Unavailable(f"{name} has no crypt_rn: it is not libxcrypt") from None
    crypt_rn.restype = ctypes.c_char_p
    crypt_rn.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_int]
    return crypt_rn


def crypt(phrase, setting):
    """The crypt(3) hash of phrase for setting, which may be a whole hash:
    a password verifies when crypt(password, hash) == hash.

    phrase is a str (hashed as UTF-8) or bytes; a ValueError says that
    libxcrypt refused the setting, without the phrase.
    """
    if isinstance(phrase, str):
        phrase = phrase.encode("utf-8")
    if b"\0" in phrase:
        raise ValueError("a crypt(3) phrase cannot hold a NUL")
    data = ctypes.create_string_buffer(CRYPT_DATA_SIZE)
    result = _library()(phrase, setting.encode("ascii"), data, CRYPT_DATA_SIZE)
    # crypt_rn gives NULL, never a failure token, for a setting it refuses.
    if result is None:
        raise ValueError(f"libxcrypt refused the setting (errno {ctypes.get_errno()})")
    return result.decode("ascii")
