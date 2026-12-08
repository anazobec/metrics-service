"""v1 URL routes for the analytics API."""

from django.urls import path, re_path

from apps.analytics.v1 import views

app_name = "analytics_v1"

urlpatterns = [
    path("", views.AnalyticsRootView.as_view(), name="root"),
    # Keep these routes before the one-segment collection route because
    # ``<group>/collect/`` would otherwise be ambiguous with a collector named
    # ``<group>.collect``.
    re_path(
        r"^(?P<group>[^./]+)/(?P<collector>[^./]+)/collect/?$",
        views.CollectorCollectView.as_view(),
        name="collect_slash",
    ),
    re_path(
        r"^(?P<group>[^./]+)/(?P<collector>[^./]+)/?$",
        views.CollectorRowsView.as_view(),
        name="rows_slash",
    ),
    path("<str:collector>/collect/", views.CollectorCollectView.as_view(), name="collect"),
    path("<str:collector>/collect", views.CollectorCollectView.as_view(), name="collect_no_trailing"),
    path("<str:collector>/", views.CollectorRowsView.as_view(), name="rows"),
    path("<str:collector>", views.CollectorRowsView.as_view(), name="rows_no_trailing"),
]
