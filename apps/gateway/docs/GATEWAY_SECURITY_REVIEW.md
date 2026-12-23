# Gateway admin and outbound security controls

This document describes the security controls of the gateway's Django admin, approvals, outbound connections and
source isolation. It covers Primero and REST destinations, scheduled reference refresh and signed callback
transport. Local tests use synthetic records and mock services.

## Outbound credentials and endpoints

- Configured connections accept only credential names approved for the receiving host in
  `GATEWAY_OUTBOUND_CREDENTIAL_BINDINGS`. REST OAuth binds its account and secret to the token host. Scheduled
  reference refresh checks its own binding when configured and when fetching.
- Approval refuses a change to the connector type or base URL once a destination has referrals. A new endpoint
  needs a new destination and route, so updates for existing referrals keep their original endpoint.
- Destination and OAuth URLs must use approved HTTPS hosts. The transport checks all resolved addresses and
  connects to a checked address. Local, private and other non-public addresses require explicit approved networks.
  Requests are sent with redirects disabled and certificate verification enabled.
- The pinned HTTPS transport requires TLS 1.2 or newer. Its TLS context starts with no trusted authorities: it
  trusts the configured CA bundle when one is set, otherwise the bundled public authorities. A private CA bundle
  therefore replaces public trust rather than adding to it.
- Client TLS uses paired host-bound environment names for absolute local files. The approved issuer uses the system
  trust store or its dedicated CA bundle, and receives a Primero client certificate only with explicit opt-in and an
  issuer binding for both environment names.
- Both Primero IdP paths refuse redirects and cap the token response. OAuth tokens stay in memory, and one resource
  401 retry is attempted with a fresh token.

## Admin and approvals

- Connection proposals separate submission from approval. Production requires a second user. The admin ignores an
  approval action from a proposer without approval permission and refuses a POST without a CSRF token.
- A route or reference proposal that omits its envelope profile, reference format or fetch settings keeps the
  approved values. It never resets them to defaults.
- Destination, reference and IdP proposals validate the selected authentication. API key and HMAC headers cannot
  conflict with reserved headers or the configured idempotency header.
- REST schema files are bounded at 128 KiB. Discovery is offline. Request-schema references must stay within the
  uploaded document and be acyclic. A malformed document, including an integer beyond Python's digit limit, is
  refused with a validation message. The approval record keeps field metadata only. Mapping approval refuses dry
  runs checked against an older schema.
- Mapping edits require the editor and change permission. Approvers can review and publish without edit access.
  Workbench uploads keep the base mapping's protected and never-send fields. Synthetic samples are encrypted and
  expire; the maintenance purge removes expired rows.

## Source and destination isolation

- Entry-point checks treat a missing destination or reference credential as a warning that names the connection.
  Runtime checks raise a scoped alert and hold only the affected connection. Other routes keep running.
- API status and referral lookups enforce source ownership. Routes require a data-sharing reference, an approver,
  an enabled destination and an allowed operation type.
- Approved route profiles define required fields, identifier rules and safeguarding. The gateway checks consent
  before handing off to either connector and rechecks before a worker sends a write. A resend of an accepted request
  replays its stored result even if the route profile changed since.
- Reference next links stay on the approved origin and path. A reference version is created only from a bounded,
  successful read, and one refresh has a 300-second wall-clock budget. Updates to reference inputs do not change an
  already activated mapping.
- A lookup table resolves through its pinned source tree only when `inherit` is on. Every table tries the source
  levels from most to least specific and uses the explicit `"*"` row only after every level fails.
- REST progress maps one selected value to a known gateway status. Unmapped values raise one alert per destination
  without storing the partner value. The status feed, callbacks and audit records contain the mapped status only.
- Callback bodies are signed and contain operation status metadata. Retries reuse the frozen body and event ID.
- Sample previews show values only for files Git confirms are ignored under the gateway's `data/` directory. Mock
  delivery uses in-process transports. Real credentials and partner responses are absent from preview output.

## Known limits

- Credential bindings and the destination host allow-list match on host name. The port is not part of the match,
  so bind credentials only to hosts that serve a single service.
- A non-Primero route approved with `consent: "not_applicable"` accepts referrals without a consent decision.
  Approve that only under a data-sharing agreement that allows it.
- The REST request schema is checked in workbench dry runs, not at intake or send. After a destination contract
  changes, re-run the dry runs and re-approve the mapping. JSON Schema and sample uploads describe the create body
  only.
- A workbench mapping rollback restores an earlier approved snapshot for the route and needs the approve permission.
  It does not need a second person.
- Circuit and outage alerts are evaluated per destination for delivery, but the queue-stalled rule reads the legacy
  destination's circuit state.
- REST write timeouts and 502 to 504 responses do not count towards opening the circuit. They go to reconciliation
  or Needs Action.

See the [Gateway integrations runbook](GATEWAY_INTEGRATIONS_RUNBOOK.md) for environment checks and acceptance
evidence.
