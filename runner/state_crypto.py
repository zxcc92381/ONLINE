#!/usr/bin/env python3
"""Authenticated encryption for Playwright storage-state files."""
import argparse
import base64
import os
from pathlib import Path
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

ROOT = Path(".")
MAGIC = b"LEME1"

def get_key() -> bytes:
    raw = os.environ.get("STATE_ENC_KEY", "").strip()
    if not raw:
        raise RuntimeError("STATE_ENC_KEY is missing.")
    try:
        key = base64.b64decode(raw, validate=True)
    except Exception as exc:
        raise RuntimeError("STATE_ENC_KEY must be base64-encoded 32-byte data.") from exc
    if len(key) != 32:
        raise RuntimeError("STATE_ENC_KEY must decode to exactly 32 bytes.")
    return key

def encrypt(path: Path, key: bytes) -> None:
    plain = path.read_bytes()
    nonce = os.urandom(12)
    encrypted = MAGIC + nonce + AESGCM(key).encrypt(nonce, plain, MAGIC)
    target = path.with_suffix(".enc")
    temp = target.with_suffix(".enc.tmp")
    temp.write_bytes(encrypted)
    os.replace(temp, target)
    path.unlink()

def decrypt(path: Path, key: bytes) -> None:
    raw = path.read_bytes()
    if not raw.startswith(MAGIC) or len(raw) < len(MAGIC) + 12 + 16:
        raise RuntimeError(f"{path.name} is not a supported authenticated state file.")
    nonce = raw[len(MAGIC):len(MAGIC)+12]
    plain = AESGCM(key).decrypt(nonce, raw[len(MAGIC)+12:], MAGIC)
    target = path.with_suffix(".json")
    temp = target.with_suffix(".json.tmp")
    temp.write_bytes(plain)
    os.replace(temp, target)

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("encrypt", "decrypt"))
    args = parser.parse_args()
    key = get_key()
    if args.action == "decrypt":
        files = sorted(ROOT.glob("state_*.enc"))
        for item in files:
            decrypt(item, key)
        print(f"Decrypted {len(files)} session state file(s).")
    else:
        files = sorted(ROOT.glob("state_*.json"))
        for item in files:
            encrypt(item, key)
        print(f"Encrypted {len(files)} session state file(s).")

if __name__ == "__main__":
    main()
