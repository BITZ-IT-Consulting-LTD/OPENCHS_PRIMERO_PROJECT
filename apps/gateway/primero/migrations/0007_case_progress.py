from django.db import migrations, models

# One status event per change of a referral's progress (section 8.12), written in the transaction of the
# change itself, plus an outbox row for a client with the callback enabled. It mirrors the operation
# trigger of migration 0006 and is attached to the referral's latest create_referral operation, so the
# feed and the callback carry the same body shape. A referral without such an operation gets no event.
TRIGGER_UP = """
CREATE FUNCTION primero_progress_event() RETURNS trigger AS $$
DECLARE
    op_id uuid;
    op_status varchar(16);
    new_event_id bigint;
BEGIN
    SELECT o.id, o.status INTO op_id, op_status
    FROM primero_operation o
    WHERE o.referral_id = NEW.id AND o.type = 'create_referral'
    ORDER BY o.seq DESC
    LIMIT 1;
    IF op_id IS NULL THEN
        RETURN NEW;
    END IF;

    INSERT INTO primero_status_event (txid, event_uid, operation_id, client_id, status, kind, occurred_at)
    VALUES (pg_current_xact_id()::text::bigint, gen_random_uuid(), op_id, NEW.client_id, op_status, 'progress', now())
    RETURNING id INTO new_event_id;

    INSERT INTO primero_callback_outbox
        (operation_id, client_id, event_id, status, body, attempts, next_attempt_at, last_error, created_at)
    SELECT op_id, c.id, new_event_id, 'pending', '{}'::jsonb, 0, now(), '', now()
    FROM primero_client_credential c
    WHERE c.id = NEW.client_id AND c.callback_enabled;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER primero_progress_event_upd
AFTER UPDATE OF progress_referral_status, progress_case_status ON primero_referral
FOR EACH ROW WHEN (
    OLD.progress_referral_status IS DISTINCT FROM NEW.progress_referral_status
    OR OLD.progress_case_status IS DISTINCT FROM NEW.progress_case_status
)
EXECUTE FUNCTION primero_progress_event();
"""

TRIGGER_DOWN = """
DROP TRIGGER IF EXISTS primero_progress_event_upd ON primero_referral;
DROP FUNCTION IF EXISTS primero_progress_event();
"""


class Migration(migrations.Migration):
    dependencies = [
        ("primero", "0006_status_feed_callbacks"),
    ]

    operations = [
        migrations.AddField(
            model_name="referral",
            name="progress_referral_status",
            field=models.CharField(
                blank=True,
                choices=[
                    ("in_progress", "In Progress"),
                    ("accepted", "Accepted"),
                    ("rejected", "Rejected"),
                    ("done", "Done"),
                    ("revoked", "Revoked"),
                ],
                default="",
                max_length=16,
            ),
        ),
        migrations.AddField(
            model_name="referral",
            name="progress_case_status",
            field=models.CharField(
                blank=True, choices=[("open", "Open"), ("closed", "Closed")], default="", max_length=16
            ),
        ),
        migrations.AddField(
            model_name="referral",
            name="progress_changed_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="referral",
            name="progress_checked_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="statusevent",
            name="kind",
            field=models.CharField(
                choices=[("status", "Status"), ("progress", "Progress")], db_default="status", max_length=8
            ),
        ),
        migrations.RunSQL(TRIGGER_UP, TRIGGER_DOWN),
    ]
