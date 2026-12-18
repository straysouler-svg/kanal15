# -*- coding: utf-8 -*-
"""Тесты фикса 16.12 (Волна 1, v1.46): нативные краши 0x80000003 в savegame.aes_cbc_decrypt
(отчёты 14.12: 39b352, 323159, c324ab) из-за вызовов bcrypt.dll без argtypes/restype.

1. Сигнатуры всех 6 функций bcrypt.dll заданы явно (NTSTATUS = c_long), хендл WinDLL кэшируется.
2. aes_cbc_decrypt на стандартном векторе NIST SP 800-38A (F.2.5, AES-256-CBC, 4 блока).
3. Цикл 200 вызовов aes_cbc_decrypt + gc.collect() — без падений.
4. decrypt(): синтетический блок ScsC (zlib + AES-256-CBC через BCryptEncrypt) и raw без ScsC.

  py -3 -m pyflakes cb-radio/tools/savegame.py cb-radio/test_savegame_bcrypt.py
  build/venv/Scripts/python.exe -X utf8 -m unittest cb-radio/test_savegame_bcrypt.py
"""
import ctypes
import gc
import importlib.util
import struct
import sys
import unittest
import zlib
from ctypes import wintypes
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load_savegame():
    spec = importlib.util.spec_from_file_location("savegame", HERE / "tools" / "savegame.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


savegame = _load_savegame()

# NIST SP 800-38A, F.2.5 CBC-AES256.Encrypt
NIST_KEY = bytes.fromhex("603deb1015ca71be2b73aef0857d77811f352c073b6108d72d9810a30914dff4")
NIST_IV = bytes.fromhex("000102030405060708090a0b0c0d0e0f")
NIST_PLAIN = bytes.fromhex(
    "6bc1bee22e409f96e93d7e117393172a"
    "ae2d8a571e03ac9c9eb76fac45af8e51"
    "30c81c46a35ce411e5fbc1191a0a52ef"
    "f69f2445df4f9b17ad2b417be66c3710"
)
NIST_CIPHER = bytes.fromhex(
    "f58c4c04d6e5f1ba779eabfb5f7bfbd6"
    "9cfc4e967edb808d679f777bc6702c7d"
    "39f23369a9d9bacfa530e26304231461"
    "b2eb05e2c39be9fcda6c19078c6a9d1b"
)


def _aes256_cbc_encrypt(key, iv, data):
    """Шифрование через BCryptEncrypt на настроенном savegame._bcrypt() (без паддинга)."""
    assert len(data) % 16 == 0
    bc = savegame._bcrypt()
    vp, u32 = ctypes.c_void_p, wintypes.ULONG
    enc = bc.BCryptEncrypt
    enc.argtypes = [vp, vp, u32, vp, vp, u32, vp, u32, ctypes.POINTER(u32), u32]
    enc.restype = ctypes.c_long
    alg, hkey = vp(), vp()
    mode = ctypes.create_unicode_buffer("ChainingModeCBC")
    assert bc.BCryptOpenAlgorithmProvider(ctypes.byref(alg), "AES", None, 0) == 0
    try:
        assert bc.BCryptSetProperty(alg, "ChainingMode", mode, (len("ChainingModeCBC") + 1) * 2, 0) == 0
        assert bc.BCryptGenerateSymmetricKey(alg, ctypes.byref(hkey), None, 0, key, len(key), 0) == 0
        try:
            out = ctypes.create_string_buffer(len(data))
            n = u32()
            st = enc(hkey, data, len(data), None, iv, len(iv), out, len(data), ctypes.byref(n), 0)
            assert st == 0, f"BCryptEncrypt {st:#x}"
            return out.raw[:n.value]
        finally:
            bc.BCryptDestroyKey(hkey)
    finally:
        bc.BCryptCloseAlgorithmProvider(alg, 0)


@unittest.skipIf(sys.platform != "win32", "bcrypt.dll доступен только в Windows")
class SavegameBcryptTest(unittest.TestCase):
    def test_bcrypt_lazy_singleton_and_signatures(self):
        savegame._BCRYPT = None
        bc1 = savegame._bcrypt()
        bc2 = savegame._bcrypt()
        self.assertIs(bc1, bc2)
        self.assertIs(savegame._BCRYPT, bc1)
        vp, u32, wstr = ctypes.c_void_p, wintypes.ULONG, wintypes.LPCWSTR
        expected = {
            "BCryptOpenAlgorithmProvider": [ctypes.POINTER(vp), wstr, wstr, u32],
            "BCryptSetProperty": [vp, wstr, vp, u32, u32],
            "BCryptGenerateSymmetricKey": [vp, ctypes.POINTER(vp), vp, u32, vp, u32, u32],
            "BCryptDecrypt": [vp, vp, u32, vp, vp, u32, vp, u32, ctypes.POINTER(u32), u32],
            "BCryptDestroyKey": [vp],
            "BCryptCloseAlgorithmProvider": [vp, u32],
        }
        for name, argtypes in expected.items():
            fn = getattr(bc1, name)
            self.assertEqual(fn.argtypes, argtypes, name)
            self.assertEqual(fn.restype, ctypes.c_long, name)

    def test_nist_aes256_cbc_vector(self):
        self.assertEqual(savegame.aes_cbc_decrypt(NIST_KEY, NIST_IV, NIST_CIPHER), NIST_PLAIN)

    def test_repeated_decrypt_with_gc(self):
        bc = savegame._bcrypt()
        for i in range(200):
            key = NIST_KEY if i % 2 == 0 else savegame.KEY
            plain = savegame.aes_cbc_decrypt(key, NIST_IV, NIST_CIPHER)
            self.assertEqual(len(plain), 64)
            if i % 10 == 0:
                gc.collect()
        gc.collect()
        self.assertIs(savegame._bcrypt(), bc)

    def test_decrypt_scsc_and_raw(self):
        raw = b"BSII\x04\x00\x00\x00" + b"\x00" * 13   # без ScsC — возвращается как есть
        self.assertEqual(savegame.decrypt(raw), raw)

        plain = b"BSII\x04\x00\x00\x00synthetic driver_ai payload"
        comp = zlib.compress(plain)
        comp += b"\x00" * (-len(comp) % 16)             # ScsC дополняет zlib нулями до кратности 16
        iv = bytes(range(16))
        blob = (b"ScsC" + b"\x00" * 32 + iv + struct.pack("<I", len(plain))
                + _aes256_cbc_encrypt(savegame.KEY, iv, comp))
        self.assertEqual(savegame.decrypt(blob), plain)


if __name__ == "__main__":
    unittest.main()
