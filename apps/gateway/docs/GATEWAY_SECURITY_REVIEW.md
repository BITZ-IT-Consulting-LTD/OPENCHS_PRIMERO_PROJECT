# Gateway admin and outbound security review

Reviewed on 11 December 2026 against the configured gateway authentication and transport. The review covers Django admin permissions, proposal and mapping approval, configured Primero and REST destinations, scheduled reference refresh and signed callback transport. Local tests use synthetic records and mock services.

## Changes made

| Finding | Change | Local verification |
| --- | --- | --- |
| A connection could select environment variables intended for another service. | Configured connections accept only credential names approved for the receiving host in `GATEWAY_OUTBOUND_CREDENTIAL_BINDINGS`. REST OAuth binds its account and secret to the token host. Scheduled reference refresh checks its own binding when configured and when fetching. | Verified an assigned binding, rejection of a mismatched host including OAuth, and rejection of an unassigned name in the admin without storing a proposal. Verified scheduled reference binding checks. |
| Switching an existing destination's endpoint could redirect updates for referrals already held there. | Approval refuses a change to the connector type or base URL once a destination has referrals. Create a new destination and route for a new endpoint. | Verified the previously approved endpoint remains in place when a proposal to move an existing referral is refused. |
| Configured Primero installs the pinned transport in place of its client adapter. | The pinned HTTPS transport explicitly requires TLS 1.2 or newer. It retains certificate verification and checked-address connections. | Existing callback and transport tests passed locally. Verify the deployed certificate chain and negotiated TLS against the authorised staging hosts. |

## Existing controls checked

- Connection proposals separate submission from approval. The production policy requires a second user. The admin ignores an approval action from a proposer without approval permission and refuses a POST missing a CSRF token.
- REST schema files are bounded at 128 KiB. Discovery is offline, and request-schema references must stay within the uploaded document and be acyclic. The approval record retains field metadata only. Mapping approval refuses dry runs checked against an older schema.
- Mapping edits require the editor and change permission. Approvers can review and publish without edit access. Workbench uploads preserve the base mapping's protected and never-send fields. Synthetic samples are encrypted and expire.
- Destination, reference and IdP proposals validate the selected authentication. API key and HMAC headers cannot conflict with reserved headers or the configured idempotency header. OAuth tokens stay in memory. Only one resource 401 retry is attempted with a fresh token.
- Client TLS uses paired host-bound environment names for absolute local files. The resource session sends its certificate with server verification enabled. The token request uses the approved issuer without that client certificate.
- Destination and OAuth URLs must use approved HTTPS hosts. The transport checks all resolved addresses and uses a checked address for the connection. Local, private and other non-public addresses require explicit approved networks. The connector sends with redirects disabled and certificate verification enabled.
- API status and referral lookups enforce source ownership. Configured routes require a data-sharing reference, an approver, an enabled destination and an allowed operation type.
- Callback bodies are signed and contain operation status metadata. Send retries reuse the frozen body and event ID. Reference refresh keeps the active mapping and raises a drift alert for missing covered codes.

## Staging evidence still required

- Confirm nginx limits `/admin/` to the operations network or VPN and the backend has no unintended direct ingress. Verify TLS and the Django production settings in the deployed environment.
- Check actual account and group assignments, and exercise approval using separate production-equivalent roles. Verify the token host, destination host, reference host, resolved addresses and mounted CA bundle using authorised synthetic transactions.
- Provision host bindings for existing authenticated configured destinations and scheduled references before upgrade. Confirm the required variables are present without including values in operator evidence.
- Run the live Lesotho and routed staging checks with synthetic cases. Record the activated mapping hash and the Ministry-approved inheritance scenario. Have a second operator rehearse rollback and complete the runbook. See [Gateway integrations runbook](GATEWAY_INTEGRATIONS_RUNBOOK.md#5-verify-and-record-acceptance).
