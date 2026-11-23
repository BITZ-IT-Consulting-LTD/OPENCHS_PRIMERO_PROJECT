"""Open and resolve de-duplicated alerts (System Design Document, section 14.4).

A new alert is sent to the notification channels (`primero/notify.py`); the
evaluator re-sends open alerts on the re-notify interval.
"""

import logging

from django.db import IntegrityError, transaction
from django.db.models import F
from django.db.models.functions import Now

from primero.models import Alert
from primero.notify import notify_opened

log = logging.getLogger("primero.alerts")


def raise_alert(kind: str, dedup_key: str) -> None:
    updated = Alert.objects.filter(dedup_key=dedup_key, resolved_at__isnull=True).update(
        occurrences=F("occurrences") + 1
    )
    if updated:
        return
    try:
        with transaction.atomic():
            alert = Alert.objects.create(kind=kind, dedup_key=dedup_key)
    except IntegrityError:  # opened concurrently by another worker
        Alert.objects.filter(dedup_key=dedup_key, resolved_at__isnull=True).update(occurrences=F("occurrences") + 1)
        return
    log.warning("alert opened: %s (%s)", kind, dedup_key)
    notify_opened(alert.pk)


def resolve_alert(dedup_key: str) -> None:
    if Alert.objects.filter(dedup_key=dedup_key, resolved_at__isnull=True).update(resolved_at=Now()):
        log.info("alert resolved: %s", dedup_key)
