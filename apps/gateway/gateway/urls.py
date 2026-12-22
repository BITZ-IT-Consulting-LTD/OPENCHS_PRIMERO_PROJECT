"""Root URL configuration: admin pages, the inbound API, metrics and (outside production) the mock."""

from django.conf import settings
from django.contrib import admin
from django.contrib.staticfiles.urls import staticfiles_urlpatterns
from django.urls import include, path

from primero import workbench_views
from primero.admin_status import mapping_view, status_view
from primero.observability.metrics import metrics_view

urlpatterns = [
    # Before admin.site.urls, which would otherwise read "status" as a model name.
    path("admin/primero/status/", admin.site.admin_view(status_view), name="primero-admin-status"),
    path("admin/primero/mapping/", admin.site.admin_view(mapping_view), name="primero-admin-mapping"),
    path("admin/primero/workbench/", admin.site.admin_view(workbench_views.index), name="gateway-workbench"),
    path("admin/primero/workbench/<int:pk>/", admin.site.admin_view(workbench_views.detail), name="gateway-draft"),
    path(
        "admin/primero/workbench/export/", admin.site.admin_view(workbench_views.export), name="gateway-mapping-export"
    ),
    path(
        "admin/primero/workbench/rollback/",
        admin.site.admin_view(workbench_views.rollback),
        name="gateway-mapping-rollback",
    ),
    path(
        "admin/primero/workbench/<int:pk>/api/",
        admin.site.admin_view(workbench_views.draft_api),
        name="gateway-draft-api",
    ),
    path("admin/", admin.site.urls),
    path("api/primero/v1/", include("primero.api.urls")),
    # Prometheus text format; off unless PRIMERO_METRICS_TOKEN is set (section 14.2).
    path("metrics", metrics_view, name="metrics"),
]

# Fake Primero API v2 for development and contract tests (#45). Refused in production.
if settings.PRIMERO["MOCK_ENABLED"]:
    urlpatterns += [path("mock-primero/api/v2/", include("primero.mock_primero.urls"))]

# The inbound API answers unknown paths and unhandled errors in its own envelope (section 6.2).
handler404 = "primero.api.errors.not_found"
handler500 = "primero.api.errors.server_error"

# Admin stylesheets in local development only (empty unless DEBUG); nginx serves them in deployment.
urlpatterns += staticfiles_urlpatterns()
