"""Structure and type validation of inbound requests (System Design Document, section 6.3).

Business rules (required Primero fields, code tables, consent) live in the mapping
engine, so they are defined once.
"""

import re

from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework import serializers


class UtcOffsetDateTimeField(serializers.DateTimeField):
    """An ISO 8601 timestamp that states its offset (`Z` or `+02:00`). A naive one is refused, never read as UTC."""

    def to_internal_value(self, value):
        if isinstance(value, str):
            try:
                parsed = parse_datetime(value.strip())
            except ValueError:
                parsed = None
            if parsed is not None and timezone.is_naive(parsed):
                raise serializers.ValidationError("timezone_required", code="timezone_required")
        return super().to_internal_value(value)


ABR_ID = re.compile(r"^[01]\d{5}[12]\d{5}$")
IDEMPOTENCY_KEY = re.compile(r"^[A-Za-z0-9_-]{8,100}$")


class ConsentSerializer(serializers.Serializer):
    status = serializers.ChoiceField(["given", "declined", "withdrawn", "not_obtainable"])
    lawful_basis = serializers.ChoiceField(["consent", "vital_interests"])
    obtained_from = serializers.ChoiceField(["child", "caregiver", "other"])
    supervisor_authorised_by = serializers.CharField(max_length=150, required=False, allow_null=True, allow_blank=True)


class ReferralEnvelopeSerializer(serializers.Serializer):
    openchs_referral_id = serializers.CharField(max_length=64)
    service_code = serializers.CharField(max_length=64, required=False)
    route_code = serializers.CharField(max_length=64, required=False)
    initiated_by = serializers.CharField(max_length=150)
    confirmed_at = UtcOffsetDateTimeField()
    emergency = serializers.BooleanField(default=False)
    partial = serializers.BooleanField(default=False)
    reporter_anonymous = serializers.BooleanField()
    supervisor_consulted = serializers.BooleanField(default=False)
    abr_id = serializers.CharField(max_length=12, required=False, allow_blank=True, allow_null=True)
    consent = ConsentSerializer()

    def validate(self, data):
        code = data.get("route_code") or data.get("service_code")
        if not code:
            raise serializers.ValidationError({"service_code": serializers.ErrorDetail("required", code="required")})
        if "route_code" in data and "service_code" in data and data["service_code"] != code:
            raise serializers.ValidationError({"route_code": serializers.ErrorDetail("mismatch", code="mismatch")})
        data["service_code"] = code
        return data

    def validate_abr_id(self, value):
        if value and not ABR_ID.match(value):
            raise serializers.ValidationError("invalid", code="invalid_abr_id")
        return value


class CreateReferralSerializer(serializers.Serializer):
    referral = ReferralEnvelopeSerializer()
    case = serializers.DictField()

    def validate_case(self, case):
        if self.context.get("source_routing"):
            if not isinstance(case.get("id"), str) or not case["id"].strip() or len(case["id"]) > 64:
                raise serializers.ValidationError({"id": serializers.ErrorDetail("required", code="required")})
            return case
        errors = {}
        for key in ("id", "narrative"):
            if not str(case.get(key) or "").strip():
                errors[key] = [serializers.ErrorDetail("required", code="required")]
        clients = case.get("clients")
        if not isinstance(clients, list) or not clients or not isinstance(clients[0], dict):
            errors["clients[0]"] = [serializers.ErrorDetail("required", code="required")]
        if errors:
            raise serializers.ValidationError(errors)
        return case


class UpdateEnvelopeSerializer(serializers.Serializer):
    # The enabled set and the reason rule come from the mapping file (engine), not from here.
    type = serializers.ChoiceField(["supplementary_information", "complete_partial", "correction", "re_referral"])
    reason = serializers.CharField(max_length=500, required=False, allow_blank=True, allow_null=True)
    initiated_by = serializers.CharField(max_length=150)
    service_code = serializers.CharField(max_length=64, required=False, allow_blank=True, allow_null=True)
    route_code = serializers.CharField(max_length=64, required=False)


class SendUpdateSerializer(serializers.Serializer):
    update = UpdateEnvelopeSerializer()
    consent = ConsentSerializer(required=False)
    case = serializers.DictField()


class ConsentDecisionSerializer(serializers.Serializer):
    """POST /referrals/{ref}/consent: a consent decision recorded after the referral (design 6.3)."""

    status = serializers.ChoiceField(["given", "declined", "withdrawn"])
    lawful_basis = serializers.ChoiceField(["consent", "vital_interests"])
    supervisor_authorised_by = serializers.CharField(max_length=150, required=False, allow_null=True, allow_blank=True)
    recorded_by = serializers.CharField(max_length=150)
