"""Lock a user out after repeated failed logins until an admin unlocks it.

Mounted into the webserver container at /custom/lockout and enabled with
PAPERLESS_APPS=lockout (see cloud/docker-compose.cloud.yml).

Django's ``user_login_failed`` signal (fired by the allauth web login and the
DRF API token endpoint) increments a per-user counter in the Django cache.
After MAX_FAILURES the account is deactivated (``is_active = False``), which
blocks login until an admin reactivates it in Django admin or with
``manage.py unlock_user <username>``. A successful login resets the counter.
"""

import logging

from django.apps import AppConfig
from django.core.cache import cache

logger = logging.getLogger("paperless.auth")

MAX_FAILURES = 5
CACHE_PREFIX = "lockout:failures:"


def failure_key(user_id):
    return "%s%s" % (CACHE_PREFIX, user_id)


class LockoutConfig(AppConfig):
    name = "lockout"
    verbose_name = "Login lockout"

    def ready(self):
        from django.contrib.auth.signals import user_logged_in, user_login_failed

        user_login_failed.connect(
            self.on_login_failed, dispatch_uid="lockout.on_login_failed"
        )
        user_logged_in.connect(
            self.on_logged_in, dispatch_uid="lockout.on_logged_in"
        )

    @staticmethod
    def on_login_failed(sender, credentials, request=None, **kwargs):
        # Never let a lockout-side error break the login flow.
        try:
            LockoutConfig._count_failure(credentials)
        except Exception:
            logger.exception("lockout: failed to record a failed login attempt")

    @staticmethod
    def _count_failure(credentials):
        login = ""
        if credentials:
            login = credentials.get("username") or credentials.get("email") or ""
        if not login:
            return

        from django.contrib.auth import get_user_model
        from django.db.models import Q

        User = get_user_model()
        user = (
            User.objects.filter(Q(username__iexact=login) | Q(email__iexact=login))
            .order_by("pk")
            .first()
        )
        if user is None or not user.is_active:
            return

        key = failure_key(user.pk)
        count = (cache.get(key) or 0) + 1
        cache.set(key, count, timeout=None)

        logger.info(
            "lockout: failed login %d/%d for user `%s`",
            count,
            MAX_FAILURES,
            user.username,
        )
        if count >= MAX_FAILURES:
            user.is_active = False
            user.save(update_fields=["is_active"])
            cache.delete(key)
            logger.warning(
                "lockout: user `%s` locked after %d failed login attempts; "
                "reactivate via Django admin or `manage.py unlock_user %s`",
                user.username,
                count,
                user.username,
            )

    @staticmethod
    def on_logged_in(sender, request=None, user=None, **kwargs):
        if user is not None:
            cache.delete(failure_key(user.pk))
