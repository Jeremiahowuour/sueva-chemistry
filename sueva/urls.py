from django.urls import include, path

from sales.admin import owner_admin_site


urlpatterns = [
    path("django-admin/", owner_admin_site.urls),
    path("", include("sales.urls")),
]
