"""Reactivate a user locked out by the lockout app."""

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management.base import BaseCommand, CommandError

from lockout.apps import failure_key


class Command(BaseCommand):
    help = "Unlock a user locked out after repeated failed login attempts."

    def add_arguments(self, parser):
        parser.add_argument("username")

    def handle(self, *args, **options):
        username = options["username"]
        User = get_user_model()
        try:
            user = User.objects.get(username__iexact=username)
        except User.DoesNotExist:
            raise CommandError("No such user: %s" % username)

        cache.delete(failure_key(user.pk))
        if user.is_active:
            self.stdout.write(
                "User `%s` is already active (failure counter cleared)"
                % user.username
            )
            return

        user.is_active = True
        user.save(update_fields=["is_active"])
        self.stdout.write(
            self.style.SUCCESS("Unlocked user `%s`" % user.username)
        )
