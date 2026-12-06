"""Adding the app to a phone's home screen (the proposal's Section 4, Mobile use; James, 28 Nov 2026).

The manifest names the tile Meridian Health and opens sign-in, which takes anyone already signed in to their own home
page, full screen without the browser's bars. The icons (static/images/app-icon-*.png, apple-touch-icon.png) are the
arcs from the practice website's site icon, on white because iPhones turn a see-through background black. A view
rather than a static file, so the icons' addresses are the fingerprinted ones production serves."""

from django.http import JsonResponse
from django.templatetags.static import static
from django.urls import reverse
from django.views.decorators.cache import cache_control
from django.views.decorators.http import require_safe

NAME = 'Meridian Health'
# The colour of the phone's status bar over the app, as base.html's theme-color.
THEME_COLOR = '#1d4a5e'


@require_safe
@cache_control(public=True, max_age=86400)
def manifest(request):
    return JsonResponse({
        'name': NAME,
        'short_name': NAME,
        'id': '/',
        'start_url': reverse('accounts:login'),
        'scope': '/',
        'display': 'standalone',
        'background_color': '#ffffff',
        'theme_color': THEME_COLOR,
        'icons': [
            {'src': static('images/app-icon-192.png'), 'sizes': '192x192', 'type': 'image/png', 'purpose': 'any'},
            {'src': static('images/app-icon-512.png'), 'sizes': '512x512', 'type': 'image/png', 'purpose': 'any'},
            {'src': static('images/app-icon-maskable-512.png'), 'sizes': '512x512', 'type': 'image/png', 'purpose': 'maskable'},
        ],
    }, content_type='application/manifest+json')
