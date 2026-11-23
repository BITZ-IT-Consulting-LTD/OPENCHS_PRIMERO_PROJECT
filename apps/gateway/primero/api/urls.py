from django.urls import path, re_path

from . import errors, views

# Inbound API for OPENCHS (System Design Document, section 6). The changed-since feed
# (#40, section 6.4) is not built yet.
urlpatterns = [
    path("health", views.HealthView.as_view(), name="primero-health"),
    path("services", views.ServicesView.as_view(), name="primero-services"),
    path("referrals", views.ReferralsView.as_view(), name="primero-referrals"),
    path("referrals/validate", views.ValidateReferralView.as_view(), name="primero-referrals-validate"),
    path("referrals/<str:referral_ref>", views.ReferralDetailView.as_view(), name="primero-referral"),
    path("referrals/<str:referral_ref>/updates", views.UpdatesView.as_view(), name="primero-referral-updates"),
    path("operations/<uuid:operation_id>", views.OperationDetailView.as_view(), name="primero-operation"),
    # Last: any other path under the API answers in the error envelope, also with DEBUG on.
    re_path(r"^.*$", errors.not_found),
]
