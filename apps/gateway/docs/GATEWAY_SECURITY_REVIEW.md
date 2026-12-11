# Gateway admin and outbound security review

Reviewed on 11 December 2026 against the gateway authentication, transport and source-scoped configuration. The review covers Django admin permissions, proposal and mapping approval, configured Primero and REST destinations, scheduled reference refresh and signed callback transport. Local tests use synthetic records and mock services.

## Changes made

| Finding | Change | Local verification |
| --- | --- | --- |
| A connection could select environment variables intended for another service. | Configured connections accept only credential names approved for the receiving host in `GATEWAY_OUTBOUND_CREDENTIAL_BINDINGS`. REST OAuth binds its account and secret to the token host. Scheduled reference refresh checks its own binding when configured and when fetching. | Verified an assigned binding, rejection of a mismatched host including OAuth, and rejection of an unassigned name in the admin without storing a proposal. Verified scheduled reference binding checks. |
| Switching an existing destination's endpoint could redirect updates for referrals already held there. | Approval refuses a change to the connector type or base URL once a destination has referrals. Create a new destination and route for a new endpoint. | Verified the previously approved endpoint remains in place when a proposal to move an existing referral is refused. |
| Configured Primero installs the pinned transport in place of its client adapter. | The pinned HTTPS transport explicitly requires TLS 1.2 or newer. It retains certificate verification and checked-address connections. | The callback and transport tests exercise pinned transport setup and certificate verification. |

## Existing controls checked

- Connection proposals separate submission from approval. The production policy requires a second user. The admin ignores an approval action from a proposer without approval permission and refuses a POST missing a CSRF token.
- REST schema files are bounded at 128 KiB. Discovery is offline, and request-schema references must stay within the uploaded document and be acyclic. The approval record retains field metadata only. Mapping approval refuses dry runs checked against an older schema.
- Mapping edits require the editor and change permission. Approvers can review and publish without edit access. Workbench uploads preserve the base mapping's protected and never-send fields. Synthetic samples are encrypted and expire.
- Destination, reference and IdP proposals validate the selected authentication. API key and HMAC headers cannot conflict with reserved headers or the configured idempotency header. OAuth tokens stay in memory. Only one resource 401 retry is attempted with a fresh token.
- Client TLS uses paired host-bound environment names for absolute local files. The resource session sends its certificate with server verification enabled. The approved issuer uses the system trust store or its dedicated CA bundle. It receives a Primero client certificate
only with explicit opt-in and an issuer binding for both environment names.
- Destination and OAuth URLs must use approved HTTPS hosts. The transport checks all resolved addresses and uses a checked address for the connection. Local, private and other non-public addresses require explicit approved networks. The connector sends with redirects disabled and certificate verification enabled.
- API status and referral lookups enforce source ownership. Configured routes require a data-sharing reference, an approver, an enabled destination and an allowed operation type.
- Callback bodies are signed and contain operation status metadata. Send retries reuse the frozen body and event ID. Reference refresh keeps the active mapping and raises a drift alert for missing covered codes.

## Source and destination isolation

- Entry-point checks treat missing destination and reference credentials as warnings. Runtime connection checks
  raise scoped alerts and hold the affected connection. Approved route profiles define required fields,
  identifier rules and safeguarding. The gateway checks consent before handing off to either connector and
  rechecks before a worker sends a write.
- Both Primero IdP paths refuse redirects and cap the token response. Reference next links stay on the approved
  origin and path, and reference versions are created only from a bounded successful read. Updates to reference
  inputs do not change an already activated mapping.
- REST progress maps a single selected value to a known gateway status. For unmapped values, its alert identifies
  the referral without storing the partner value. The status feed, callback and audit record contain the mapped
  status only.
- Sample previews show values only for files Git confirms are ignored under the gateway's `data/` directory.
  Mock delivery uses in-process transports. Real credentials and partner responses are absent from preview output.

See the [Gateway integrations runbook](GATEWAY_INTEGRATIONS_RUNBOOK.md) for environment checks and acceptance evidence.
