"""Metadata-only, tamper-evident audit trail (#43; System Design Document, section 8.9).

Import from the submodules: `writer.record`, `verify.verify_chain`, `redaction.RedactingFilter`.
This package must not import models at import time: logging loads the redaction filter early.
"""
