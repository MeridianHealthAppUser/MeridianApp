from django.urls import path
from .followup_views import CallbackCalledView, CancelledListView, DropoutListView, FollowUpDetailView, HelpRequestResolveView
from .legacy_invite_views import LegacyInviteSendView, LegacyInvitesSendView, LegacyPatientListView

urlpatterns = [
    path('leads/<int:pk>/follow-up/', FollowUpDetailView.as_view(), name='lead-follow-up'),
    path('dropouts/', DropoutListView.as_view(), name='dropouts'),
    path('cancelled-subscriptions/', CancelledListView.as_view(), name='cancelled-subscriptions'),
    path('dropouts/<int:pk>/', FollowUpDetailView.as_view(is_lead=False), name='dropout-detail'),
    path('dropouts/help/<int:pk>/resolve/', HelpRequestResolveView.as_view(), name='help-request-resolve'),
    path('dropouts/calls/<int:pk>/called/', CallbackCalledView.as_view(), name='callback-called'),
    # Legacy patients from Zoho and their invites to the app (care.legacy_invites, 9 Dec 2026).
    path('legacy-patients/', LegacyPatientListView.as_view(), name='legacy-patients'),
    path('legacy-patients/invite/', LegacyInvitesSendView.as_view(), name='legacy-invites-send'),
    path('legacy-patients/<int:pk>/invite/', LegacyInviteSendView.as_view(), name='legacy-invite-send'),
]
