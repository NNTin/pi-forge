"""Imager's cryptPassword, for the control page (pi-forge#118): a typed login
password hashed at once, as Imager hashes it when it writes a card.

    hash_password(password, release_date)   the crypt(3) hash

Imager v2.1.0 (CustomisationGenerator::cryptPassword, at the pin of
shared/pins.json) strips CR and LF, draws the salt's characters from
imager_settings.SALT_ALPHABET with the system CSPRNG, and hashes with the
scheme imager_settings.password_hashing picks for the manifest entry's
release_date (osUsesYescrypt):

  - yescrypt: 16 salt characters, given bare to Imager's bundled
    yescrypt_crypt, which takes them as the salt's raw bytes and writes the
    setting "$y$jB5$" + their encode64 (22 characters): yescrypt's
    YESCRYPT_DEFAULTS, N = 2^14, r = 8, p = 1.
  - sha256-crypt: "$5$" and 10 salt characters, with the default 5000
    rounds.

libxcrypt's crypt_gensalt can't write that yescrypt setting: its cost
parameter only reaches libxcrypt's own parameter sets, whose default is
"j9T" (N = 2^12, r = 32), and it draws its own salt bytes. So the setting is
written here, as Imager's yescrypt_crypt writes it, and libxcrypt's crypt_rn
hashes with it: the hash is the one a Raspberry Pi OS or NixOS login checks
with the same libxcrypt. The reference test of pi-forge#111 checks
imager_settings.password_hashing against Imager's own hashes.

Neither the password nor the hash is ever in an exception's message.
"""
import secrets

import imager_settings
import libxcrypt


class Invalid(ValueError):
    """The password can't be hashed; the message never holds it."""


def encode64(data):
    """yescrypt's encode64 (yescrypt-common.c): 3 bytes as 4 characters of
    SALT_ALPHABET, little-endian, and a last 1 or 2 bytes as 2 or 3."""
    alphabet = imager_settings.SALT_ALPHABET
    encoded = []
    for start in range(0, len(data), 3):
        chunk = data[start:start + 3]
        value = int.from_bytes(chunk, "little")
        for _ in range((len(chunk) * 8 + 5) // 6):
            encoded.append(alphabet[value & 0x3F])
            value >>= 6
    return "".join(encoded)


def salt(hashing):
    """hashing.salt_characters characters of SALT_ALPHABET from the system
    CSPRNG, as cryptPassword draws them with QRandomGenerator::system()."""
    return "".join(secrets.choice(imager_settings.SALT_ALPHABET) for _ in range(hashing.salt_characters))


def setting(hashing, salt_characters):
    """The crypt(3) setting that cryptPassword hashes with for these salt
    characters."""
    if len(salt_characters) != hashing.salt_characters or any(
            char not in imager_settings.SALT_ALPHABET for char in salt_characters):
        raise ValueError(f"a {hashing.algorithm} salt is {hashing.salt_characters} characters of SALT_ALPHABET")
    if hashing == imager_settings.YESCRYPT:
        return hashing.prefix + encode64(salt_characters.encode("ascii"))
    if hashing == imager_settings.SHA256_CRYPT:
        return hashing.prefix + salt_characters
    raise ValueError(f"no setting for {hashing.algorithm}")


def hash_password(password, release_date):
    """The crypt(3) hash of a typed password, as Imager's cryptPassword
    hashes it for an OS list entry's release_date. Invalid for a password
    that is empty once CR and LF are stripped, or that holds a NUL, which
    no login can type."""
    if not isinstance(password, str):
        raise TypeError("the password must be a text")
    phrase = imager_settings.password_to_hash(password)
    if not phrase:
        raise Invalid("the password is empty")
    if "\0" in phrase:
        raise Invalid("the password holds a NUL character")
    hashing = imager_settings.password_hashing(release_date)
    prefix = setting(hashing, salt(hashing))
    hashed = libxcrypt.crypt(phrase, prefix)
    if not hashed.startswith(prefix + "$"):
        raise RuntimeError(f"libxcrypt did not hash with the {hashing.algorithm} setting it was given")
    return hashed
