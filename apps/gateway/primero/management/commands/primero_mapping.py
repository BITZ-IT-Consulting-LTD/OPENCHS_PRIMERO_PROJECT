"""Inspect and edit the code mapping without restarting anything (System Design Document, 8.3, 12.3).

    manage.py primero_mapping check [--file PATH]
    manage.py primero_mapping worksheet TABLE --out PATH [--codes JSON] [--level N]
    manage.py primero_mapping show TABLE

Prints codes, labels and counts only, never case content or secrets.
"""

import csv
import json
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from primero.mapping.config import CSV_HEADER, MappingConfigError, get_mapping, load_mapping


def _counts(rows: list[dict]) -> tuple[int, int, int]:
    approved = sum(1 for r in rows if r["primero_id"] and r["approved"])
    unapproved = sum(1 for r in rows if r["primero_id"] and not r["approved"])
    unmapped = sum(1 for r in rows if not r["primero_id"])
    return approved, unapproved, unmapped


def read_codes(path: str) -> list[tuple[str, str, str | None]]:
    """OPENCHS codes as (code, label, level) from a JSON file.

    Accepts the category export (list of objects with id, fullname/name, level), a list of
    {code, label} objects, or a list of plain codes.
    """
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise CommandError(f"cannot read codes file: {exc.__class__.__name__}") from None
    if not isinstance(data, list):
        raise CommandError("codes file must be a JSON list")
    out = []
    for item in data:
        if isinstance(item, dict):
            code = item.get("id", item.get("code"))
            label = item.get("fullname") or item.get("name") or item.get("label") or ""
            label = label.lstrip("^").replace("^", " > ")
            level = item.get("level")
        else:
            code, label, level = item, "", None
        if code is None or str(code).strip() == "":
            raise CommandError("codes file has an entry without an id")
        out.append((str(code).strip(), label, None if level is None else str(level)))
    return out


class Command(BaseCommand):
    help = "Check the mapping, export a lookup worksheet to CSV, or show a lookup table."

    def add_arguments(self, parser):
        sub = parser.add_subparsers(dest="action", required=True)
        check = sub.add_parser("check", help="Validate the active (or a given) mapping file.")
        check.add_argument("--file", help="Mapping YAML to check instead of the active one.")
        sheet = sub.add_parser("worksheet", help="Write a table as a CSV to fill in Excel.")
        sheet.add_argument("table")
        sheet.add_argument("--out", required=True)
        sheet.add_argument("--codes", help="JSON file of OPENCHS codes to add as blank rows.")
        sheet.add_argument("--level", help="With --codes, only add codes of this level (for example 2).")
        show = sub.add_parser("show", help="Print a table's rows.")
        show.add_argument("table")

    def handle(self, *args, **options):
        getattr(self, f"do_{options['action']}")(options)

    def _load(self, path=None):
        try:
            return load_mapping(path) if path else get_mapping()
        except (MappingConfigError, OSError) as exc:
            return exc

    def do_check(self, options):
        path = options.get("file") or settings.PRIMERO["MAPPING_FILE"]
        cfg = self._load(options.get("file"))
        self.stdout.write(f"file: {Path(path).name}")
        if isinstance(cfg, MappingConfigError):
            self.stdout.write("INVALID")
            for problem in cfg.problems:
                self.stdout.write(f"  problem: {problem}")
            raise SystemExit(1)
        if isinstance(cfg, OSError):
            self.stdout.write(f"INVALID\n  problem: cannot read file ({cfg.__class__.__name__})")
            raise SystemExit(1)
        self.stdout.write(f"version: {cfg.version}")
        self.stdout.write(f"hash: {cfg.hash[:12]}")
        self.stdout.write("problems: none")
        for table, rows in cfg.sheets.items():
            approved, unapproved, unmapped = _counts(rows)
            self.stdout.write(
                f"table {table}: {len(rows)} rows, {approved} approved, {unapproved} unapproved, {unmapped} unmapped"
            )

    def _table(self, name):
        cfg = self._load()
        if isinstance(cfg, Exception):
            raise CommandError(f"mapping is not valid: {cfg}")
        if name not in cfg.sheets:
            raise CommandError(f"unknown table {name!r}; tables: {', '.join(sorted(cfg.sheets))}")
        return cfg.sheets[name]

    def do_worksheet(self, options):
        rows = [dict(r) for r in self._table(options["table"])]
        added = 0
        if options.get("codes"):
            have = {r["openchs_code"] for r in rows}
            for code, label, level in read_codes(options["codes"]):
                if options.get("level") and level != options["level"]:
                    continue
                if code in have:
                    continue
                have.add(code)
                rows.append(
                    {
                        "openchs_code": code,
                        "openchs_label": label,
                        "primero_id": "",
                        "expected_label": "",
                        "approved": False,
                    }
                )
                added += 1
        with open(options["out"], "w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.writer(fh, lineterminator="\r\n")
            writer.writerow(CSV_HEADER)
            for r in rows:
                writer.writerow(
                    [
                        r["openchs_code"],
                        r["openchs_label"],
                        r["primero_id"],
                        r["expected_label"],
                        "yes" if r["approved"] else "no",
                    ]
                )
        self.stdout.write(f"wrote {len(rows)} rows ({added} added from codes) to {options['out']}")

    def do_show(self, options):
        rows = self._table(options["table"])
        cells = [CSV_HEADER] + [
            [
                r["openchs_code"],
                r["openchs_label"],
                r["primero_id"],
                r["expected_label"],
                "yes" if r["approved"] else "no",
            ]
            for r in rows
        ]
        widths = [max(len(row[i]) for row in cells) for i in range(len(CSV_HEADER))]
        for row in cells:
            self.stdout.write("  ".join(c.ljust(w) for c, w in zip(row, widths, strict=True)).rstrip())
        approved, unapproved, unmapped = _counts(rows)
        self.stdout.write(f"{len(rows)} rows: {approved} approved, {unapproved} unapproved, {unmapped} unmapped")
