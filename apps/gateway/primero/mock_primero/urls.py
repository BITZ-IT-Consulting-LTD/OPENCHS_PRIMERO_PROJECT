"""Routes of the mock Primero API v2, plus `_scenario`, `_progress` and `_idp` test controls."""

from django.urls import path

from . import views

urlpatterns = [
    path("_scenario", views.ScenarioView.as_view()),
    path("_progress", views.ProgressView.as_view()),
    path("_idp/token", views.IdpTokenView.as_view()),
    path("primero", views.PrimeroInfoView.as_view()),
    path("tokens", views.TokensView.as_view()),
    path("cases", views.CasesView.as_view()),
    path("cases/<uuid:case_id>", views.CaseDetailView.as_view()),
    path("cases/<uuid:case_id>/referrals", views.CaseReferralsView.as_view()),
    path("forms", views.FormsView.as_view()),
    path("lookups", views.LookupsView.as_view()),
    path("locations", views.LocationsView.as_view()),
    path("users/refer-to", views.ReferToView.as_view()),
]
