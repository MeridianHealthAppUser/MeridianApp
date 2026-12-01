"""A login made when its owner booked their first consultation has no password until they choose one, straight
after paying (Dr Czech, 1 Dec 2026). Until then, in that browser, every page leads to choosing it, but for the
screening pages, which may be inside the practice's WordPress page: they send the whole tab on to the portal
themselves (portal.intake_views.PrivateIntakeView.leave_for), and from there it leads here."""

from django.shortcuts import redirect
from django.urls import reverse


class FirstPasswordMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        from .views import FIRST_PASSWORD_SESSION_KEY

        user = getattr(request, 'user', None)
        if (user is not None and user.is_authenticated and request.session.get(FIRST_PASSWORD_SESSION_KEY)
                and not user.has_usable_password()
                and request.path_info not in (reverse('accounts:password-set'), reverse('accounts:logout'))
                and not request.path_info.startswith(reverse('portal:questionnaire'))):
            return redirect('accounts:password-set')
        return self.get_response(request)
