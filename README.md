# AI Art Studio

A Flask app: type a prompt, pick an art style, and it generates an AI image with the OpenAI API. Three modes: single piece, layered canvas, and sketch + prompt. Everything is saved to a museum-style gallery stored in Firebase Firestore.

## Run it locally

1. Install dependencies:

```bash
pip install -r requirements.txt
```

2. Create a `.env` file next to `app.py`:

```
OPENAI_API_KEY=sk-your-real-key-here
FIREBASE_CREDENTIALS_PATH=serviceAccountKey.json
```

Get an OpenAI key at https://platform.openai.com/api-keys

3. Set up Firebase (the gallery lives here):

   - In the [Firebase Console](https://console.firebase.google.com), create a project and enable **Firestore Database** (**Build > Firestore Database > Create database**, Standard/Native mode).
   - Go to **Project settings > Service accounts > Generate new private key**, and save the downloaded JSON in this folder as `serviceAccountKey.json`.

   (Firebase *Storage* needs the paid Blaze plan, so this app stores images in Firestore instead.)

4. Run:

```bash
python app.py
```

Open http://127.0.0.1:5000

### Migrating older local images

If you made pieces before images moved into Firestore, run this once. It's safe to re-run, and your local files stay as a backup:

```bash
python migrate_local_gallery_to_firebase.py
```

## How the gallery is stored

- Each piece's **metadata** (title, prompt, style, date) is a document in the Firestore `gallery` collection.
- Its **image** is stored as a compressed WebP (kept under Firestore's 1 MiB document limit) in the `gallery_images` collection, and served at `/image/<id>`.
- A `usage` collection holds one counter per day, used for the daily generation cap.

## Deploying to Render

The site is a Flask app, so it can run on any host. These steps use [Render](https://render.com), which deploys straight from GitHub. `render.yaml` already describes the service.

**Protect your OpenAI bill.** Every generation spends your credits, so a deployed site needs both settings below:
- `APP_PASSWORD`: visitors must enter it before they can see anything. If you leave it unset, the site is open to everyone.
- `DAILY_LIMIT`: the most successful generations per day across the whole site (default 20, `0` turns the cap off).

Steps:

1. Push this repo to GitHub.
2. On Render: **New > Blueprint**, connect the GitHub repo, and apply `render.yaml`.
3. When asked, set the secret values:
   - `OPENAI_API_KEY`: your OpenAI key.
   - `APP_PASSWORD`: a long password to share with the people you want to let in.
4. Open the new service's **Environment > Secret Files** and add a file named `serviceAccountKey.json`. Paste in the full contents of your Firebase service account key.
5. Deploy. Render gives you a public `https://...onrender.com` link.

Notes:
- The free plan sleeps when idle, so the first visit after a quiet period takes about 30 to 60 seconds.
- Layered-canvas drafts live in server memory and reset whenever the service restarts. Saved pieces are unaffected.
- The service runs a single worker on purpose, because of those in-memory drafts.

## Files

```
app.py
templates/ gallery, create, layers, sketch, login (+ base.html)
render.yaml                             <- Render deployment config
migrate_local_gallery_to_firebase.py    <- one-time helper, see above
.env                                    <- local secrets (never committed)
serviceAccountKey.json                  <- Firebase key (never committed)
requirements.txt
```

Never commit `.env` or `serviceAccountKey.json`, or share their contents publicly.

## Version control

This project is tracked with Git. Save a restore point with:

```bash
git add -A && git commit -m "describe your change"
```
