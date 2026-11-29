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

If the page shows an empty 403 error, macOS's AirPlay Receiver is using port 5000. Run `PORT=5001 python app.py` and open http://127.0.0.1:5001 instead.

### Claiming pieces made before accounts existed

Older pieces show "Studio archive" and only admins can edit them. After you create your account, run this once to put your name on all of them:

```bash
python assign_legacy_pieces.py yourusername
```

### Migrating older local images

If you made pieces before images moved into Firestore, run this once. It's safe to re-run, and your local files stay as a backup:

```bash
python migrate_local_gallery_to_firebase.py
```

## Which AI models it uses

Images: `gpt-image-2.6-sunburst` first, then `gpt-image-2.6-flare`, the 2.5 models, `gpt-image-2`, `gpt-image-1.5`, and the older ones (`MODELS` in `app.py`). A model your OpenAI account doesn't have simply fails over to the next. Splitting a collage into layers uses `gpt-5.5` to look at the picture and mark where each element is (`PLANNER_MODELS`), falling back to smaller models. Put `gpt-image-2.6-flare` first in `MODELS` if you want faster, cheaper generations.

## How the gallery is stored

- Each piece's **metadata** (title, prompt, style, date) is a document in the Firestore `gallery` collection.
- Its **image** is stored as a compressed WebP (kept under Firestore's 1 MiB document limit) in the `gallery_images` collection, and served at `/image/<id>`.
- A `usage` collection holds one counter per day, used for the daily generation cap.

## What makes it different

- **Curated exhibitions.** Admins (listed in `ADMIN_USERS`) open the **Curate** page to set the current exhibition's title and statement. It's announced on the home page and at the top of every creation page, and every new work is hung in it and stays in it. Opening the next exhibition starts a new one without moving earlier works. The gallery can be filtered by exhibition.
- **The sketch is kept.** When a piece is made from a drawing, the drawing is stored with it. Open the piece and a slider compares the original sketch with the finished work, so visitors see the human step as well as the result.

## Layers (the Collage Room)

An object compositor, not a stack of full pages. You build a collage from separate layers and place them over each other:

- **One style for every layer.** Pick a style once (all 31 are shown as chips. Nine are collage looks: **Paper Collage** (the default: cut-out vintage photographs, halftone dots, retro palette), Flat Cut-Paper, Botanical Collage, Newsprint & Cut Letters, Surreal Dreamscape, Pop Magazine, Retro Space Age, Punk Zine and Pastel Scrapbook. **Just my prompt** adds no style at all. A "Paper & Process" group adds four more: Layered Paper Sculpture, Paper Cut-Out Illusion, Childhood Abstract and Process Art). Everything you generate, objects and scenes alike, uses it, so the collage stays consistent. You can change it any time.
- **Compose (one prompt, whole picture, split into layers):** the first tab. Type a prompt such as "city" and press Generate. The site paints one cohesive picture in the chosen style, then a vision model lists the separate elements in it (a building, a taxi, the sun). Each element is redrawn on its own transparent layer from that picture, and an empty background is painted behind them, so stacking the layers recreates the picture and every piece can be moved. Untick *Split into layers* for just the picture. It uses one generation for the picture plus one per layer (up to five) and one for the background, and takes a couple of minutes. The whole thing is one undo step.
- **How full:** Compose has a *Clean / Balanced / Full* setting. **Full** is the default: the dense, richly layered collage, made straight from your words with the original Paper Collage look. **Clean** aims for one clear subject with plenty of empty space and only small hints of collage (a torn paper edge, one layered shape, a small halftone patch). **Balanced** adds a few supporting pieces. Clean and Balanced also use an art director step that turns feelings into a symbol or abstract form.
- **From the Create page:** with a collage style selected, the Create page offers *Open it in the layer editor* (on by default for collage styles). It sends your idea and style to the Layers page, which composes it and splits it into layers straight away. The first layer is selected so its opacity, texture, blend and edge are one click away, and the canvas stays in view while you scroll the controls.
- **Inspiration pictures:** add up to three reference images. New objects and scenes borrow their colours, mood and texture (they are not copied). Untick "Use them when making things" to pause them.
- **Your own photos:** the Photo tab adds pictures as layers. Tick "Cut out the main subject" to lift the subject off its background (uses one generation).
- **Make a full collage:** on the Background tab, describe it and press *Make a full collage*. One generation gives a finished mixed-media collage (torn paper, botanical cut-outs, polka-dot circles, printed ephemera), which becomes the backdrop. Add inspiration pictures first to steer it, then build on top with cut-outs, paper and text.
- **Paper:** the Paper tab adds cut-paper shapes (circles, polka dots, arches, half circles, rings, scraps, tape strips) in a retro palette, with paper grain.
- **Text:** the Text tab adds words in ten fonts (serif, display, typewriter, handwriting, marker), with a colour and an optional paper label. Text stays editable: select the layer to change the words, font or colour, and move, turn or resize it like any other layer. Text added after Unify is kept on top of the unified picture instead of being redrawn.
- **Overlap and blend:** layers overlap freely. Each one has a blend mode (Multiply, Screen, Overlay, Soft light) and an edge setting: clean, a paper rim with a shadow, or a torn-paper edge with a shadow.
- **Describe an object:** the model makes a single cut-out on a transparent background (if it can't give real transparency, the white backdrop is knocked out automatically) and crops it to the subject. Optionally choose a view: front, side, three-quarter or from above.
- **Draw a layer:** a drawing pad with Pen, Marker, Spray, Eraser, Line, Rectangle, Ellipse, Fill, Eyedropper and Text, plus colour, size, opacity and fill-shapes controls. The collage shows faintly underneath, and your drawing lands exactly where you draw it. Only what you draw becomes the layer.
- **Describe your drawing to AI:** in the drawing pad, type what it is (for example "a pink bicycle") and press *Make it with AI*. The model finishes your drawing as a cut-out, keeping its shape and pose, in the chosen style, and places it where you drew it. Uses one generation.
- **Cut by hand:** *Cut by hand* (on any layer, or when adding a photo) opens a cutting board. Drag freehand around what you want, or click corners for straight scissor cuts. Options: a torn paper edge with a white fibrous rim (with a roughness slider) and paper texture. The result is a new layer with a soft shadow.
- **Background remover:** select a layer and press *Remove background* (AI, one generation) or *Remove plain backdrop* (free, for plain or white backgrounds).
- **Textures:** every layer has a *Texture* setting with an amount slider: halftone dots (coloured), newsprint (black halftone on cream), paper grain, crumpled paper, film grain, canvas weave, ink speckle, aged paper stains, scan lines and a dot grid. They are live, so you can change or remove them any time. The Background tab adds textured paper backdrops (newsprint, kraft, crumpled paper, graph paper, canvas, halftone dots) and a texture that sits over the whole collage. Like text, a whole-collage texture is applied on top after Unify.
- **Background:** a solid colour, a generated scene, a drawn background, or plain white.
- **Arrange:** drag to move, drag a corner to resize, drag the round handle to turn, plus opacity, flip and forward/back. **Duplicate** a layer with the toolbar button, the ⧉ button on its row, Ctrl/Cmd + D, or by holding Alt while dragging it. Undo and redo cover every change.
- **Flip through layers:** Prev / Next (or the `[` and `]` keys) step through the stack one layer at a time, and **Solo** fades everything else so you can focus.
- **Unify the whole collage (optional):** redraws the arranged collage as one cohesive picture in the chosen style, so drawn and generated layers match. You compare before and after, and if you keep it, your arrangement is saved alongside it for the sketch-beside-result slider.
- **See the layers in the finished work:** when a collage is hung, every layer (background, objects, paper, photos, text, texture) is saved too, each on its own transparent sheet at the position it sits in the piece. In the gallery, open a piece and press *See the layers* to take it apart, bottom layer first. Pieces made before this show no layers. Layers are stored as small WebP files in the `gallery_layers` collection and removed when the piece is deleted. If a collage was unified, the layers show the arrangement it was made from.
- **Tell me what to fix:** under the canvas, type a change in plain words ("make the sun smaller", "remove the dog", "move the balloon left", "make the tower red", "add a lighthouse on the right", "give the background a newsprint texture"). A language model reads your request, looks at the picture and the layer list, and turns it into operations: move, resize, rotate, flip, opacity, blend, edge, texture, forward/back, a texture over the whole collage, or an AI redraw of one layer, a new AI-made layer, or a repainted background (each AI step is one generation). A request that can't be done layer by layer (for example "make it winter") offers to redraw the whole picture as one flat image, which loses the layers. Everything one request does is a single undo step.
- **Save:** the flattened collage is hung in the gallery, labelled "Collage (N objects)".

Making an object, a scene, a cut-out, a composed collage layer, or a unified version counts toward the daily generation limits; drawing and arranging are free. A collage that isn't saved is lost when you leave the page (the browser warns you first).

## Deploying to Render

The site is a Flask app, so it can run on any host. These steps use [Render](https://render.com), which deploys straight from GitHub. `render.yaml` already describes the service.

**Accounts.** Everyone signs in with their own username and password. Passwords are stored hashed in Firestore, and each piece shows who made it. These settings control access:
- `APP_PASSWORD`: the **invite code** needed to create an account. Share it only with people you want to let in. If you leave it unset, anyone with the link can sign up.
- `ADMIN_USERS`: comma-separated usernames (for example `yourname`) who can edit or delete anyone's work and clear the whole collection. Everyone else can only change their own pieces.

**Sign in with Google.** The sign-in page has a "Continue with Google" button. It needs a free OAuth client from Google Cloud (the same project as your Firebase project works):
1. Open https://console.cloud.google.com/apis/credentials and pick your project.
2. If asked, set up the **OAuth consent screen** first: choose **External**, enter an app name and your email, and save.
3. Click **Create credentials → OAuth client ID**, choose **Web application**, and add these **Authorized redirect URIs** (exact match):
   - `http://127.0.0.1:5000/auth/google/callback` (for running locally)
   - `https://YOUR-SITE.onrender.com/auth/google/callback` (your Render address)
4. Copy the **Client ID** and **Client secret** into `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` (in `.env` locally, and in Render's environment).

New Google users choose a public username on their first visit and still need the invite code, so the code protects against Google sign-ups too. Their email is kept private and is never shown on the site. Until the two variables are set, the Google button shows a "not set up yet" message.

**Protect your OpenAI bill.** Every generation spends your credits, so two caps apply:
- `DAILY_LIMIT`: the most successful generations per day across the whole site (default 20, `0` turns the cap off).
- `DAILY_USER_LIMIT`: the most per person per day (default 8). Admins aren't limited by this one.

Steps:

1. Push this repo to GitHub.
2. On Render: **New > Blueprint**, connect the GitHub repo, and apply `render.yaml`.
3. When asked, set the secret values:
   - `OPENAI_API_KEY`: your OpenAI key.
   - `APP_PASSWORD`: your invite code.
   - `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET`: from the Google steps above (optional until you want Google sign-in).
   - `ADMIN_USERS`: your own username (create your account on the site first, then set this and redeploy).
4. Open the new service's **Environment > Secret Files** and add a file named `serviceAccountKey.json`. Paste in the full contents of your Firebase service account key.
5. Deploy. Render gives you a public `https://...onrender.com` link.

Notes:
- The free plan sleeps when idle, so the first visit after a quiet period takes about 30 to 60 seconds.

## Files

```
app.py
templates/ home, gallery, create, layers, sketch, auth, welcome (+ base.html)
render.yaml                             <- Render deployment config
migrate_local_gallery_to_firebase.py    <- one-time helper, see above
assign_legacy_pieces.py                 <- one-time helper: credit old pieces to a user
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
