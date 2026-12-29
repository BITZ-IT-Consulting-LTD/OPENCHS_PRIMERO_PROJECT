"""Tamper evidence: the audit table rejects UPDATE and DELETE (System Design Document, sections 5.2 and 13.3).

The purge job is the only path that may delete. It must run in a transaction that first calls
`primero.audit.writer.allow_purge()` (sets `primero.audit_purge = on` locally) and, where the
`gateway_maint` role exists (deploy/db_roles.sql), connect as a member of that role.
TRUNCATE is not covered by a row trigger; the application role has no TRUNCATE grant.
"""

from django.db import migrations

CREATE = """
CREATE FUNCTION primero_audit_guard() RETURNS trigger AS $$
BEGIN
    IF current_setting('primero.audit_purge', true) = 'on'
       AND (NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'gateway_maint')
            OR pg_has_role(current_user, 'gateway_maint', 'member')) THEN
        IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'primero_audit_event is append-only (% refused)', TG_OP
        USING ERRCODE = 'insufficient_privilege';
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER primero_audit_no_change
BEFORE UPDATE OR DELETE ON primero_audit_event
FOR EACH ROW EXECUTE FUNCTION primero_audit_guard();
"""

DROP = """
DROP TRIGGER IF EXISTS primero_audit_no_change ON primero_audit_event;
DROP FUNCTION IF EXISTS primero_audit_guard();
"""


class Migration(migrations.Migration):
    dependencies = [("primero", "0002_consent_decision_and_hardening")]
    operations = [migrations.RunSQL(CREATE, DROP)]
