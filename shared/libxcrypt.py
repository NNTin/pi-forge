"""crypt(3) of libxcrypt, the system's password hashing, through ctypes.

Python 3.13 has no crypt module. The reference test of pi-forge#111
(shared/imager_reference.py) checks with it that the hashes of Imager's
cryptPassword verify as a Raspberry Pi OS or NixOS login would check them.
"""
import ctypes
import ctypes.util

# sizeof(struct crypt_data) of libxcrypt 4: crypt_rn refuses a smaller one.
CRYPT_DATA_SIZE = 32768


class Unavailable(RuntimeError):
    """libxcrypt cannot be loaded."""


def _library():
    name = ctypes.util.find_library("crypt")
    if name is None:
        raise Unavailable("libxcrypt (libcrypt.so.1) is not installed")
    library = ctypes.CDLL(name, use_errno=True)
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
