"""Remove a paperless-ngx user, explicitly deciding what happens to their data.

Deleting a user through the UI leaves their documents behind with `owner = NULL`,
and ownerless documents are visible to *every* user. That is rarely what you want,
so this script makes the outcome explicit: either hand the documents to someone
else, or purge them (rows + files) before the account disappears.

Run on the VM, in /opt/paperless:

    docker compose exec -T webserver python manage.py shell < delete-user.py -- ...

or (simpler) via the wrapper documented in cloud/README.md.

    # what would happen?
    python delete-user.py --username member

    # hand everything to admin, then delete the account
    python delete-user.py --username member --reassign-to admin --yes

    # delete the account AND its documents/files permanently
    python delete-user.py --username member --purge --yes

Refuses to act without --yes. A superuser needs --allow-superuser as well.
"""

import argparse
import os
import sys

# Running `python script.py` puts the *script* directory on sys.path, not the
# Django project root, so `paperless.settings` would not be importable. Add it.
_SRC = os.environ.get("PAPERLESS_SRC", "/usr/src/paperless/src")
if os.path.isdir(_SRC) and _SRC not in sys.path:
    sys.path.insert(0, _SRC)

import django  # noqa: E402

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "paperless.settings")
django.setup()  # noqa: E402

from django.contrib.auth import get_user_model  # noqa: E402

from documents.models import (  # noqa: E402
    Correspondent,
    Document,
    DocumentType,
    Note,
    ShareLink,
    ShareLinkBundle,
    StoragePath,
    Tag,
)


def human(n: int) -> str:
    return f"{n:,}"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--username", required=True)
    ap.add_argument(
        "--reassign-to",
        help="move the user's documents and labels to this user, then delete",
    )
    ap.add_argument(
        "--purge",
        action="store_true",
        help="permanently delete the user's documents (rows and files) first",
    )
    ap.add_argument(
        "--delete-labels",
        action="store_true",
        help=(
            "with --purge: also delete tags/correspondents/document types/storage "
            "paths owned by the user instead of releasing them to everyone"
        ),
    )
    ap.add_argument("--yes", action="store_true", help="do not prompt")
    ap.add_argument(
        "--allow-superuser",
        action="store_true",
        help="required target is a superuser",
    )
    args = ap.parse_args()

    User = get_user_model()
    try:
        user = User.objects.get(username=args.username)
    except User.DoesNotExist:
        print(f"No such user: {args.username}")
        return 1

    live = Document.objects.filter(owner=user)
    trashed = Document.global_objects.filter(owner=user, deleted_at__isnull=False)
    labels = {
        "tags": Tag.objects.filter(owner=user).count(),
        "correspondents": Correspondent.objects.filter(owner=user).count(),
        "document types": DocumentType.objects.filter(owner=user).count(),
        "storage paths": StoragePath.objects.filter(owner=user).count(),
    }

    print(f"User            : {user.username}")
    print(f"Superuser       : {user.is_superuser}")
    print(f"Live documents  : {human(live.count())}")
    print(f"Trashed documents: {human(trashed.count())}")
    for name, count in labels.items():
        print(f"Owned {name:<15}: {human(count)}")
    print(f"Notes authored  : {human(Note.objects.filter(user=user).count())}")
    print(f"Share links     : {human(ShareLink.objects.filter(owner=user).count())}")
    print(f"Share bundles   : {human(ShareLinkBundle.objects.filter(owner=user).count())}")
    if args.delete_labels and not args.purge:
        print("\n--delete-labels only applies with --purge.")
        return 2

    if args.reassign_to and args.purge:
        print("Choose one of --reassign-to or --purge, not both.")
        return 2
    if not args.reassign_to and not args.purge:
        print(
            "\nNo action taken. Re-run with --reassign-to <user> or --purge "
            "to say what should happen to the data."
        )
        return 0
    if user.is_superuser and not args.allow_superuser:
        print(
            "\nRefusing to delete a superuser without --allow-superuser "
            "(you can lock yourself out)."
        )
        return 2
    if not args.yes:
        print("\nRefusing to act without --yes.")
        return 2

    if args.reassign_to:
        try:
            target = User.objects.get(username=args.reassign_to)
        except User.DoesNotExist:
            print(f"No such target user: {args.reassign_to}")
            return 1
        if target.pk == user.pk:
            print("Target and source are the same user.")
            return 2
        moved = Document.global_objects.filter(owner=user).update(owner=target)
        for model in (Tag, Correspondent, DocumentType, StoragePath):
            model.objects.filter(owner=user).update(owner=target)
        print(f"\nReassigned {human(moved)} documents to {target.username}.")

    if args.purge:
        # hard_delete removes the stored files as well as the rows.
        result = Document.global_objects.filter(owner=user).hard_delete()
        print(f"\nPurged {human(result[0])} documents and their files.")

        notes = Note.objects.filter(user=user).delete()[0]
        links = ShareLink.objects.filter(owner=user).delete()[0]
        bundles = ShareLinkBundle.objects.filter(owner=user).delete()[0]
        print(f"Deleted {human(notes)} notes, {human(links)} share links, "
              f"{human(bundles)} share bundles authored by the user.")

    if args.delete_labels:
        removed = 0
        for model in (Tag, Correspondent, DocumentType, StoragePath):
            removed += model.objects.filter(owner=user).delete()[0]
        print(f"Deleted {human(removed)} label records owned by the user.")
    else:
        # Labels are released rather than deleted: other users' documents may
        # reference the same tag/correspondent.
        for model in (Tag, Correspondent, DocumentType, StoragePath):
            model.objects.filter(owner=user).update(owner=None)

    user.delete()
    print(f"Deleted user {user.username}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
