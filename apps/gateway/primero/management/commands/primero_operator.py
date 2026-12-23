"""Create an operator login for the gateway admin (staff, member of `primero-operators`).

A random password is printed once. Operators can view and run the audited actions; with
--viewer the user may only look (group `primero-viewers`). Nobody can edit records.
"""

import secrets

from django.contrib.auth.models import Group, User
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from primero.admin import OPERATOR_GROUP, VIEWER_GROUP
from primero.audit.writer import record
from primero.management.actors import actor_name


class Command(BaseCommand):
    help = "Create a gateway operator and print a one-time password."

    def add_arguments(self, parser):
        parser.add_argument("username")
        parser.add_argument("--viewer", action="store_true", help="View only: cannot run actions.")
        parser.add_argument("--by", help="Who creates this user (default: the operating-system user).")

    @transaction.atomic
    def handle(self, *args, username, viewer=False, by=None, **opts):
        if User.objects.filter(username=username).exists():
            raise CommandError(f"user {username!r} already exists")
        password = secrets.token_urlsafe(18)
        user = User.objects.create_user(username, password=password, is_staff=True)
        group = VIEWER_GROUP if viewer else OPERATOR_GROUP
        user.groups.add(Group.objects.get_or_create(name=group)[0])
        record("operator_created", "operator", actor_name(by), data={"reason_code": "viewer" if viewer else "operator"})
        self.stdout.write(f"{'Viewer' if viewer else 'Operator'} {username} created. Password (shown once): {password}")
