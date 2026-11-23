"""Create an operator login for the gateway admin (staff, member of `primero-operators`).

A random password is printed once. Operators can view operations, referrals, alerts and
the status page; they cannot edit records.
"""

import secrets

from django.contrib.auth.models import Group, User
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from primero.admin import OPERATOR_GROUP


class Command(BaseCommand):
    help = "Create a gateway operator and print a one-time password."

    def add_arguments(self, parser):
        parser.add_argument("username")

    @transaction.atomic
    def handle(self, *args, username, **opts):
        if User.objects.filter(username=username).exists():
            raise CommandError(f"user {username!r} already exists")
        password = secrets.token_urlsafe(18)
        user = User.objects.create_user(username, password=password, is_staff=True)
        user.groups.add(Group.objects.get_or_create(name=OPERATOR_GROUP)[0])
        self.stdout.write(f"Operator {username} created. Password (shown once): {password}")
