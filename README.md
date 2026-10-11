# AI Art Studio

A one-page Flask app: type a prompt, pick an art style, and it generates an AI image with the OpenAI API. Images are saved to disk and the gallery's metadata (prompt, style, timestamp) lives in Firestore.

## Setup

1. Install dependencies:

```bash
pip install -r requirements.txt
```

2. Open the `.env` file and replace the placeholder with your real OpenAI API key:

```
OPENAI_API_KEY=sk-your-real-key-here
```

Get a key at https://platform.openai.com/api-keys

3. Set up Firebase (used for the gallery's metadata):

   - Go to the [Firebase Console](https://console.firebase.google.com), create a project (or use an existing one).
   - Enable **Firestore Database** for the project: **Build > Firestore Database > Create database**, choose **Standard/Native mode**, pick a location.

     (Firebase *Storage* also exists but now requires the paid Blaze plan, so this app skips it and saves images to local disk instead.)
   - Go to **Project settings > Service accounts > Generate new private key**. This downloads a JSON file.
   - Move that file into this project folder and rename it to `serviceAccountKey.json` (or keep its name and set `FIREBASE_CREDENTIALS_PATH` in `.env` to match).

   `serviceAccountKey.json` is a secret — it's already covered by `.gitignore`, never commit it.

4. Run the app:

```bash
python app.py
```

Open http://127.0.0.1:5000

If Firebase isn't configured yet, the page still loads (with an empty gallery) and shows exactly what's missing.

### Migrating older local images

If you generated art before this app added Firestore, your images are sitting in `static/gallery/` with metadata in `gallery_data.json`. After completing the Firebase setup above, run this once to register them in Firestore (no re-upload needed, the files already live in the right place):

```bash
python migrate_local_gallery_to_firebase.py
```

## How the gallery is stored

- Each generated image is saved to `static/gallery/<id>.png` on disk.
- Its prompt, style, filename, and timestamp are recorded as a document in the **Firestore** `gallery` collection.
- The page reads the gallery from Firestore on every load and serves images as local static files, so the gallery persists across restarts (but stays local to this machine, since the images themselves aren't in the cloud).
- The ✕ button deletes a single piece (Firestore doc + local file); "Clear gallery" wipes everything.

## Files

```
app.py
migrate_local_gallery_to_firebase.py   <- one-time helper, see above
.env                                    <- your API key + Firebase path go here
serviceAccountKey.json                  <- your Firebase service account key (add this yourself)
.gitignore
requirements.txt
static/gallery/                         <- generated: saved PNGs
templates/
  index.html
```

Never commit `.env` or `serviceAccountKey.json`, or share their contents publicly.

## Version control

This project is tracked with Git. Save a restore point with:

```bash
git add -A && git commit -m "describe your change"
```
