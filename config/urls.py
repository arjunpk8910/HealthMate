from django.contrib import admin
from django.urls import include, path

from healthmeate.private_media import private_media

urlpatterns = [
    path("media/<path:path>", private_media, name="private_media"),
    path("admin/", admin.site.urls),
    path("", include("healthmeate.urls")),
]

handler404 = "healthmeate.views.custom_404_view"
