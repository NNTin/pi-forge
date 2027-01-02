"""imager_password: Imager's cryptPassword for the control page
(pi-forge#118), checked with libxcrypt and the reference test's checks."""
import unittest
import unittest.mock

import imager_password
import imager_reference
import imager_settings
import libxcrypt

PASSWORD = "made-up-SECRET-pässword"


class HashPasswordTest(unittest.TestCase):
    def check(self, release_date, yescrypt, password=PASSWORD):
        hashed = imager_password.hash_password(password, release_date)
        self.assertEqual(imager_reference.hash_problems(imager_reference.Hash("page", password, release_date),
                                                        {"hash": hashed, "yescrypt": yescrypt}), [])
        self.assertEqual(libxcrypt.crypt(imager_settings.password_to_hash(password), hashed), hashed)
        self.assertNotEqual(libxcrypt.crypt("another", hashed), hashed)
        return hashed

    def test_yescrypt_from_2023_on(self):
        for release_date in ("2023-01-01", "2026-12-30"):
            with self.subTest(release_date=release_date):
                self.assertTrue(self.check(release_date, True).startswith("$y$jB5$"))

    def test_sha256_crypt_before_and_without_a_valid_date(self):
        for release_date in ("2022-12-31", "", "2023-13-01", "2023-1-1"):
            with self.subTest(release_date=release_date):
                self.assertRegex(self.check(release_date, False), r"^\$5\$[./0-9A-Za-z]{10}\$[./0-9A-Za-z]{43}$")

    def test_cr_and_lf_are_stripped(self):
        hashed = self.check("2026-12-30", True, PASSWORD + "\r\n")
        self.assertNotEqual(libxcrypt.crypt(PASSWORD + "\r\n", hashed), hashed)

    def test_the_salt_comes_from_the_system_csprng(self):
        with unittest.mock.patch.object(imager_password.secrets, "choice", side_effect=lambda seq: seq[5]) as choice:
            hashed = imager_password.hash_password(PASSWORD, "2020-01-01")
        self.assertEqual(choice.call_count, 10)
        self.assertTrue(hashed.startswith("$5$" + imager_settings.SALT_ALPHABET[5] * 10 + "$"))
        self.assertEqual(len({imager_password.hash_password(PASSWORD, "2026-12-30") for _ in range(3)}), 3)

    def test_the_yescrypt_setting_is_imager_s(self):
        salt = "./0123456789ABCD"
        setting = imager_password.setting(imager_settings.YESCRYPT, salt)
        self.assertEqual(len(setting), len("$y$jB5$") + 22)
        self.assertEqual(imager_reference.yescrypt_salt(setting[len("$y$jB5$"):]), salt.encode())
        self.assertEqual(imager_password.setting(imager_settings.SHA256_CRYPT, "0123456789"), "$5$0123456789")
        for hashing, bad in ((imager_settings.YESCRYPT, "a" * 15), (imager_settings.SHA256_CRYPT, "a!" * 5)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                imager_password.setting(hashing, bad)

    def test_a_password_no_login_can_type_is_refused_without_naming_it(self):
        for password, problem in (("", "empty"), ("\r\n", "empty"), ("SECRET\0x", "NUL")):
            with self.subTest(problem=problem):
                with self.assertRaises(imager_password.Invalid) as caught:
                    imager_password.hash_password(password, "2026-12-30")
                self.assertIn(problem, str(caught.exception))
                self.assertNotIn("SECRET", str(caught.exception))


class LoadTest(unittest.TestCase):
    def test_libxcrypt_is_loaded_by_its_soname_without_find_library(self):
        # musl, as in the control image: find_library finds nothing.
        libxcrypt._library.cache_clear()
        self.addCleanup(libxcrypt._library.cache_clear)
        with unittest.mock.patch.object(libxcrypt.ctypes.util, "find_library", return_value=None):
            self.assertTrue(libxcrypt.crypt("x", "$5$0123456789").startswith("$5$0123456789$"))

    def test_without_libxcrypt(self):
        libxcrypt._library.cache_clear()
        self.addCleanup(libxcrypt._library.cache_clear)
        with unittest.mock.patch.object(libxcrypt, "SONAMES", ("libcrypt-missing.so.9",)), \
                unittest.mock.patch.object(libxcrypt.ctypes.util, "find_library", return_value=None), \
                self.assertRaises(libxcrypt.Unavailable):
            libxcrypt.crypt("x", "$5$0123456789")


if __name__ == "__main__":
    unittest.main()
