"""Windows DPAPI encryption/decryption for .env secrets (current Windows user only)."""

from __future__ import annotations

import argparse
import base64
import ctypes
from ctypes import wintypes
from pathlib import Path
import sys


class DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_byte)),
    ]


def _get_win32_apis():
    if sys.platform != "win32":
        raise RuntimeError("Windows DPAPI is only supported on Windows.")
    return ctypes.windll.crypt32, ctypes.windll.kernel32


def dpapi_encrypt(plaintext: bytes) -> bytes:
    """Encrypt bytes using Windows DPAPI (scoped to the current Windows user)."""
    if not plaintext:
        return b""
    crypt32, kernel32 = _get_win32_apis()
    buf = ctypes.create_string_buffer(plaintext, len(plaintext))
    in_blob = DATA_BLOB(len(plaintext), ctypes.cast(buf, ctypes.POINTER(ctypes.c_byte)))
    out_blob = DATA_BLOB()
    if not crypt32.CryptProtectData(
        ctypes.byref(in_blob),
        "SnackifyEnv",
        None,
        None,
        None,
        0,
        ctypes.byref(out_blob),
    ):
        raise ctypes.WinError()
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def dpapi_decrypt(ciphertext: bytes) -> bytes:
    """Decrypt bytes using Windows DPAPI (only succeeds for the same Windows user)."""
    if not ciphertext:
        return b""
    crypt32, kernel32 = _get_win32_apis()
    buf = ctypes.create_string_buffer(ciphertext, len(ciphertext))
    in_blob = DATA_BLOB(len(ciphertext), ctypes.cast(buf, ctypes.POINTER(ctypes.c_byte)))
    out_blob = DATA_BLOB()
    if not crypt32.CryptUnprotectData(
        ctypes.byref(in_blob),
        None,
        None,
        None,
        None,
        0,
        ctypes.byref(out_blob),
    ):
        raise ctypes.WinError()
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def encrypt_env_file(env_path: Path, enc_path: Path, delete_plain: bool = False) -> None:
    raw = env_path.read_bytes()
    encrypted = dpapi_encrypt(raw)
    enc_path.write_text(base64.b64encode(encrypted).decode("ascii"), encoding="ascii")
    if delete_plain:
        env_path.unlink()


def decrypt_env_to_text(enc_path: Path) -> str:
    raw_b64 = enc_path.read_text(encoding="ascii").strip()
    return dpapi_decrypt(base64.b64decode(raw_b64)).decode("utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Encrypt .env into .env.enc using Windows DPAPI (user-scoped)."
    )
    parser.add_argument(
        "--encrypt",
        action="store_true",
        help="Encrypt .env into .env.enc",
    )
    parser.add_argument(
        "--delete-plain",
        action="store_true",
        help="Delete plaintext .env after encrypting to .env.enc",
    )
    parser.add_argument(
        "--decrypt-to-env",
        action="store_true",
        help="Decrypt .env.enc to .env temporarily for editing",
    )
    args = parser.parse_args(argv)

    root = Path(".").resolve()
    env_path = root / ".env"
    enc_path = root / ".env.enc"

    if args.encrypt:
        if not env_path.exists():
            print("Error: .env not found.", file=sys.stderr)
            return 1
        encrypt_env_file(env_path, enc_path, delete_plain=args.delete_plain)
        print(
            f"Encrypted .env -> {enc_path.name}"
            + (" (plaintext .env deleted)" if args.delete_plain else "")
        )
        return 0

    if args.decrypt_to_env:
        if not enc_path.exists():
            print("Error: .env.enc not found.", file=sys.stderr)
            return 1
        env_path.write_text(decrypt_env_to_text(enc_path), encoding="utf-8")
        print(f"Decrypted {enc_path.name} -> {env_path.name} for editing.")
        return 0

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
