"""Describe a Primero instance's configuration to fill in the mapping file.

Reads forms, lookups, locations and the refer-to user list (configuration only, never
cases) and writes a Markdown report: the module's case fields, every option list they
use, draft lookup and service rows to paste into the mapping, and the drift check of the
current mapping. Nothing is stored and the drift state is not changed.

The report describes a real instance's set-up. Keep it with the project records, not in
the public repository.
"""

import json
from datetime import date
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from primero.client import PrimeroClient
from primero.client.errors import PrimeroError
from primero.mapping import drift
from primero.mapping.config import MappingConfigError, get_mapping
from primero.mapping.transforms import parse_transform


def cell(value) -> str:
    return str(value if value not in (None, "") else "").replace("|", "\\|").replace("\n", " ")


def q(value) -> str:
    """A YAML double-quoted scalar, so codes like 0107 stay strings and quotes in labels are escaped."""
    return json.dumps(str(value), ensure_ascii=False)


def table(header: list[str], rows) -> list[str]:
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    lines += ["| " + " | ".join(cell(v) for v in row) + " |" for row in rows]
    return lines + [""]


class Command(BaseCommand):
    help = "Write a Markdown description of the Primero configuration (fields, options, draft mapping rows)."

    def add_arguments(self, parser):
        parser.add_argument("--out", help="Write the report to this file instead of standard output.")
        parser.add_argument("--module", help="Primero module ID (default: the mapping's module_id).")

    def handle(self, *args, out=None, module=None, **opts):
        try:
            cfg = get_mapping()
        except (MappingConfigError, OSError) as exc:
            cfg = None
            self.stderr.write(f"mapping file not usable, drafting without it: {exc}")
        module_id = module or (cfg.module_id if cfg else "primeromodule-cp")

        client = PrimeroClient.from_settings()
        try:
            schema, recipients = drift.fetch_schema(client, module_id)
        except PrimeroError as exc:
            raise CommandError(f"could not read the Primero configuration: {type(exc).__name__}") from None
        finally:
            client.logout()

        report = "\n".join(self._report(schema, recipients, module_id, cfg))
        if out:
            Path(out).write_text(report, encoding="utf-8")
            self.stdout.write(f"Report written to {out}")
        else:
            self.stdout.write(report)

    def _report(self, schema: drift.PrimeroSchema, recipients, module_id, cfg) -> list[str]:
        lines = [
            f"# Primero configuration: {module_id}",
            "",
            f"Read from `{settings.PRIMERO['BASE_URL']}` on {date.today().isoformat()}. "
            "Configuration only; no case data.",
            "",
            f"{len(schema.fields)} case fields, {len(schema.lookups)} lookups, "
            f"{'unknown' if schema.locations is None else len(schema.locations)} locations, "
            f"{'unknown' if recipients is None else len(recipients)} referral recipients.",
            "",
            "## Case fields",
            "",
        ]
        rows = sorted(schema.fields.values(), key=lambda f: (f["nested"], f["form"] or "", f["name"]))
        lines += table(
            ["Form", "Field", "Label", "Type", "Required", "Options"],
            (
                (
                    f"{f['form']} (subform)" if f["nested"] else f["form"],
                    f"`{f['name']}`",
                    drift.text(f.get("display_name")),
                    f.get("type"),
                    "yes" if f.get("required") else "",
                    schema.option_source(f["name"]),
                )
                for f in rows
            ),
        )

        lines += ["## Option lists", ""]
        used = sorted(
            {
                f.get("option_strings_source")
                for f in rows
                if (f.get("option_strings_source") or "").startswith("lookup ")
            }
        )
        for source in used:
            lookup_id = source.split(" ", 1)[1]
            fields = ", ".join(f"`{f['name']}`" for f in rows if f.get("option_strings_source") == source)
            lines += [f"### {lookup_id}", "", f"Used by {fields}.", ""]
            options = schema.lookups.get(lookup_id)
            lines += table(["ID", "Label"], options.items()) if options else ["Lookup not returned by Primero.", ""]

        lines += ["## Locations", ""]
        if schema.locations is None:
            lines += ["Not readable with this account.", ""]
        else:
            lines += table(["Code", "Name"], sorted(schema.locations.items()))

        lines += ["## Referral recipients", ""]
        if recipients is None:
            lines += ["Not readable with this account.", ""]
        else:
            lines += table(["User name", "Agency"], ((r.get("user_name"), r.get("agency_id")) for r in recipients))

        if cfg is not None:
            lines += self._drafts(schema, recipients, cfg)
            lines += self._drift(schema, recipients, cfg)
        return lines

    def _drafts(self, schema, recipients, cfg) -> list[str]:
        lines = [
            "## Draft mapping rows",
            "",
            "Each option the mapped field offers, ready to paste under `lookups:` in the mapping file. Replace "
            "`<OPENCHS value>` with the OPENCHS code, delete rows that do not apply, and set `approved: true` only "
            "once the row is approved.",
            "",
        ]
        for rule in cfg.case_rules:
            name, lookup_table = parse_transform(rule.transform)
            if name not in drift.LOOKUP_TRANSFORMS or not rule.target:
                continue
            options = schema.options(rule.target)
            lines += [f"### `{lookup_table}` (field `{rule.target}`)", "", "```yaml", f"  {lookup_table}:"]
            if not options:
                lines.append("    # no options could be read for this field")
            for option_id, label in (options or {}).items():
                row = f"primero_id: {q(option_id)}, expected_label: {q(label)}, approved: false"
                lines.append(f'    "<OPENCHS value>": {{{row}}}')
            lines += ["```", ""]

        service_types = schema.options("service_type") or {}
        users = [r.get("user_name") for r in recipients or []]
        lines += ["### Services", "", "```yaml", "services:"]
        for option_id, label in service_types.items():
            row = f"label: {q(label)}, service_type: {q(option_id)}, transitioned_to: null, active: false"
            lines.append(f"  {q(option_id)}: {{{row}}}")
        lines += ["```", "", f"Possible recipients: {', '.join(f'`{u}`' for u in users) or 'none readable'}.", ""]
        return lines

    def _drift(self, schema, recipients, cfg) -> list[str]:
        report = drift.check(cfg, schema, recipients)
        lines = [f"## Drift check of `{cfg.version}`", ""]
        lines.append(
            "Passed: nothing blocks sending." if report.ok else f"**{len(report.errors)} blocking finding(s).**"
        )
        lines.append("")
        findings = [("blocking", f) for f in report.errors] + [("warning", f) for f in report.warnings]
        if findings:
            lines += table(
                ["Severity", "Code", "Where", "Detail"], ((s, f.code, f.subject, f.detail) for s, f in findings)
            )
        return lines
