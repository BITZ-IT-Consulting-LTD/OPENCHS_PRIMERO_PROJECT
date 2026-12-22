"""Mapping workbench admin pages: drafts, value tables, field suggestions, samples, approval,
export and rollback (System Design Document, section 8.3). Staff only; never shows case content.
"""

import base64
import json
from difflib import unified_diff

from django.conf import settings
from django.contrib import admin
from django.core.exceptions import PermissionDenied
from django.http import HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.views.decorators.http import require_http_methods

from .connectors import connector_for
from .connectors.errors import ConnectorError
from .mapping import activation
from .mapping.config import MappingConfigError
from .mapping.hierarchy import coverage_report
from .mapping.transforms import TRANSFORMS
from .models import MappingDraft, ReferenceSet, Route
from .services import workbench
from .services.connection_config import ready_connection
from .services.workbench_fields import discover_fields, field_grid
from .services.workbench_samples import sample_paths

SECTIONS = {
    "tree": "value-mapping",
    "row": "value-mapping",
    "remove_row": "value-mapping",
    "remove_rows": "value-mapping",
    "remove_redundant": "value-mapping",
    "field": "fields",
    "suggest": "fields",
    "dismiss": "fields",
    "sample": "samples",
    "submit": "approval",
    "approve": "approval",
    "reject": "approval",
}


def selected_route(value):
    """The configured (non-legacy) route whose id is the form value, or None for an empty value.

    Any other value raises MappingConfigError.
    """
    if not value:
        return None
    if not (value.isascii() and value.isdecimal() and len(value) < 19):
        raise MappingConfigError(["Choose a configured route."])
    route = Route.objects.select_related("source", "destination").filter(pk=int(value), legacy=False).first()
    if route is None:
        raise MappingConfigError(["Choose a configured route."])
    return route


@require_http_methods(["GET", "POST"])
def index(request):
    """Drafts and routes; a POST (with `add_mappingdraft`) starts a draft for the default mapping or a route."""
    if not request.user.has_perm("primero.view_mappingdraft"):
        raise PermissionDenied
    if request.method == "POST":
        if not request.user.has_perm("primero.add_mappingdraft"):
            raise PermissionDenied
        try:
            draft = workbench.start(request.user, selected_route(request.POST.get("route")))
        except MappingConfigError as exc:
            return HttpResponseBadRequest(" ".join(exc.problems))
        return redirect("gateway-draft", draft.pk)
    return TemplateResponse(
        request,
        "admin/primero/workbench_list.html",
        {
            **admin.site.each_context(request),
            "title": "Mapping workbench",
            "drafts": MappingDraft.objects.select_related("route", "editor").order_by("-pk"),
            "routes": Route.objects.filter(legacy=False)
            .select_related("source", "destination")
            .order_by("source__name", "code"),
        },
    )


@require_http_methods(["GET", "POST"])
def detail(request, pk):
    """Draft page: value tables, fields, suggestions, samples, dry-run preview and the diff against the active mapping.

    A POST applies one workbench action. Discovering a Primero schema is allowed only to the draft's editor,
    with the change permission, while the draft is still a draft. The response is never cached.
    """
    user = request.user
    if not user.has_perm("primero.view_mappingdraft"):
        raise PermissionDenied
    draft = get_object_or_404(MappingDraft, pk=pk)
    error = preview = None
    lookup_trace = []
    try:
        cfg = workbench.prepared(draft)[0]
    except MappingConfigError:
        # For example a pinned reference version that no longer exists: say so instead of a server error.
        return HttpResponseBadRequest("This draft cannot be opened: its mapping or pinned reference tree is invalid.")
    table = request.GET.get("table") or next(iter(cfg.lookups), "")
    if table and table not in cfg.lookups:
        return HttpResponseBadRequest("Unknown table.")
    active = activation.active_pointer(draft.route_id)
    active_yaml = base64.b64decode(workbench.snapshot(active["hash"])["yaml"]).decode("utf-8") if active else ""
    if request.method == "POST":
        data = {**request.POST.dict()}
        data["table"] = table
        if "refsets" in request.POST or data.get("tree_picker"):
            data["refsets"] = request.POST.getlist("refsets")
        if "codes" in request.POST:
            data["codes"] = request.POST.getlist("codes")
        discovery = None
        if file := request.FILES.get("sample_file"):
            data["sample_file"] = file.read(settings.DATA_UPLOAD_MAX_MEMORY_SIZE + 1)
        if file := request.FILES.get("mapping_file"):
            try:
                data["yaml"] = file.read(settings.DATA_UPLOAD_MAX_MEMORY_SIZE + 1).decode("utf-8")
            except UnicodeDecodeError:
                return HttpResponseBadRequest("Mapping file must use UTF-8.")
        try:
            rest_route = draft.route_id and draft.route.destination.connector_type == "rest"
            if data.get("action") == "discover" and not rest_route:
                if (
                    not user.has_perm("primero.change_mappingdraft")
                    or user.pk != draft.editor_id
                    or draft.state != "draft"
                ):
                    raise PermissionDenied
                if not draft.route_id:
                    connector = connector_for()
                else:
                    destination = draft.route.destination
                    connection = ready_connection(destination)
                    if connection is None:
                        raise MappingConfigError(["The route destination is unavailable."])
                    connector = connector_for("primero", client=connection.make_client())
                schema, _ = connector.discover(cfg.module_id)
                discovery = workbench.destination_options(cfg, schema), discover_fields(cfg, schema)
            draft, result = workbench.apply(pk, user, data, discovery)
            if result is None:
                section = SECTIONS.get(data.get("action"))
                return redirect(request.get_full_path() + (f"#{section}" if section else ""))
            lookup_trace = result.lookup_trace
            preview = json.dumps(
                {"bodies": result.payload_bundle, "issues": [i.as_dict() for i in result.issues]}, indent=2, default=str
            )
        except MappingConfigError as exc:
            error = "; ".join(exc.problems)
        except ConnectorError:
            error = "Destination schema could not be read."
        draft.refresh_from_db()
        cfg = workbench.prepared(draft)[0]
    try:
        paths = sample_paths(draft)
    except MappingConfigError as exc:
        paths = {}
        error = error or exc.problems[0]
    report = coverage_report(cfg, table) if table else {"rows": []}
    rows = report["rows"]
    codes = sorted((set(cfg.lookups.get(table, {})) | {r["code"] for r in rows}) - {"*"})
    if request.GET.get("unmapped"):
        rows = [r for r in rows if r["origin"] == "unmapped"]
    attached = cfg.reference_trees.get(table, [])
    sets = ReferenceSet.objects.select_related("source")
    if draft.route_id:
        sets = sets.filter(source_id=draft.route.source_id)
    attachments = {(tree["source"], tree["name"], tree["version"]) for tree in attached}
    attached_versions = {item.pk for item in sets if (item.source.name, item.name, item.version) in attachments}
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
            "report": report,
            "codes": codes,
            "options": draft.options.get(table, {}),
            "sets": sets,
            "attached_versions": attached_versions,
            "inherits": cfg.lookup_options.get(table, {}).get("inherit", True),
            "version": cfg.version,
            "editable": draft.editor_id == user.pk
            and draft.state == "draft"
            and user.has_perm("primero.change_mappingdraft"),
            "approvable": draft.state == "submitted" and user.has_perm("primero.approve_mappingdraft"),
            "error": error,
            "preview": preview,
            "lookup_trace": lookup_trace,
            "diff": "\n".join(
                unified_diff(
                    active_yaml.splitlines(), draft.content.splitlines(), fromfile="active", tofile="draft", lineterm=""
                )
            ),
            "history": list(reversed(activation.history(draft.route_id))),
            "paths": sorted(paths.items()),
            "field_rows": field_grid(draft, cfg),
            "transforms": sorted(t for t in TRANSFORMS if t != "constant"),
            "suggestions": draft.reviews.filter(confirmed_at=None).order_by("table", "source_code"),
        },
    )
    response["Cache-Control"] = "no-store"
    return response


@require_http_methods(["GET"])
def export(request):
    """Download the active mapping of the default mapping or the chosen route as YAML."""
    if not request.user.has_perm("primero.view_mappingdraft"):
        raise PermissionDenied
    try:
        route = selected_route(request.GET.get("route"))
        cfg = activation.active_mapping(route.pk if route else None)
    except MappingConfigError as exc:
        return HttpResponseBadRequest(" ".join(exc.problems))
    response = HttpResponse(base64.b64decode(workbench.snapshot(cfg.hash)["yaml"]), content_type="application/yaml")
    response["Content-Disposition"] = 'attachment; filename="active-mapping.yaml"'
    response["Cache-Control"] = "no-store"
    return response


@require_http_methods(["POST"])
def rollback(request):
    """Make an earlier activated snapshot active again for the default mapping or a route (approve permission)."""
    if not request.user.has_perm("primero.approve_mappingdraft"):
        raise PermissionDenied
    to = request.POST.get("hash", "")
    if len(to) != 64 or any(char not in "0123456789abcdef" for char in to):
        return HttpResponseBadRequest("Choose a previously activated snapshot.")
    try:
        route = selected_route(request.POST.get("route"))
        activation.rollback(by=request.user.get_username(), to=to, route_id=route.pk if route else None)
    except MappingConfigError:
        return HttpResponseBadRequest("The selected historical mapping is unavailable.")
    return redirect("gateway-workbench")


@require_http_methods(["GET", "POST"])
def draft_api(request, pk):
    """JSON form of the draft page: GET reports the draft state; POST applies one action given as string form values."""
    # Django admin's wrapper enforces staff, active account and CSRF.
    user = request.user
    if not user.has_perm("primero.view_mappingdraft"):
        raise PermissionDenied
    draft = get_object_or_404(MappingDraft, pk=pk)
    result = None
    if request.method == "POST":
        try:
            params = json.loads(request.body)
            if not isinstance(params, dict) or not all(isinstance(v, str) for v in params.values()):
                return JsonResponse({"error": "Expected an object of form values."}, status=400)
            draft, result = workbench.apply(pk, user, params)
        except (ValueError, RecursionError):
            return JsonResponse({"error": "Invalid JSON."}, status=400)
        except MappingConfigError as exc:
            return JsonResponse({"issues": exc.problems}, status=400)
    response = JsonResponse(
        {
            "id": draft.pk,
            "state": draft.state,
            "revision": draft.revision,
            "checked": sorted(draft.checked),
            "preview": {"bodies": result.payload_bundle, "issues": [i.as_dict() for i in result.issues]}
            if result is not None
            else None,
        }
    )
    response["Cache-Control"] = "no-store"
    return response
