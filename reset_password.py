"""
Set a new password for an existing account. The password is typed at a hidden
prompt, so it never appears on screen or in your shell history.

    python reset_password.py <username>

Run it on your own computer (it uses the Firebase key in this folder).
"""
import getpass
import sys

from dotenv import load_dotenv
from werkzeug.security import generate_password_hash

load_dotenv()

from app import MIN_PASSWORD_LENGTH, USERS_COLLECTION, get_db  # noqa: E402


def main():
    if len(sys.argv) != 2:
        sys.exit("Usage: python reset_password.py <username>")

    uid = sys.argv[1].strip().lower()
    ref = get_db().collection(USERS_COLLECTION).document(uid)
    snap = ref.get()
    if not snap.exists:
        sys.exit(f"No account named {uid!r}.")
    if snap.to_dict().get("google_sub") and not snap.to_dict().get("password_hash"):
        print("Note: this account signs in with Google. Setting a password will also let it sign in with one.")

    password = getpass.getpass("New password: ")
    if len(password) < MIN_PASSWORD_LENGTH:
        sys.exit(f"Passwords need at least {MIN_PASSWORD_LENGTH} characters.")
    if password != getpass.getpass("Type it again: "):
        sys.exit("Those didn't match. Nothing was changed.")

    ref.update({"password_hash": generate_password_hash(password, method="pbkdf2:sha256")})
    print(f"Done. {snap.to_dict().get('username', uid)} can now sign in with the new password.")


if __name__ == "__main__":
    main()
