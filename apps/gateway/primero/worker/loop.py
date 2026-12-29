"""Delivery worker (System Design Document, section 8.11).

Runs as its own container (`manage.py primero_worker`). Each tick: heartbeat, move
expired leases to `unresolved`, ask the circuit breaker how much may be sent, claim
due operations with SELECT ... FOR UPDATE SKIP LOCKED and run them. An invalid default
mapping or blocking drift holds legacy work. Configured routes use their queued snapshots.
Drift that affects only some operations holds just those (section 8.4.5). After an outage the
backlog drains at a limited rate (section 10.6).
"""

import logging
import os
import signal
import socket
import time
import uuid

from django.conf import settings
from django.db import close_old_connections
from django.utils import timezone

from primero.alerts import raise_alert
from primero.callbacks.transport import UnsafeTarget
from primero.connectors import connector_for
from primero.connectors.base import Connector
from primero.connectors.errors import ConnectorError
from primero.connectors.primero.client import PrimeroClient
from primero.destinations import LEGACY_DESTINATION, destination_key
from primero.mapping import drift
from primero.mapping.config import MappingConfigError, get_mapping
from primero.models import Destination, WorkerHeartbeat
from primero.services.connection_config import ready_connection

from . import alert_eval, circuit, drain
from .executors import OperationExecutor
from .queue import claim, sweep_expired_leases

log = logging.getLogger("primero.worker")


def _nothing_active(exc) -> bool:
    return isinstance(exc, MappingConfigError) and any(
        problem.startswith("no mapping is active") for problem in exc.problems
    )


class Worker:
    """One delivery worker process: claims due operations for every enabled destination and runs them."""

    def __init__(self, poll_seconds=None, client: PrimeroClient | None = None, *, connector: Connector | None = None):
        self.worker_id = f"{socket.gethostname()}-{uuid.uuid4().hex[:8]}"
        self.poll_seconds = poll_seconds or settings.PRIMERO["WORKER_POLL_SECONDS"]
        self.connector = connector if connector is not None else connector_for(client=client)
        self.started_at = timezone.now()
        self._stop = False
        self._drift_blocked = False
        self._legacy_idle = False
        self._configured_connectors = {}

    def stop(self, *_):
        """Signal handler: finish the current tick, then leave the loop."""
        log.info("worker %s stopping", self.worker_id)
        self._stop = True

    def heartbeat(self):
        """Record that this worker is alive; the alert evaluator raises worker_down when it goes stale."""
        WorkerHeartbeat.objects.update_or_create(
            worker_id=self.worker_id,
            defaults={
                "hostname": socket.gethostname(),
                "pid": os.getpid(),
                "started_at": self.started_at,
                "last_seen_at": timezone.now(),
            },
        )

    def tick(self) -> int:
        """One loop iteration. Returns the number of operations processed."""
        self.heartbeat()
        sweep_expired_leases()
        try:
            cfg = get_mapping()
        except (MappingConfigError, OSError) as exc:
            cfg = None
            if _nothing_active(exc):
                # A gateway set up through routes may never use the legacy destination: say so once.
                if not self._legacy_idle:
                    log.info("no legacy mapping is active: the legacy destination stays idle")
                self._legacy_idle = True
            else:
                log.error("legacy mapping file invalid: pausing the legacy destination (see primero_check)")
        else:
            self._legacy_idle = False
        if cfg is not None:
            drift.run_if_due(self.connector, cfg, self.worker_id)
        alert_eval.run_if_due()
        blocked = drift.sending_blocked()
        if blocked != self._drift_blocked:
            self._drift_blocked = blocked
            if blocked:
                log.warning("mapping drift found: not claiming work (see the status page or primero_check --drift)")
            else:
                log.info("drift cleared: claiming work again")
        processed = 0
        legacy = Destination.objects.filter(pk=LEGACY_DESTINATION).first()
        if cfg is not None and not blocked and (legacy is None or legacy.enabled):
            processed += self._deliver_to(self.connector, cfg, LEGACY_DESTINATION, drift.blocking_findings())
        destinations = (
            Destination.objects.filter(enabled=True, environment=settings.PRIMERO["ENVIRONMENT"])
            .exclude(pk=LEGACY_DESTINATION)
            .order_by("pk")
        )
        current_connectors = {}
        for destination in destinations:
            config = ready_connection(destination)
            if config is None:
                continue
            cached = self._configured_connectors.get(destination.pk)
            if cached and cached[0] == config:
                connector = cached[1]
            else:
                try:
                    options = (
                        {"client": config.make_client()}
                        if destination.connector_type == "primero"
                        else {"config": config, "route_key": destination.pk}
                    )
                    connector = connector_for(destination.connector_type, **options)
                except (ConnectorError, KeyError, OSError, UnsafeTarget, ValueError):
                    raise_alert(
                        "destination_configuration", destination_key("destination_configuration", destination.pk)
                    )
                    continue
            current_connectors[destination.pk] = config, connector
            processed += self._deliver_to(connector, cfg, destination.pk, (), destination=destination, config=config)
        self._configured_connectors = current_connectors
        return processed

    def _deliver_to(self, connector, cfg, destination_id, drift_errors, *, destination=None, config=None):
        limit = circuit.claim_limit(
            connector.health, settings.PRIMERO["WORKER_BATCH"], self.worker_id, destination_id=destination_id
        )
        executor = OperationExecutor(connector, cfg, self.worker_id, drift_errors, connection=config)
        processed = 0
        # The lease starts when its own operation is processed, even during a slow batch.
        for _ in range(limit):
            if processed and circuit.current_state(destination_id) != circuit.CLOSED:
                break
            operations = self._claim_next(destination_id, destination=destination)
            if not operations:
                break
            op = operations[0]
            processed += 1
            if not connector.steps(op.type):
                log.error("operation %s: no executor for operation type %s; left for the lease sweeper", op.id, op.type)
                continue
            try:
                executor.run(op)
            except Exception:
                log.exception("operation %s: unexpected error", op.id)
        return processed

    def _claim_next(self, destination_id=LEGACY_DESTINATION, *, destination=None):
        """Claim one operation within its destination's recovery rate."""
        lease = settings.PRIMERO["LEASE_SECONDS"]
        opts = {"destination_id": destination_id, "expected_destination": destination}
        if not drain.active(destination_id):
            return claim(self.worker_id, 1, lease, **opts)
        operations = claim(self.worker_id, 1, lease, emergency_only=True, **opts)
        if operations or not drain.take_token(destination_id):
            return operations
        operations = claim(self.worker_id, 1, lease, **opts)
        if not operations:
            drain.refund(destination_id)
            drain.finish_if_idle(destination_id)
        return operations

    def run(self, once=False):
        """Tick until stopped; a failed tick is retried after a pause. The heartbeat row is removed on exit."""
        signal.signal(signal.SIGTERM, self.stop)
        signal.signal(signal.SIGINT, self.stop)
        log.info("worker %s started", self.worker_id)
        while not self._stop:
            close_old_connections()
            try:
                self.tick()
            except Exception:  # the loop must survive database outages
                log.exception("worker tick failed; retrying after back-off")
                time.sleep(min(self.poll_seconds * 5, 30))
            if once:
                break
            time.sleep(self.poll_seconds)
        WorkerHeartbeat.objects.filter(worker_id=self.worker_id).delete()
