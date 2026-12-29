"""Optional signed status callback to OPENCHS (System Design Document, section 6.4).

`signing` builds and verifies Standard Webhooks signatures, `client_secrets` keeps each client's signing
secret encrypted, `transport` is the SSRF-safe HTTP sender and `sender` runs the outbox.
"""
