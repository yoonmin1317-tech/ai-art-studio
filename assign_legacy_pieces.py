"""
One-time helper: gives pieces made before accounts existed to one user, so
they show "by <username>" and that person can edit them.

    python assign_legacy_pieces.py <username>

The user must already have an account. Safe to re-run.
"""
import sys

from dotenv import load_dotenv

load_dotenv()

from app import GALLERY_COLLECTION, USERS_COLLECTION, get_db  # noqa: E402


def main():
    if len(sys.argv) != 2:
        sys.exit("Usage: python assign_legacy_pieces.py <username>")

    uid = sys.argv[1].strip().lower()
    db = get_db()
    user = db.collection(USERS_COLLECTION).document(uid).get()
    if not user.exists:
        sys.exit(f"No account named {uid!r}. Create it on the site first.")
    display = user.to_dict().get("username", uid)

    count = 0
    for doc in db.collection(GALLERY_COLLECTION).stream():
        if not doc.to_dict().get("creator_id"):
            doc.reference.update({"creator_id": uid, "creator": display})
            count += 1
    print(f"Assigned {count} piece(s) to {display}.")


if __name__ == "__main__":
    main()
