"""Render the project's catalogue template under Django's staff guard, with no project DB."""
import sys
from pathlib import Path
from django.conf import settings

root = Path(sys.argv[1]).resolve()
settings.configure(
    SECRET_KEY="disposable-only", ROOT_URLCONF=__name__, STATIC_URL="/static/",
    ALLOWED_HOSTS=["testserver"], DATABASES={"default":{"ENGINE":"django.db.backends.sqlite3","NAME":":memory:"}},
    INSTALLED_APPS=["unfold","django.contrib.admin","django.contrib.auth","django.contrib.contenttypes",
                    "django.contrib.messages","django.contrib.sessions","django.contrib.humanize"],
    TEMPLATES=[dict(BACKEND="django.template.backends.django.DjangoTemplates", DIRS=[root/"templates"],
                    APP_DIRS=True, OPTIONS=dict(context_processors=["django.template.context_processors.request",
                    "django.contrib.auth.context_processors.auth"]))],
)
import django
django.setup()
from django.contrib import admin
from django.contrib.auth.models import User
from django.shortcuts import render
from django.test import RequestFactory
from django.urls import path

urlpatterns = [path("admin/", admin.site.urls)]
request = RequestFactory().get("/admin/commands/catalogue/")
request.user = User(username="Fixture", is_staff=sys.argv[2]=="staff", is_active=True)
request.session = {}


def catalogue(req):
    return render(req, "admin/commands/catalogue_upload.html", dict(
        request=req, title="Upload Catalogue", site_title="Merrypak Admin",
        site_header="Merrypak Administration", user=req.user, has_permission=True,
        is_nav_sidebar_enabled=False, files=[]))


response = admin.site.admin_view(catalogue)(request)
if response.status_code == 302:
    print("denied")
elif response.status_code == 200:
    sys.stdout.buffer.write(response.content)
else:
    raise RuntimeError("Unexpected status")
