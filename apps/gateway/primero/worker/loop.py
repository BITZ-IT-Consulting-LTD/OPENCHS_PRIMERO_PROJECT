"""Delivery worker (System Design Document, section 8.11).

Runs as its own container (`manage.py primero_worker`). Each tick: heartbeat, move
expired leases to `unresolved`, ask the circuit breaker how much may be sent, claim
due operations with SELECT ... FOR UPDATE SKIP LOCKED and run them. Nothing is
claimed while the mapping file is invalid or the drift check found drift that stops everything;
drift that affects only some operations holds just those (section 8.4.5). After an outage the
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

from primero.client import PrimeroClient
from primero.enums import OperationType
from primero.mapping import drift
from primero.mapping.config import MappingConfigError, get_mapping
from primero.models import WorkerHeartbeat

from . import alert_eval, circuit, drain
from .executors import CreateReferralExecutor, SendUpdateExecutor
from .queue import claim, sweep_expired_leases

log = logging.getLogger("primero.worker")


class Worker:
    def __init__(self, poll_seconds=None, client: PrimeroClient | None = None):
        self.worker_id = f"{socket.gethostname()}-{uuid.uuid4().hex[:8]}"
        self.poll_seconds = poll_seconds or settings.PRIMERO["WORKER_POLL_SECONDS"]
        self.client = client or PrimeroClient.from_settings()
        self.started_at = timezone.now()
        self._stop = False
        self._drift_blocked = False

    def stop(self, *_):
        log.info("worker %s stopping", self.worker_id)
        self._stop = True

    def heartbeat(self):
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
        except (MappingConfigError, OSError):
            log.error("mapping file invalid: not claiming work (see primero_check)")
            return 0
        drift.run_if_due(self.client, cfg, self.worker_id)
        alert_eval.run_if_due()
        blocked = drift.sending_blocked()
        if blocked != self._drift_blocked:
            self._drift_blocked = blocked
            if blocked:
                log.warning("mapping drift found: not claiming work (see the status page or primero_check --drift)")
            else:
                log.info("drift cleared: claiming work again")
        if blocked:
            return 0

        drift_errors = drift.blocking_findings()
        limit = circuit.claim_limit(self.client, settings.PRIMERO["WORKER_BATCH"], self.worker_id)
        executors = {
            OperationType.CREATE_REFERRAL: CreateReferralExecutor(self.client, cfg, self.worker_id, drift_errors),
            OperationType.SEND_UPDATE: SendUpdateExecutor(self.client, cfg, self.worker_id, drift_errors),
        }
        processed = 0
        # One operation at a time: its lease starts when its own processing starts, so a slow
        # batch can never let the sweeper expire operations that have not begun yet.
        for _ in range(limit):
            if processed and circuit.current_state() != circuit.CLOSED:
                break  # the circuit opened mid-batch
            operations = self._claim_next()
            if not operations:
                break
            op = operations[0]
            processed += 1
            executor = executors.get(op.type)
            if executor is None:
                log.error("operation %s: no executor for operation type %s; left for the lease sweeper", op.id, op.type)
                continue
            try:
                executor.run(op)
            except Exception:  # run() handles its own errors; this is the last resort for the loop
                log.exception("operation %s: unexpected error", op.id)
        return processed

    def _claim_next(self):
        """Claim one operation, within the drain rate while a backlog drains after an outage.

        Operations of an emergency referral are claimed first and never wait for a token.
        """
        lease = settings.PRIMERO["LEASE_SECONDS"]
        if not drain.active():
            return claim(self.worker_id, 1, lease)
        operations = claim(self.worker_id, 1, lease, emergency_only=True)
        if operations or not drain.take_token():
            return operations
        operations = claim(self.worker_id, 1, lease)
        if not operations:
            drain.refund()
            drain.finish_if_idle()
        return operations

    def run(self, once=False):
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
