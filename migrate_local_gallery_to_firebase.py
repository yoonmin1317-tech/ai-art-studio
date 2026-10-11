"""
One-time helper: moves gallery images that still live as local files
(static/gallery/<filename>.png) into Firestore, so the deployed site can
show them. Local files are left in place as a backup.

Safe to re-run: pieces already migrated are skipped.

    python migrate_local_gallery_to_firebase.py
"""
import os

from dotenv import load_dotenv
from firebase_admin import firestore

load_dotenv()

from app import GALLERY_COLLECTION, GALLERY_DIR, IMAGES_COLLECTION, compress_image, get_db  # noqa: E402


def main():
    db = get_db()
    migrated = skipped = 0

    for doc in db.collection(GALLERY_COLLECTION).stream():
        data = doc.to_dict()
        filename = data.get("filename")
        if not filename:
            continue  # already stored in Firestore

        path = os.path.join(GALLERY_DIR, filename)
        if not os.path.exists(path):
            print(f"Skipping {data.get('title', doc.id)!r}: {filename} not found locally.")
            skipped += 1
            continue

        with open(path, "rb") as f:
            image = compress_image(f.read())

        db.collection(IMAGES_COLLECTION).document(doc.id).set({"data": image})
        doc.reference.update({"filename": firestore.DELETE_FIELD})
        migrated += 1
        print(f"Migrated {data.get('title', doc.id)[:60]!r} ({len(image) // 1024} KB)")

    print(f"\nDone. Migrated {migrated}, skipped {skipped}.")


if __name__ == "__main__":
    main()
