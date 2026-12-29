"""Lock a user out after repeated failed logins until an admin unlocks it.

Mounted into the webserver container at /custom/lockout and enabled with
PAPERLESS_APPS=lockout (see cloud/docker-compose.cloud.yml).

Django's ``user_login_failed`` signal (fired by the allauth web login and the
DRF API token endpoint) increments a per-user counter in the Django cache.
After MAX_FAILURES the account is deactivated (``is_active = False``), which
blocks login until an admin reactivates it in Django admin or with
``manage.py unlock_user <username>``. A successful login resets the counter.

The app also patches paperless's allauth adapter so a locked account gets a
clear message on the login page ("This account is locked ... Ask an
administrator to unlock it.") instead of allauth's temporary "Too many failed
login attempts. Try again later." text.
"""

import logging
import os

from django.apps import AppConfig
from django.conf import settings
from django.core.cache import cache
from django.utils.translation import gettext_lazy as _

logger = logging.getLogger("paperless.auth")

MAX_FAILURES = 5
CACHE_PREFIX = "lockout:failures:"
TEMPLATES_DIR = os.path.join(os.path.dirname(__file__), "templates")

LOCKED_MESSAGE = _(
    "This account is locked after too many failed login attempts. "
    "Ask an administrator to unlock it."
)


def failure_key(user_id):
    return "%s%s" % (CACHE_PREFIX, user_id)


def _find_user(login):
    from django.contrib.auth import get_user_model
    from django.db.models import Q

    User = get_user_model()
    return (
        User.objects.filter(Q(username__iexact=login) | Q(email__iexact=login))
        .order_by("pk")
        .first()
    )


def _patch_allauth_adapter():
    """Make the login page say "locked - ask an administrator" for locked users.

    - Replace allauth's ``too_many_login_attempts`` message (shown once its
      built-in 5-failures/5-minutes limit trips right after our lock).
    - On the login view, raise that message for any attempt on an inactive
      (locked) account - regardless of password or how long ago it locked -
      instead of the generic credentials error or the inactive-account page.
      Other flows (e.g. the `/api/token/` endpoint) are left untouched.
    """
    from paperless.adapter import CustomAccountAdapter

    if getattr(CustomAccountAdapter, "_lockout_patched", False):
        return

    CustomAccountAdapter.error_messages = {
        **CustomAccountAdapter.error_messages,
        "too_many_login_attempts": LOCKED_MESSAGE,
    }

    original_pre_authenticate = CustomAccountAdapter.pre_authenticate

    def pre_authenticate(self, request, **credentials):
        login = credentials.get("username") or credentials.get("email") or ""
        resolver_match = getattr(request, "resolver_match", None)
        view_name = getattr(resolver_match, "view_name", "")
        if login and view_name == "account_login":
            user = _find_user(login)
            if user is not None and not user.is_active:
                raise self.validation_error("too_many_login_attempts")
        return original_pre_authenticate(self, request, **credentials)

    CustomAccountAdapter.pre_authenticate = pre_authenticate
    CustomAccountAdapter._lockout_patched = True


def _add_template_dir():
    """Put our account_inactive.html override ahead of allauth's template."""
    template_dirs = settings.TEMPLATES[0].setdefault("DIRS", [])
    if TEMPLATES_DIR not in template_dirs:
        template_dirs.insert(0, TEMPLATES_DIR)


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
        try:
            _patch_allauth_adapter()
            _add_template_dir()
        except Exception:
            logger.exception("lockout: failed to patch the allauth adapter")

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

        user = _find_user(login)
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
