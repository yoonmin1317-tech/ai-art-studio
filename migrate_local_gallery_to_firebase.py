"""
One-time helper: registers gallery items generated before the Firestore
switch (from static/gallery/ + gallery_data.json) as Firestore documents,
so they show up in the gallery again. The image files already live in
static/gallery/, right where the app expects them -- nothing to upload.

Run once, after setting up Firebase (see README.md):

    python migrate_local_gallery_to_firebase.py
"""
import json
import os

from dotenv import load_dotenv
from firebase_admin import firestore

from app import ART_STYLES, GALLERY_COLLECTION, GALLERY_DIR, get_db

load_dotenv()

LOCAL_DATA_PATH = "gallery_data.json"


def main():
    if not os.path.exists(LOCAL_DATA_PATH):
        print(f"No {LOCAL_DATA_PATH} found -- nothing to migrate.")
        return

    with open(LOCAL_DATA_PATH, "r") as f:
        items = json.load(f)

    if not items:
        print("Local gallery is empty -- nothing to migrate.")
        return

    db = get_db()
    migrated = 0

    for item in items:
        filename = item.get("filename")
        if not filename or not os.path.exists(os.path.join(GALLERY_DIR, filename)):
            print(f"Skipping {filename!r} -- file not found in static/gallery/.")
            continue

        style = item.get("style", "realistic")
        style_label = ART_STYLES.get(style, ("Realistic (photo)", ""))[0]

        db.collection(GALLERY_COLLECTION).add({
            "title": item.get("prompt", ""),
            "prompt": item.get("prompt", ""),
            "style": style,
            "style_label": style_label,
            "filename": filename,
            # Real server timestamp (so sorting alongside new items works);
            # the original date is kept as text for display only.
            "created": firestore.SERVER_TIMESTAMP,
            "created_display": item.get("created", ""),
        })
        migrated += 1
        print(f"Migrated: {item.get('prompt', '')[:60]!r}")

    print(f"\nDone. Migrated {migrated}/{len(items)} item(s).")
    print(
        "Note: migrated items are timestamped as of right now (for sorting), "
        "but still display their original creation date."
    )


if __name__ == "__main__":
    main()
