from django.urls import path, re_path

from . import screening_views as views

urlpatterns = [
    path('settings/screening-setup/', views.ScreeningOverviewView.as_view(), name='screening-setup'),
    path('settings/screening-setup/versions/<int:number>/', views.ScreeningVersionView.as_view(), name='screening-version'),
    path('settings/screening-setup/draft/start/', views.DraftStartView.as_view(), name='screening-draft-start'),
    path('settings/screening-setup/draft/', views.DraftEditorView.as_view(), name='screening-draft'),
    path('settings/screening-setup/draft/questions/new/', views.QuestionAddView.as_view(), name='screening-question-add'),
    path('settings/screening-setup/draft/questions/<slug:key>/', views.QuestionSaveView.as_view(), name='screening-question-save'),
    path('settings/screening-setup/draft/questions/<slug:key>/retire/', views.QuestionRetireView.as_view(), name='screening-question-retire'),
    path('settings/screening-setup/draft/order/', views.ReorderView.as_view(), name='screening-reorder'),
    path('settings/screening-setup/draft/rules/', views.RulesSaveView.as_view(), name='screening-rules-save'),
    path('settings/screening-setup/draft/publish/', views.PublishView.as_view(), name='screening-publish'),
    path('settings/screening-setup/draft/discard/', views.DiscardView.as_view(), name='screening-discard'),
    path('settings/screening-setup/preview/<int:number>/', views.ScreeningPreviewView.as_view(), name='screening-preview'),
    re_path(r'^settings/screening/(?P<rest>.*)$', views.OldScreeningAddressView.as_view(), name='screening-old-address'),
]
