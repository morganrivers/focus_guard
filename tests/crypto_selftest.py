#!/usr/bin/env python3
"""Offline crypto-pipeline self-test for focus_guard.

Verifies that the tlock-js encrypt/decrypt pipeline used by focus_sudo_lock to
seal the offline-unlock passcode is functional on this machine, without making
any network calls. Uses a checked-in beacon fixture (one published drand
quicknet round + chain pubkey).

Steps:
  1. Read pubkey + sample beacon from fixture, sanity-check randomness == sha256(sig).
  2. Encrypt a random N-byte plaintext for the fixture's round via tlock_encrypt.js.
  3. Decrypt via tests/tlock_decrypt.js using the fixture's beacon signature.
  4. Assert plaintext matches.

Exit 0 = all steps pass.
"""
import argparse
import hashlib
import json
import os
import secrets
import subprocess
import sys

EXPECTED_PUBKEY = "83cf0f2896adee7eb8b5f01fcad3912212c437e0073e911fb90022d3e760183c8c4b450b6a0a6c3ac6a5776a2d1064510d1fec758c921cc22b0e17e63aaf4bcb5ed66304de9cf809bd274ca73bab4af5a6e9c76a4bc09e76eae8991ef5ece45a"

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def fail(msg: str, code: int = 1) -> None:
    print(f"FAIL: {msg}", file=sys.stderr)
    sys.exit(code)


def find_encrypt_script() -> str:
    candidates = [
        os.path.join(REPO_ROOT, "tlock_encrypt.js"),
        "/usr/local/lib/focus_guard/tlock_encrypt.js",
    ]
    for p in candidates:
        if os.path.isfile(p):
            return p
    fail("cannot find tlock_encrypt.js (looked in repo root and /usr/local/lib/focus_guard/)")
    return ""


def find_decrypt_script() -> str:
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tlock_decrypt.js")
    if not os.path.isfile(p):
        fail(f"cannot find {p}")
    return p


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--fixture", required=True, help="Path to quicknet_round_TEST.json")
    args = ap.parse_args()

    if not os.path.isfile(args.fixture):
        fail(f"fixture not found: {args.fixture}")

    with open(args.fixture) as f:
        fix = json.load(f)
    info = fix["info"]
    beacon = fix["beacon"]

    pubkey_hex = info["public_key"]
    round_num = beacon["round"]
    sig_hex = beacon["signature"]
    rand_hex = beacon["randomness"]

    if pubkey_hex != EXPECTED_PUBKEY:
        fail(
            "fixture pubkey does not match EXPECTED_PUBKEY pinned in this script. "
            "Either the fixture is stale or the chain rotated keys."
        )

    if hashlib.sha256(bytes.fromhex(sig_hex)).hexdigest() != rand_hex:
        fail("fixture beacon: randomness != sha256(signature) — fixture is corrupt.")
    print("[1/3] fixture pubkey + randomness consistent")

    encrypt_js = find_encrypt_script()
    decrypt_js = find_decrypt_script()

    msg_bytes = secrets.token_bytes(4)
    msg_hex = msg_bytes.hex()
    res = subprocess.run(
        ["node", encrypt_js, str(round_num), pubkey_hex, msg_hex],
        capture_output=True, text=True,
    )
    if res.returncode != 0:
        fail(f"encrypt failed: {res.stderr.strip()}")
    ct_hex = res.stdout.strip()
    if not ct_hex or any(c not in "0123456789abcdefABCDEF" for c in ct_hex):
        fail(f"encrypt produced non-hex output: {ct_hex!r}")
    print(f"[2/3] encrypt ok ({len(ct_hex)//2} bytes ciphertext)")

    res = subprocess.run(
        ["node", decrypt_js, sig_hex, ct_hex, str(len(msg_bytes))],
        capture_output=True, text=True,
    )
    if res.returncode != 0:
        fail(f"decrypt failed: {res.stderr.strip()}")
    decrypted_hex = res.stdout.strip()
    if decrypted_hex.lower() != msg_hex.lower():
        fail(f"round-trip mismatch: encrypted {msg_hex!r}, decrypted {decrypted_hex!r}")
    print("[3/3] decrypt round-trip ok")

    print("PASS: crypto pipeline self-test succeeded")


if __name__ == "__main__":
    main()
