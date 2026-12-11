import pytest
from django.urls import reverse

from primero.mapping import activation
from primero.mapping.config import MappingConfigError
from primero.models import MappingDraft
from primero.services.workbench import apply


@pytest.mark.django_db
def test_admin_dry_run_and_four_eyes(admin_client, admin_user, django_user_model, settings):
    base = activation.activate(settings.PRIMERO["MAPPING_FILE"], by="seed")
    response = admin_client.post(reverse("gateway-workbench"))
    draft = MappingDraft.objects.get()
    url = reverse("gateway-draft", args=[draft.pk])
    assert response.url == url
    assert admin_client.get(url).status_code == 200

    def post(action, **extra):
        draft.refresh_from_db()
        return admin_client.post(url, {"action": action, "revision": str(draft.revision), **extra})

    assert b"Pass create and update" in post("submit").content
    for kind in ("create", "update"):
        response = post("dry_run", kind=kind)
        assert b"bodies" in response.content and b"issues" in response.content
    draft.refresh_from_db()
    assert set(draft.checked) == {"create", "update"}
    assert activation.active_pointer()["hash"] == base["hash"]
    assert post("submit").status_code == 302
    settings.PRIMERO = {**settings.PRIMERO, "ENVIRONMENT": "production"}
    assert b"different approver" in post("approve").content
    settings.PRIMERO = {**settings.PRIMERO, "ENVIRONMENT": "development"}
    other = django_user_model.objects.create_superuser(username="reviewer")
    draft.refresh_from_db()
    apply(draft.pk, other, {"action": "approve", "revision": str(draft.revision)})
    draft.refresh_from_db()
    assert draft.state == "active"
    assert activation.active_pointer()["hash"] == draft.activated_hash


@pytest.mark.django_db
def test_revision_guard_and_permissions(admin_client, admin_user, django_user_model, settings):
    activation.activate(settings.PRIMERO["MAPPING_FILE"], by="seed")
    admin_client.post(reverse("gateway-workbench"))
    draft = MappingDraft.objects.get()
    with pytest.raises(MappingConfigError, match="Reload"):
        apply(draft.pk, admin_user, {"revision": "0", "action": "dry_run"})
    admin_client.force_login(django_user_model.objects.create_user(username="unprivileged", is_staff=True))
    assert admin_client.get(reverse("gateway-draft", args=[draft.pk])).status_code == 403


@pytest.mark.django_db
def test_value_table_parent_workflow(admin_client, settings, monkeypatch):
    from primero.mapping.drift import PrimeroSchema
    from primero.models import ClientCredential
    from primero.services.reference_sets import parse_rows, save_version

    activation.activate(settings.PRIMERO["MAPPING_FILE"], by="seed")
    source = ClientCredential.objects.create(name="synthetic", key_prefix="test", key_hash="synthetic")
    rows = parse_rows(b"code,label,parent_code\nP,Parent,\n362263,Child,P\n", "csv")
    ref = save_version(source.pk, "categories", rows, "uploaded")
    form = {
        "module_ids": ["primeromodule-cp"],
        "fields": [
            {
                "name": "protection_concerns",
                "option_strings_text": [{"id": "physical_abuse", "display_text": "Physical abuse"}],
            }
        ],
    }
    schema = PrimeroSchema([form], [], [], "primeromodule-cp")
    monkeypatch.setattr("primero.workbench_views.PrimeroClient.from_settings", lambda: object())
    monkeypatch.setattr("primero.workbench_views.drift.fetch_schema", lambda *_: (schema, []))
    url = admin_client.post(reverse("gateway-workbench")).url + "?table=protection_concern"

    def post(action, **extra):
        return admin_client.post(url, {"action": action, "revision": str(MappingDraft.objects.get().revision), **extra})

    assert post("tree", refset=str(ref.pk), inherit="yes").status_code == 302
    assert post("discover").status_code == 302
    assert (
        post("row", code="P", target="physical_abuse", reference="Synthetic approval", confirm="on").status_code == 302
    )
    assert post("remove_row", code="362263").status_code == 302
    assert b"inherited" in admin_client.get(url).content
    assert b"physical_abuse" in post("dry_run", kind="create").content
    assert post("dry_run", kind="update").status_code == 200
    assert post("submit").status_code == 302
    assert post("approve").status_code == 302
    assert "362263" not in activation.active_mapping().lookups["protection_concern"]


@pytest.mark.django_db
def test_sample_upload_encryption_paths_and_retention(admin_client, settings):
    from pathlib import Path

    from django.core.files.uploadedfile import SimpleUploadedFile
    from django.utils import timezone

    from primero.models import SamplePayload
    from primero.services.retention import purge
    from primero.services.workbench_samples import read_sample

    activation.activate(settings.PRIMERO["MAPPING_FILE"], by="seed")
    url = admin_client.post(reverse("gateway-workbench")).url
    raw = (Path(settings.BASE_DIR) / "docs/examples/create_referral.json").read_bytes()
    response = admin_client.post(
        url,
        {
            "action": "sample",
            "kind": "create",
            "revision": "1",
            "synthetic": "yes",
            "sample_file": SimpleUploadedFile("fixture.json", raw),
        },
    )
    assert response.status_code == 302
    sample = SamplePayload.objects.get()
    assert b"Synthetic narrative" not in sample.ciphertext
    assert read_sample(sample)["case"]["id"] == "900001"
    page = admin_client.get(url).content
    assert b"case.clients[0].contact_fullname" in page
    assert b"Test Child Example" not in page
    SamplePayload.objects.update(expires_at=timezone.now())
    assert purge(actor="test", retention_days=30)["samples"] == 1
    assert not SamplePayload.objects.exists()


@pytest.mark.django_db
def test_export_import_keeps_hash_for_unchanged_mapping(admin_client, settings):
    from django.core.files.uploadedfile import SimpleUploadedFile

    base = activation.activate(settings.PRIMERO["MAPPING_FILE"], by="seed")
    yaml = admin_client.get(reverse("gateway-mapping-export"))
    assert yaml.status_code == 200
    url = admin_client.post(reverse("gateway-workbench")).url
    response = admin_client.post(
        url, {"action": "import", "revision": "1", "mapping_file": SimpleUploadedFile("mapping.yaml", yaml.content)}
    )
    assert response.status_code == 302
    from primero.services.workbench import prepared

    draft = MappingDraft.objects.get()
    assert prepared(draft)[0].hash == base["hash"]
    assert draft.state == "draft"


@pytest.mark.django_db
def test_unconfirmed_field_suggestion_blocks_submit(admin_client, settings):
    from pathlib import Path

    activation.activate(settings.PRIMERO["MAPPING_FILE"], by="seed")
    url = admin_client.post(reverse("gateway-workbench")).url
    draft = MappingDraft.objects.get()
    draft.destination_fields = {"narrative": {"type": "textarea"}}
    draft.save()

    def post(action, **extra):
        draft.refresh_from_db()
        return admin_client.post(url, {"action": action, "revision": str(draft.revision), **extra})

    raw = (Path(settings.BASE_DIR) / "docs/examples/create_referral.json").read_text(encoding="utf-8")
    assert post("sample", kind="create", sample=raw, synthetic="yes").status_code == 302
    assert post("suggest").status_code == 302
    assert draft.reviews.get().confirmed_at is None
    assert b"Confirm or dismiss" in post("submit").content
    assert (
        post("field", target="narrative", source="case.narrative", transform="trim", confirm="yes").status_code == 302
    )
    assert draft.reviews.get().confirmed_at is not None


@pytest.mark.django_db
def test_approver_group_can_review_but_cannot_edit(admin_client, django_user_model, settings):
    from django.contrib.auth.models import Group, Permission

    activation.activate(settings.PRIMERO["MAPPING_FILE"], by="seed")
    admin_client.post(reverse("gateway-workbench"))
    draft = MappingDraft.objects.get()
    reviewer = django_user_model.objects.create_user(username="mapping-reviewer", is_staff=True)
    group, _ = Group.objects.get_or_create(name="primero-mapping-approvers")
    group.permissions.add(*Permission.objects.filter(codename__in=("view_mappingdraft", "approve_mappingdraft")))
    reviewer.groups.add(group)
    admin_client.force_login(reviewer)
    url = reverse("gateway-draft-api", args=[draft.pk])
    assert admin_client.get(url).json()["state"] == "draft"
    response = admin_client.post(
        url, {"action": "dry_run", "revision": "1", "kind": "create"}, content_type="application/json"
    )
    assert response.status_code == 403
    assert draft.samples.count() == 0
