from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.shortcuts import render

from care.review_automation import due_authorizations
from practices.models import CompanyMembership

from .clinical_views import StaffClinicalView
from .review_forms import make_review_context
from .compounding_forms import ReviewRunForm


class ReviewCheckView(StaffClinicalView):
    """Settings > Review Reminders (Review Rules until 12 Dec 2026): run the review check by hand (it also runs every
    day at 05:00) and see the prescriptions whose review is due in the next 30 days. The practice review default and the
    category planning rules that were here were never used, and were removed on 11 Dec 2026 (James)."""
    admin_only = True
    nav_section = 'review_rules'
    page_title = 'Review Reminders'
    http_method_names = ('get', 'head', 'options')

    @property
    def can_edit_rules(self):
        return self.membership.role == CompanyMembership.Role.SUPER_ADMIN

    def require_edit(self):
        if not self.can_edit_rules:
            raise PermissionDenied('Only a Super Admin can run the review check.')

    def display(self, request, run_form=None, status=200):
        return render(request, 'portal/treatment_review_rules.html', self.context(
            can_edit_rules=self.can_edit_rules,
            run_form=run_form if run_form is not None else ReviewRunForm(auto_id='run_%s'),
            run_context=request.POST.get('review_context', '') if run_form is not None else make_review_context(request, self.company, 'review-run'),
            due_page=Paginator(due_authorizations(company=self.company), 20).get_page(request.GET.get('due_page')),
        ), status=status)

    def get(self, request):
        return self.display(request)
