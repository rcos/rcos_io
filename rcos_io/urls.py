"""rcos_io URL Configuration.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/4.1/topics/http/urls/

Examples
--------
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))

"""

from django.conf import settings
from django.contrib import admin
from django.urls import include, path
from django.views.generic.base import TemplateView
from explorer.urls import urlpatterns as explorer_urlpatterns

from portal.views.admin import explorer_admin_only

explorer_urls = [
    path(
        str(pattern.pattern),
        explorer_admin_only(pattern.callback),
        pattern.default_args,
        name=pattern.name,
    )
    for pattern in explorer_urlpatterns
]

urlpatterns = [
    path(
        "robots.txt",
        TemplateView.as_view(template_name="robots.txt", content_type="text/plain"),
    ),
    path("", include("portal.urls")),
    path("auth/", include("magiclink.urls", namespace="magiclink")),
    path("admin/explorer/", include(explorer_urls)),
    path("admin/", admin.site.urls),
]

if settings.DEBUG:
    urlpatterns += (path("__debug__/", include("debug_toolbar.urls")),)
