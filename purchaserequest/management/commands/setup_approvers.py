"""Fills the approval levels and the purchasers for the first time: python manage.py setup_approvers

Creates the "salesdirector" user (without a password) if missing. A level that already has someone is left alone,
so running this again never undoes changes made in the admin site.
"""
from django.contrib.auth.models import User
from django.core.management.base import BaseCommand

from purchaserequest.models import ApprovalLevel, Purchaser

DIRECTOR = 'salesdirector'
USERNAMES = {1: [DIRECTOR], 2: ['accounts1', 'accounts2'], 3: ['manager']}
PURCHASERS = {'local': ['rekha'], 'import': ['nihad']}


class Command(BaseCommand):
    help = 'Creates the sales director user and fills the empty purchase request approval levels and purchasers.'

    def handle(self, *args, **options):
        if not User.objects.filter(username__iexact=DIRECTOR).exists():
            User.objects.create_user(DIRECTOR, first_name='Sales', last_name='Director')    # no password yet
            self.stdout.write(f'Created user "{DIRECTOR}". Set its password: python manage.py changepassword {DIRECTOR}')
        for level in ApprovalLevel.objects.all():
            if not level.approvers.exists():
                for username in USERNAMES.get(level.number, []):
                    user = User.objects.filter(username__iexact=username).first()
                    if user:
                        level.approvers.add(user)
                    else:
                        self.stdout.write(self.style.WARNING(f'{level.name}: there is no user "{username}".'))
            names = ', '.join(level.approvers.values_list('username', flat=True)) or 'NOBODY'
            self.stdout.write(f'{level.number}. {level.name}: {names}')

        for purchaser in Purchaser.objects.all():
            if not purchaser.users.exists():
                for username in PURCHASERS.get(purchaser.source, []):
                    user = User.objects.filter(username__iexact=username).first()
                    if user:
                        purchaser.users.add(user)
                    else:
                        self.stdout.write(self.style.WARNING(f'{purchaser}: there is no user "{username}".'))
            names = ', '.join(purchaser.users.values_list('username', flat=True)) or 'NOBODY'
            self.stdout.write(f'{purchaser}: {names}')
