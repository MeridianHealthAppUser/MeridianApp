"""
URL configuration for config project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/5.2/topics/http/urls/
Examples:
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
from django.contrib import admin
from django.urls import include, path
from django.views.generic import RedirectView

from .health import healthcheck
from .web_app import manifest

urlpatterns = [
    path('health/', healthcheck, name='health'),
    # Adding the app to a phone's home screen (config/web_app.py).
    path('manifest.webmanifest', manifest, name='web-app-manifest'),
    # No home page of its own: the website is the front door, so the app's address opens sign-in.
    path('', RedirectView.as_view(pattern_name='accounts:login'), name='landing'),
    path('accounts/', include('accounts.urls')),
    path('video/', include('video.urls')),
    path('admin/', admin.site.urls),
    path('', include('portal.urls')),
]
