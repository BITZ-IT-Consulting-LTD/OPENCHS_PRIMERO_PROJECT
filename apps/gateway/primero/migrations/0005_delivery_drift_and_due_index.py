from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("primero", "0004_needs_action_codes"),
    ]

    operations = [
        migrations.AlterField(
            model_name="operation",
            name="needs_action_code",
            field=models.CharField(
                blank=True,
                choices=[
                    ("unmapped_value", "Unmapped Value"),
                    ("config_missing_target", "Config Missing Target"),
                    ("referral_refused", "Referral Refused"),
                    ("uuid_conflict", "Uuid Conflict"),
                    ("forbidden", "Forbidden"),
                    ("not_found", "Not Found"),
                    ("validation", "Validation"),
                    ("reconcile_ambiguous", "Reconcile Ambiguous"),
                    ("poison_operation", "Poison Operation"),
                    ("payload_unreadable", "Payload Unreadable"),
                    ("consent_withdrawn", "Consent Withdrawn"),
                    ("mapping_drift", "Mapping Drift"),
                    ("fields_not_saved", "Fields Not Saved"),
                ],
                max_length=48,
                null=True,
            ),
        ),
        # The claim query also takes `unresolved` operations (automatic reconcile mode), so the
        # partial index must cover them or the claim falls back to a scan.
        migrations.RemoveIndex(model_name="operation", name="ix_op_due"),
        migrations.AddIndex(
            model_name="operation",
            index=models.Index(
                condition=models.Q(("status__in", ["queued", "retry_wait", "unresolved"])),
                fields=["next_attempt_at"],
                name="ix_op_due",
            ),
        ),
    ]
