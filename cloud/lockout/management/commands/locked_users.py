"""List locked-out users and pending failed-login counters."""

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management.base import BaseCommand

from lockout.apps import MAX_FAILURES, failure_key


class Command(BaseCommand):
    help = "Show locked users (is_active=False) and pending failed-login counts."

    def handle(self, *args, **options):
        User = get_user_model()

        locked = User.objects.filter(is_active=False).order_by("username")
        if locked:
            self.stdout.write("Locked users (is_active=False):")
            for user in locked:
                self.stdout.write("  %s" % user.username)
        else:
            self.stdout.write("No locked users.")

        pending = []
        for user in User.objects.filter(is_active=True).order_by("username"):
            count = cache.get(failure_key(user.pk)) or 0
            if count:
                pending.append((user.username, count))

        if pending:
            self.stdout.write(
                "Pending failed-login counts (lock after %d):" % MAX_FAILURES
            )
            for username, count in pending:
                self.stdout.write("  %s: %d" % (username, count))
