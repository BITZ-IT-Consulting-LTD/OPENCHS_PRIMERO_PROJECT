import io
import json
from unittest.mock import MagicMock, patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.urls import reverse

from primero.models import ClientCredential, ReferenceSet
from primero.services.openchs_reference import fetch_tree
from primero.services.reference_sets import ReferenceError, parse_rows

CSV = b"code,label,parent_code\nA,Parent,\nB,Child,A\n"


@pytest.mark.parametrize(
    "data",
    [
        b"code,label,parent_code\nA,First,B\nB,Second,A",
        b"code,label,parent_code\nA,First,C",
        b"code,label,parent_code\nA,First,\nA,Again,",
        b"code,label,parent_code\n*,Fallback,",
    ],
)
def test_invalid_trees(data):
    with pytest.raises(ReferenceError):
        parse_rows(data, "csv")


@pytest.mark.django_db
def test_upload_repeat_and_admin_tree(admin_client, tmp_path):
    source = ClientCredential.objects.create(name="example", key_prefix="example", key_hash="synthetic")
    path = tmp_path / "codes.csv"
    path.write_bytes(CSV)
    call_command(
        "primero_refset", "upload", "--source", "example", "--name", "codes", "--file", str(path), stdout=io.StringIO()
    )
    r = admin_client.post(
        reverse("admin:reference_upload"),
        {"source": source.pk, "name": "codes", "file": SimpleUploadedFile("codes.csv", CSV)},
    )
    assert r.status_code == 302
    assert ReferenceSet.objects.count() == 1
    ref = ReferenceSet.objects.get()
    assert ref.items.get(code="B").level == 1
    assert b"Parent" in admin_client.get(r.url).content


def test_fetch_uses_configured_tree_only(settings):
    settings.OPENCHS_REFERENCE = {"source_id": "synthetic", "base_url": "https://test.invalid", "token": "synthetic"}
    docs = [
        {
            "categories": [["1", "", "", "", "", "Root", "Root"]],
            "subcategories": [["2", "", "", "", "", "Child", "", "", "1"]],
        },
        {"subcategories": []},
    ]
    responses = []
    for doc in docs:
        response = MagicMock()
        response.__enter__.return_value = response
        response.status_code = 200
        response.iter_content.return_value = [json.dumps(doc).encode()]
        responses.append(response)
    with patch("primero.services.openchs_reference.requests.Session") as sessions:
        get = sessions.return_value.__enter__.return_value.get
        get.side_effect = responses
        assert fetch_tree("synthetic", "1")[1]["parent_code"] == "1"
        assert [c.args[0] for c in get.call_args_list] == [
            "https://test.invalid/categories/1",
            "https://test.invalid/categories/2",
        ]
        assert all(c.kwargs["allow_redirects"] is False for c in get.call_args_list)
