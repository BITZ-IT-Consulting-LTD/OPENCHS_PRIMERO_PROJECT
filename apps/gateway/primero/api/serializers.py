"""Structure and type validation of inbound requests (System Design Document, section 6.3).

Business rules (required Primero fields, code tables, consent) live in the mapping
engine, so they are defined once.
"""

import re
from functools import cached_property, partial
from unicodedata import normalize

from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework import serializers

from primero.services.envelope import envelope_profile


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


IDEMPOTENCY_KEY = re.compile(r"^[A-Za-z0-9_-]{8,100}$")


class ConsentSerializer(serializers.Serializer):
    """The consent block sent with a referral or an update: status, lawful basis and who gave it."""

    status = serializers.ChoiceField(["given", "declined", "withdrawn", "not_obtainable"])
    lawful_basis = serializers.ChoiceField(["consent", "vital_interests"])
    # Optional: a helpline that does not record who gave consent sends null or leaves it out.
    obtained_from = serializers.ChoiceField(["child", "caregiver", "other"], required=False, allow_null=True)
    supervisor_authorised_by = serializers.CharField(max_length=150, required=False, allow_null=True, allow_blank=True)


def validate_identifier(value, *, field, pattern):
    """Refuse an identifier that does not match the envelope profile's pattern (`invalid_abr_id` for an ABR ID)."""
    if not re.fullmatch(pattern, value):
        code = "invalid_abr_id" if field == "abr_id" else "invalid"
        raise serializers.ValidationError("invalid", code=code)


class ReferralEnvelopeSerializer(serializers.Serializer):
    """The `referral` block of a new referral, shaped by the caller's envelope profile.

    The profile decides the identifier field and its pattern, which fields are required and whether
    consent is. `source_record_id` is accepted as an alias of `openchs_referral_id` and `route_code`
    as an alias of `service_code`; when both names are sent they must agree.
    """

    openchs_referral_id = serializers.CharField(max_length=64)
    source_record_id = serializers.CharField(max_length=64, required=False)
    service_code = serializers.CharField(max_length=64, required=False)
    route_code = serializers.CharField(max_length=64, required=False)
    initiated_by = serializers.CharField(max_length=150)
    confirmed_at = UtcOffsetDateTimeField()
    emergency = serializers.BooleanField(default=False)
    partial = serializers.BooleanField(default=False)
    reporter_anonymous = serializers.BooleanField()
    supervisor_consulted = serializers.BooleanField(default=False)
    consent = ConsentSerializer()

    @property
    def profile(self):
        return self.root.profile if self.parent is not None else envelope_profile(self.context.get("profile"))

    def get_fields(self):
        fields = super().get_fields()
        profile = self.profile
        field = profile.identifier_field
        if field:
            fields[field] = serializers.CharField(
                max_length=12 if profile.name == "openchs" and field == "abr_id" else 64,
                required=False,
                allow_blank=True,
                allow_null=True,
                validators=[partial(validate_identifier, field=field, pattern=profile.identifier_pattern)]
                if profile.identifier_pattern
                else [],
            )
        elif profile.name == "generic":
            fields["abr_id"] = serializers.CharField(max_length=64, required=False, allow_blank=True, allow_null=True)
        fields["reporter_anonymous"].required = False
        fields["consent"].required = profile.consent_required
        for name in profile.required:
            fields[name].required = True
            fields[name].default = serializers.empty
            if name == field:
                fields[name].allow_blank = fields[name].allow_null = False
        return fields

    def to_internal_value(self, data):
        if isinstance(data, dict) and "source_record_id" in data and "openchs_referral_id" not in data:
            data = {**data, "openchs_referral_id": data["source_record_id"]}
        return super().to_internal_value(data)

    def validate(self, data):
        alias = data.pop("source_record_id", None)
        if alias is not None and normalize("NFC", alias) != normalize("NFC", data["openchs_referral_id"]):
            raise serializers.ValidationError(
                {"source_record_id": serializers.ErrorDetail("mismatch", code="mismatch")}
            )
        code = data.get("route_code") or data.get("service_code")
        if not code:
            raise serializers.ValidationError({"service_code": serializers.ErrorDetail("required", code="required")})
        if "route_code" in data and "service_code" in data and data["service_code"] != code:
            raise serializers.ValidationError({"route_code": serializers.ErrorDetail("mismatch", code="mismatch")})
        data["service_code"] = code
        return data


def canonical_case(case):
    """Fold the `source_case_id` alias into `id`; when both are sent they must be the same value."""
    if "source_case_id" not in case:
        return case
    alias = case["source_case_id"]
    if not isinstance(alias, str) or not alias.strip() or len(alias) > 64:
        raise serializers.ValidationError({"source_case_id": serializers.ErrorDetail("invalid", code="invalid")})
    canonical = case.get("id", alias)
    if (
        isinstance(canonical, bool)
        or not isinstance(canonical, (int, str))
        or (normalize("NFC", str(canonical)) != normalize("NFC", alias))
    ):
        raise serializers.ValidationError({"source_case_id": serializers.ErrorDetail("mismatch", code="mismatch")})
    return {**{key: value for key, value in case.items() if key != "source_case_id"}, "id": canonical}


class CreateReferralSerializer(serializers.Serializer):
    """Body of POST /referrals: the referral envelope and the case.

    Only the case's shape is checked here (its ID, narrative and first client, or just its ID for
    a routed source); the field rules are the mapping engine's.
    """

    referral = ReferralEnvelopeSerializer()
    case = serializers.DictField()

    @cached_property
    def profile(self):
        if "profile" in self.context:
            return envelope_profile(self.context["profile"])
        from primero.services.routes import route_envelope

        data = self.initial_data
        return route_envelope(self.context.get("source"), data.get("referral") if isinstance(data, dict) else None)

    def validate_case(self, case):
        case = canonical_case(case)
        if self.profile.name == "generic" and "id" not in case:
            return case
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
    """The `update` block of POST /referrals/{ref}/updates: the update type, reason and who sent it."""

    # The enabled set and the reason rule come from the mapping file (engine), not from here.
    type = serializers.ChoiceField(["supplementary_information", "complete_partial", "correction", "re_referral"])
    reason = serializers.CharField(max_length=500, required=False, allow_blank=True, allow_null=True)
    initiated_by = serializers.CharField(max_length=150)
    service_code = serializers.CharField(max_length=64, required=False, allow_blank=True, allow_null=True)
    route_code = serializers.CharField(max_length=64, required=False)


class SendUpdateSerializer(serializers.Serializer):
    """Body of POST /referrals/{ref}/updates: the update envelope, the case data and optional consent."""

    update = UpdateEnvelopeSerializer()
    consent = ConsentSerializer(required=False)
    case = serializers.DictField()

    def validate_case(self, case):
        return canonical_case(case)


class ConsentDecisionSerializer(serializers.Serializer):
    """POST /referrals/{ref}/consent: a consent decision recorded after the referral (design 6.3)."""

    status = serializers.ChoiceField(["given", "declined", "withdrawn"])
    lawful_basis = serializers.ChoiceField(["consent", "vital_interests"])
    supervisor_authorised_by = serializers.CharField(max_length=150, required=False, allow_null=True, allow_blank=True)
    recorded_by = serializers.CharField(max_length=150)
