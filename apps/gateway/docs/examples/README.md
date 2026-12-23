# Gateway sample files

The JSON files here use synthetic records. `create_referral.json` uses the existing
OPENCHS envelope. `generic_create.json` uses a generic envelope for a route named
`training-intake`. `record_consent.json` and `send_update.json` are synthetic bodies for
Record Consent and Send Update ([API guide](../API_GUIDE.md) §8 and §6). Match the file's route code to the selected route and use the
route's field and consent requirements. Wrap a source export in that Create Referral
envelope before testing it. A raw Primero case export is the source for the sample
`case` object.

Run the preview from `apps/gateway` in a local checkout with **Git available** and
an active route mapping. To use a workbench mapping draft, add `--draft ID`. Supply
`--source NAME` if different sources use the same route code.

```sh
python manage.py primero_sample --route training-intake --file docs/examples/generic_create.json
python manage.py primero_sample --route training-intake --file data/local-sample.json --deliver-to-mock
python manage.py primero_sample --route training-intake --file data/local-sample.json --allow-real-dry-run
```

Store real sample files under the checkout's ignored `apps/gateway/data/` directory.
The command displays mapped values and issue values only when the resolved path is
under that directory and Git confirms the file is ignored. The output is for a
private terminal. Other files return field paths and issue codes. The preview
prints the outbound request bodies with sample IDs and does not create gateway
referral or operation rows.

Mock delivery requires `PRIMERO_MOCK_ENABLED=True`. It runs the normal connector
steps against in-process mocks. The Primero route must use the bundled
`/mock-primero/api/v2` path on a local mock host. REST mock routes use an approved
loopback, `mock-rest`, or reserved `.test` host. For other routes,
`--allow-real-dry-run` produces an offline preview. Neither mode sends traffic to
a partner or uses a real credential for mock delivery.
