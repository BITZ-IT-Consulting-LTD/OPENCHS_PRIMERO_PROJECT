import pytest
from django.db import InternalError, ProgrammingError, connection, transaction

from primero.audit import writer as audit
from primero.models import AuditEvent

pytestmark = pytest.mark.django_db


def test_audit_table_is_append_only():
    event = audit.record("operation_queued", "client", "openchs-test", data={"status": "queued"})
    for sql in ("UPDATE primero_audit_event SET actor_id = 'x'", "DELETE FROM primero_audit_event"):
        with pytest.raises((InternalError, ProgrammingError)), transaction.atomic():
            connection.cursor().execute(sql)
    assert AuditEvent.objects.filter(pk=event.pk).exists()


def test_purge_path_may_delete():
    audit.record("operation_queued", "client", "openchs-test", data={"status": "queued"})
    with transaction.atomic():
        audit.allow_purge()
        AuditEvent.objects.all().delete()
    assert not AuditEvent.objects.exists()
