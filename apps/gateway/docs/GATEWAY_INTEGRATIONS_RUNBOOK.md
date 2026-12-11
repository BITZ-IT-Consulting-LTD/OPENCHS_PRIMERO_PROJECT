# Gateway integrations runbook

Use this runbook to onboard a source system, add a Primero or REST destination, and verify the route in staging. Run commands from `apps/gateway`. For staging or production, use the deployed Compose files `docker-compose.yml` and `docker-compose.prod.yml` together. Examples use synthetic names and placeholder endpoints.

## 1. Prepare the environment and assign access

1. Record the data-sharing approval, source network, destination owner, receiving service and allowed operation types. Agree which fields the destination may receive. For REST, agree on the remote record ID, idempotency header and read-back behavior before enabling writes.
2. Restrict `/admin/` to the operations network or VPN in nginx. Check the gateway backend is private, `DEBUG=False`, and the Primero mock is disabled. Verify the database roles and take an encrypted backup before applying migrations. See [deployment and recovery](SYSTEM_DESIGN.md#16-deployment-design).
3. Have a deployment operator provision dedicated credentials in the environment. Add the destination, reference and OAuth token hosts as applicable to `GATEWAY_DESTINATION_ALLOWED_HOSTS`. If private addresses are required, add only the approved networks to `GATEWAY_DESTINATION_ALLOWED_NETWORKS`.
4. Bind each outbound credential variable to the host that receives it in `GATEWAY_OUTBOUND_CREDENTIAL_BINDINGS`. This is a comma-separated list of `host=ENV_NAME` pairs. For REST OAuth, bind the account and secret to the token host and separately allow-list the API host. Apply the configuration to the backend, worker and scheduler as needed. Existing authenticated configured destinations and scheduled reference connections need bindings before upgrading. Default Lesotho environment settings use their existing credentials.

Give each staff account the minimum permissions for its task. The permissions below are Django codenames in the `primero` app.

| Responsibility | Access |
| --- | --- |
| Operations viewer or operator | The built-in `primero-viewers` and `primero-operators` groups. Provision with `primero_operator`. |
| Mapping editor | `view_mappingdraft`, `add_mappingdraft`, `change_mappingdraft`. Add `view_referenceset` and `add_referenceset` only for staff responsible for reference imports. |
| Mapping approver | `view_mappingdraft`, `approve_mappingdraft`. Use a separate account from the editor in production. |
| Connection proposer | `view_configchange`, `add_configchange`. Grant `view_destination` and `view_route` for inventory access. |
| Connection approver | `view_configchange`, `approve_configchange`. Use a separate account from the proposer in production. |
| Credential operator | Restricted shell access for client-key, callback and scheduled reference configuration commands. The admin shows credential metadata. |

## 2. Create the source and load reference lists

1. For a new routed source, issue the key with the environment and source IP restriction already in place.

   ```bash
   docker compose -f docker-compose.yml -f docker-compose.prod.yml exec -T backend \
     python manage.py primero_client_key create synthetic-source --source-routing --display-name "Synthetic source" \
     --allowed-ip 192.0.2.10
   ```

   Replace the documentation IP with the approved source address. Transfer the one-time key through the team's secret store. Keep the existing credential for legacy Lesotho traffic. Provide the source team with the [inbound API contract](SYSTEM_DESIGN.md#6-interface-design-inbound-api). If signed callbacks are required, use `primero_callback_config enable SOURCE URL` and transfer the signing secret through the same protected channel. A source can also poll `GET /api/primero/v1/operations` and retain its cursor.

2. Import CSV or JSON from **Reference sets → Upload CSV or JSON**, or use `primero_refset upload --source SOURCE --name SET --file PATH`. Supply UTF-8 `code`, `label` and `parent_code` with blank parents at the root. The file must contain vocabulary data only.
3. To schedule categories or locations from OPENCHS, provision a dedicated read-only token and host binding, then run the following with the staging values. Repeat per reference set.

   ```bash
   docker compose -f docker-compose.yml -f docker-compose.prod.yml exec -T backend \
     python manage.py primero_refset configure --source synthetic-source --name categories --root 100 \
     --base-url https://reference.example.org/api --secret-env OPENCHS_CATALOG_TOKEN --refresh-minutes 1440
   ```

   Check the scheduler result and `primero_refset list` after refresh. New versions leave active mappings intact. A `reference_drift` alert means a code covered by an active mapping is missing from the latest fetched tree. Review the source change and approve a new mapping if needed.

## 3. Propose a destination and approve the route

In **Connection proposals**, add a destination proposal. Use an unused `code`, a `name`, the gateway's `environment`, `enabled`, a `connector_type`, and a `connection` object. Capture the proposal ID and the approval evidence.

| Connector | Connection settings |
| --- | --- |
| Primero | `base_url` is the HTTPS API v2 base. Choose the authentication and host-bound environment names from the table below. Agree receiving users and required forms and lookups with the Primero team. |
| REST | Supply `base_url` and `create_path`. Set `reconcile_path` and `update_path` with `{remote_id}` where required. Confirm `id_field`, `response_id_path` and `idempotency_header` with the destination team. Configure `auth_mode` and its bound credential names as agreed. |

For REST, attach the API contract to the destination proposal using **REST schema file** and select its format. The file can be up to 128 KiB. Use a standalone JSON Schema for the create body, an OpenAPI 3 JSON or YAML document for the configured create and update methods and paths, or a synthetic request body to infer optional create fields. OpenAPI must describe an `application/json` body. Upload the relevant contract with local references and explicit top-level fields. Put field constraints in the referenced schema. Provide a simplified request schema if the full contract uses schema composition. Review the extracted field metadata on the proposal before approval.

An authorised approver selects **Approve selected connection proposals**. Production requires a different person. Then propose and approve a route with `source`, `code`, `destination`, `enabled`, `operation_types` and `data_sharing_reference`. Use `create_referral` and add `send_update` only when implemented for that destination. Use a new destination code and route when changing an endpoint that already has referrals. Existing referrals keep their original route for updates.

### Choosing an auth mode

| Connection | Mode and settings |
| --- | --- |
| Primero | Use `basic` or `session` with `username_env` and `secret_env`, `bearer` with `secret_env`, or `idp` with `token_url`, `client_id_env`, `client_secret_env` and optional `scope`. |
| REST | Use `none`, `basic` or `bearer` as agreed. API key takes `secret_env`, `api_key_header` and optional `api_key_prefix`. OAuth takes `token_url`, `username_env` and `secret_env` with optional `oauth_scope`, `oauth_audience` and `oauth_client_auth`. HMAC takes `secret_env` and optional `hmac_header`, `hmac_algorithm`, `hmac_template` and `hmac_timestamp_header`. |
| Source reference | A reference proposal accepts `bearer`, `basic`, `api_key` or `oauth`. Use read-only credentials and the same field names as REST. |
| Client TLS | REST and Primero accept `client_cert_env` and `client_key_env` together. Bind both names to the resource host and set their values to mounted absolute file paths. A configured Primero IdP has its own optional `token_ca_bundle`. Enable `token_client_certificate` only if the issuer needs the client certificate and both names are also bound to the issuer. |

After approval, select **Test connection** in **Destinations** or **Reference connections**. Confirm each name shows **set**. REST uses the configured health path and authenticates with the approved mode. For OAuth, bind the credentials to the issuer host separately from the resource host.

## 4. Prepare and activate the mapping

1. In **Mapping workbench**, choose the route and create a draft. A first Primero draft starts from the default mapping. A first REST draft starts with a REST-only mapping. Use **Read destination options** to inspect the Primero fields or the approved REST contract. REST discovery reads the saved metadata offline.
2. Use synthetic create and update samples for the route's enabled operations. Map fields and select the allowed source reference-tree versions. Resolve unmapped values, verify the parent inheritance and confirm the value rows with the approval reference.
3. Preview each enabled operation. Check required fields, anonymised reporter handling, and the absence of protected and never-send fields. Review the diff, submit the draft, and have the mapping approver activate it. Record the route ID, mapping version and hash.
4. For REST, verify that the previews satisfy the approved required fields, top-level types and enum values. Schema-based previews also flag read-only fields, the reserved generated ID, and undeclared fields on a closed schema. Choose REST enum literals manually. Treat a synthetic sample as a field list and verify its inferred types with the destination team. Repeat the previews after changes to the destination contract.

Intake uses `referral.route_code` or `referral.service_code`. When both are present, use the same route code. Send Update uses the existing referral reference and its route. A supplied update code must match that route. The legacy configuration uses its existing service list and default mapping.

### Adding a non-helpline source

1. Create a routed client key and an approved destination. Approve the route with `envelope_profile:
   {"name": "generic"}`. Use `referral.source_record_id` and `referral.route_code`. Include
   `case.source_case_id` if the source has a separate case ID. The older ID field names still work.
   Add approved identifier and required-field rules when the source contract calls for them.
2. For a JSON vocabulary, submit a reference proposal with `reference_format: "json_tree"`,
   `root: ""` for a flat list, and the source's approved read-only credential name. For a synthetic
   API returning a list in `data.items`, use the following shape for `fetch_config`.

   ```json
   {"path": "/vocabulary", "items": "data.items", "code": "key", "label": "title", "parent": "parent", "next_link": "next", "page_cap": 10}
   ```

   For a child endpoint use `children_path` with `{parent}`. A blank `parent` derives parent
   codes from that traversal. With `page_parameter`, the sequence starts at 1 and ends on an empty
   page. Choose one pagination method. Test the approved reference connection, refresh it, and
   pin the resulting version in the route's mapping.
3. Use [the generic synthetic envelope and sample command](examples/README.md) to preview the
   mapping. Require consent and record the approved vital-interests policy on the route. A
   non-Primero route can opt out of collecting consent only under its approved data-sharing
   agreement. The gateway still guards against delivering withdrawn consent.

## 5. Verify and record acceptance

### Local preflight

Run from `apps/gateway` in a test environment configured for the mock. The wire tests compare raw methods, paths, query strings and bodies for a standard or emergency referral, two updates, and lost-response reconciliation.

```bash
ruff check .
ruff format --check .
python manage.py makemigrations --check --dry-run
pytest -q primero/tests/test_connector_wire.py primero/tests/test_source_routing.py \
  primero/tests/test_outbound_policy.py primero/tests/test_reference_sets.py primero/tests/test_rest_schema.py
pytest -q
```

### Staging acceptance

Use authorised integration accounts and synthetic records agreed with the staging owners. Capture environment, date, build revision, source and route, mapping hash, operation and event IDs, and pass or fail. Keep keys, client payloads and destination response bodies out of evidence.

| Check | Pass condition |
| --- | --- |
| Deployment and admin access | Apply pending migrations and verify gateway readiness, worker and scheduler. Run `primero_check --audit`. Confirm TLS, nginx allow-lists, and expected access from operations and denied networks. Check approved real DNS addresses and mounted CA bundle paths from the running containers. |
| Roles and secrets | Proposer cannot approve without permission. Production approval requires another person. Staff without the mapping permissions cannot edit or approve. Confirm required host bindings and credential presence without showing values. |
| Default Lesotho route | Run `primero_check --all` with the authorised default Lesotho connection. Validate and submit one synthetic referral, poll delivery and confirm the receiving case and referral. Send a supplementary note and a correction, read back both, and confirm no duplicate. Check signed callbacks or the status feed as configured. |
| Routed traffic | Repeat with the second source and its own Primero route, then the representative REST route if in rollout. Verify the selected destination, mapped fields and status destination. Confirm the sources can reuse an idempotency key independently and cannot see each other's records. |
| REST schema | Upload and approve the destination team's actual contract. Discover the fields and compare the create and enabled update previews with the received requests. Confirm the generated ID field, required fields and enum values. Repeat the previews after a contract change. |
| Category inheritance | With the Ministry-approved table, verify the synthetic Child sacrifice category resolves to the approved Abuse parent mapping and records the expected concern. Verify absent and unmapped cases return the expected validation issues. |
| Scheduled refresh | Verify a refresh with the read-only staging credential. In a controlled fixture, verify removed mapped codes raise drift and the live mapping stays pinned until an approval. |
| Recovery | Rehearse route mapping rollback in staging, verify the previous hash on new intake and the original accepted hash on queued operations. Have an operator who did not write the runbook perform this check. |

The status feed and callbacks identify the destination on routed operations. They report gateway delivery state. The optional Primero case progress poll is off by default. REST progress is also off until approved for the
destination. Set `status_path` with `{remote_id}`, `status_json_path` and a `status_map`
from the partner's strings to the gateway's business statuses. An unknown value appears as
`unmapped` and raises an alert. A scoped configuration alert holds just the affected connection
or route. Missing connection credentials are startup warnings.

The [gateway security review](GATEWAY_SECURITY_REVIEW.md) lists the code-level checks and the staging controls to verify.

## 6. Pause or roll back

- For a mapping error, use **Mapping history and rollback** in the route draft, or `primero_mapping rollback --route ID --to HASH --by OPERATOR`. New intake uses the restored mapping. Queued operations retain their accepted snapshot. Review held operations before deciding whether to cancel and resubmit or reconcile.
- To pause one route, propose and approve `enabled: false`. New intake and worker claims stop for the route. Allow for an already in-flight request to settle. Reconcile any ambiguous write against the same destination and record the result before retrying.
- For a reference issue, use `primero_refset disable --source SOURCE --name SET`. Review drift and correct the mapping through approval. For a credential incident, rotate it through the platform secret store or use the appropriate client-key or callback command.
- For a database recovery, use the documented restore drill and inspect pending and uncertain operations before restarting delivery. See [backup, restore and recovery](SYSTEM_DESIGN.md#166-backup-restore-recovery-objectives-escrow-and-availability).
