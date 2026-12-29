#!/usr/bin/env python3
"""Fingerprint a secret without showing it (System Design Document, section 16.6). Standard library only.

A custodian runs this on the escrowed copy and compares the output with `manage.py primero_keys
fingerprint` of the running gateway. The secret is read from standard input (not from an argument, so
it stays out of the shell history and the process list) and is never printed.

    printf '%s' "$SECRET" | scripts/key_fingerprint.py fernet      # one payload key (the part after "<id>:")
    printf '%s' "$NS"     | scripts/key_fingerprint.py namespace   # PRIMERO_UUID_NAMESPACE
"""

import hashlib
import sys
import uuid

LABEL = b"openchs-gateway-fingerprint-v1:"


def fingerprint(secret: str) -> str:
    return hashlib.sha256(LABEL + secret.strip().encode()).hexdigest()[:16]


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[1] not in ("fernet", "namespace"):
        print(__doc__, file=sys.stderr)
        return 2
    secret = sys.stdin.read().strip()
    if argv[1] == "namespace":
        try:
            secret = str(uuid.UUID(secret))
        except ValueError:
            print("not a UUID", file=sys.stderr)
            return 1
    print(fingerprint(secret))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
