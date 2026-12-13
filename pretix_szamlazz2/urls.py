from django.urls import re_path

from .views import DocumentListView, SettingsView, SyncView

urlpatterns = [
    re_path(r"^control/event/(?P<organizer>[^/]+)/(?P<event>[^/]+)/szamlazz/$",
            DocumentListView.as_view(), name="documents"),
    re_path(r"^control/event/(?P<organizer>[^/]+)/(?P<event>[^/]+)/szamlazz/sync/(?P<code>[A-Z0-9]+)/$",
            SyncView.as_view(), name="sync"),
    re_path(r"^control/event/(?P<organizer>[^/]+)/(?P<event>[^/]+)/szamlazz/settings/$",
            SettingsView.as_view(), name="settings"),
]
