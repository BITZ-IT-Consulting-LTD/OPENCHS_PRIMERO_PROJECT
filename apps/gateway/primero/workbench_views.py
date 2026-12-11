import json

from django.contrib import admin
from django.core.exceptions import PermissionDenied
from django.http import HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.views.decorators.http import require_http_methods

from .client import PrimeroClient
from .client.errors import PrimeroError
from .mapping import drift
from .mapping.config import MappingConfigError
from .mapping.hierarchy import coverage
from .models import MappingDraft, ReferenceSet
from .services import workbench


@require_http_methods(["GET", "POST"])
def index(request):
    if not request.user.has_perm("primero.view_mappingdraft"):
        raise PermissionDenied
    if request.method == "POST":
        if not request.user.has_perm("primero.add_mappingdraft"):
            raise PermissionDenied
        try:
            draft = workbench.start(request.user)
        except MappingConfigError:
            return HttpResponseBadRequest("Activate a valid base mapping first.")
        return redirect("gateway-draft", draft.pk)
    return TemplateResponse(
        request,
        "admin/primero/workbench_list.html",
        {
            **admin.site.each_context(request),
            "title": "Mapping workbench",
            "drafts": MappingDraft.objects.order_by("-pk"),
        },
    )


@require_http_methods(["GET", "POST"])
def detail(request, pk):
    user = request.user
    if not user.has_perm("primero.view_mappingdraft"):
        raise PermissionDenied
    draft = get_object_or_404(MappingDraft, pk=pk)
    error = preview = None
    cfg = workbench.prepared(draft)[0]
    table = request.GET.get("table") or next(iter(cfg.lookups), "")
    if table not in cfg.lookups:
        return HttpResponseBadRequest("Unknown table.")
    if request.method == "POST":
        data = request.POST.copy()
        data["table"] = table
        options = None
        try:
            if data.get("action") == "discover":
                if (
                    not user.has_perm("primero.change_mappingdraft")
                    or user.pk != draft.editor_id
                    or draft.state != "draft"
                ):
                    raise PermissionDenied
                schema, _ = drift.fetch_schema(PrimeroClient.from_settings(), cfg.module_id)
                options = workbench.destination_options(cfg, schema)
            draft, result = workbench.apply(pk, user, data, options)
            if result is None:
                return redirect(request.get_full_path())
            preview = json.dumps(
                {"bodies": result.payload_bundle, "issues": [i.as_dict() for i in result.issues]}, indent=2, default=str
            )
        except MappingConfigError as exc:
            error = "; ".join(exc.problems)
        except PrimeroError:
            error = "Destination schema could not be read."
        draft.refresh_from_db()
        cfg = workbench.prepared(draft)[0]
    rows = coverage(cfg, table)
    codes = [r["code"] for r in rows]
    if request.GET.get("unmapped"):
        rows = [r for r in rows if r["origin"] == "unmapped"]
    response = TemplateResponse(
        request,
        "admin/primero/workbench.html",
        {
            **admin.site.each_context(request),
            "title": f"Mapping draft {pk}",
            "draft": draft,
            "table": table,
            "tables": cfg.lookups,
            "tree": rows,
            "codes": codes,
            "options": draft.options.get(table, {}),
            "sets": ReferenceSet.objects.select_related("source"),
            "editable": draft.editor_id == user.pk
            and draft.state == "draft"
            and user.has_perm("primero.change_mappingdraft"),
            "approvable": draft.state == "submitted" and user.has_perm("primero.approve_mappingdraft"),
            "error": error,
            "preview": preview,
        },
    )
    response["Cache-Control"] = "no-store"
    return response
