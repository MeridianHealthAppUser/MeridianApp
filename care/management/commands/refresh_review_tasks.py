from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management.base import BaseCommand, CommandError

from care.review_automation import refresh_review_tasks, run_daily_review_tasks
from practices.models import Company
from practices.tenancy import enabled_companies


class Command(BaseCommand):
    help = ('Give prescribing doctors a "Treatment review due" task for prescriptions near their review date or end. '
            'With no options it is the daily run (05:00, .do/app.yaml.example) for every enabled practice. '
            'No emails, prescriptions or payments.')

    def add_arguments(self, parser):
        parser.add_argument('--company', help='Exact practice slug (with --actor-email: run as that Super Admin)')
        parser.add_argument('--actor-email', help='An active Super Admin in this practice')
        parser.add_argument('--within-days', type=int, default=30)

    def handle(self, *args, **options):
        if bool(options['company']) != bool(options['actor_email']):
            raise CommandError('Give both --company and --actor-email, or neither for the daily run.')
        if not options['company']:
            for company in enabled_companies():
                try:
                    stats = run_daily_review_tasks(company, within_days=options['within_days'])
                except ValidationError as error:
                    raise CommandError(f'{company.name}: {error}') from error
                self.stdout.write(f'{company.name}: ' + ', '.join(f'{key}={value}' for key, value in stats.items()))
            return
        company = Company.objects.filter(slug=options['company'], is_active=True).first()
        actor = get_user_model().objects.filter(email__iexact=options['actor_email'], is_active=True).first()
        if company is None or actor is None:
            raise CommandError('Choose an active practice and an active Super Admin account.')
        try:
            stats = refresh_review_tasks(company=company, actor=actor, within_days=options['within_days'])
        except (PermissionDenied, ValidationError) as error:
            raise CommandError(str(error)) from error
        self.stdout.write(self.style.SUCCESS('Local review check complete: ' + ', '.join(f'{key}={value}' for key, value in stats.items())))
