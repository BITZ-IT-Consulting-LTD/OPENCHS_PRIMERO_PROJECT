"""Read-only version history and a permission-checked reference import form."""

from pathlib import Path

from django import forms
from django.contrib import admin
from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.urls import path

from .models import ClientCredential, ReferenceSet
from .services.reference_sets import LIMIT, ReferenceError, parse_rows, save_version


class UploadForm(forms.Form):
    """Reference vocabulary upload: the source, the vocabulary name and a CSV or JSON file."""

    source = forms.ModelChoiceField(queryset=ClientCredential.objects.all())
    name = forms.SlugField(max_length=80)
    file = forms.FileField(help_text="CSV or JSON containing code, label and parent_code.")


def preorder(items):
    """Yield reference items parent before children, starting from the roots (empty `parent_code`).

    Children keep their input order. An item whose parent is not in `items` is not yielded.
    """
    children = {}
    for item in items:
        children.setdefault(item.parent_code, []).append(item)
    pending = list(reversed(children.get("", [])))
    while pending:
        item = pending.pop()
        yield item
        pending.extend(reversed(children.get(item.code, [])))


@admin.register(ReferenceSet)
class ReferenceAdmin(admin.ModelAdmin):
    """Reference vocabulary versions, read-only, with a tree view and an upload form."""

    list_display = ("name", "source", "version", "origin", "fetched_at")
    change_list_template = "admin/primero/reference_list.html"
    change_form_template = "admin/primero/reference_detail.html"
    fields = readonly_fields = ("source", "name", "version", "digest", "origin", "fetched_at")
    ordering = ("source", "name", "-version")

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def get_urls(self):
        return [path("upload/", self.admin_site.admin_view(self.upload), name="reference_upload"), *super().get_urls()]

    def change_view(self, request, object_id, form_url="", extra_context=None):
        obj = self.get_object(request, object_id)
        context = (
            {"tree": preorder(obj.items.order_by("code"))} if obj and self.has_view_permission(request, obj) else {}
        )
        return super().change_view(request, object_id, form_url, context)

    def upload(self, request):
        """Import an uploaded vocabulary file as a reference set version; needs `add_referenceset`."""
        if not request.user.has_perm("primero.add_referenceset"):
            raise PermissionDenied
        form = UploadForm(request.POST or None, request.FILES or None)
        if request.method == "POST" and form.is_valid():
            data = form.cleaned_data
            f = data["file"]
            try:
                rows = parse_rows(f.read(LIMIT + 1), Path(f.name).suffix.lower()[1:])
                ref = save_version(data["source"].pk, data["name"], rows, "uploaded")
            except ReferenceError as exc:
                form.add_error("file", str(exc))
            else:
                self.log_addition(request, ref, "Imported reference vocabulary")
                return redirect("admin:primero_referenceset_change", ref.pk)
        return TemplateResponse(
            request,
            "admin/primero/reference_upload.html",
            {**self.admin_site.each_context(request), "title": "Upload a reference tree", "form": form},
        )
