import base64
import datetime
import io
import os
import urllib.request
import uuid

import firebase_admin
from dotenv import load_dotenv
from firebase_admin import credentials, firestore
from flask import Flask, flash, redirect, render_template, request, session, url_for
from openai import OpenAI
from PIL import Image

load_dotenv()

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", os.urandom(24))

GALLERY_COLLECTION = "gallery"

# Generated images are saved here on disk; only their metadata (prompt,
# style, filename, timestamp) lives in Firestore -- Firebase Storage needs
# a paid Blaze plan, which this app avoids requiring.
GALLERY_DIR = os.path.join(app.root_path, "static", "gallery")
os.makedirs(GALLERY_DIR, exist_ok=True)

# In-progress layered compositions: draft_id -> list of layer dicts.
# Lives only in server memory (reset on restart) -- only the flattened
# result gets saved once the user hits "Save to Gallery".
LAYER_DRAFTS: dict = {}

# Tried in order; the first one your account supports wins.
MODELS = ["gpt-image-1", "gpt-image-1-mini", "dall-e-3", "dall-e-2"]

# Sketch-to-art uses the image edit endpoint, which only the gpt-image
# models support (dall-e-3 has no edit endpoint at all).
SKETCH_MODELS = [m for m in MODELS if m.startswith("gpt-image")]

# Art styles shown in the dropdown: value -> (label, prompt description)
ART_STYLES = {
    "realistic": (
        "Realistic (photo)",
        "Shot on a 35mm DSLR with a 50mm f/1.8 lens. A candid, unposed documentary "
        "photograph -- not a portrait session. Available natural light with real "
        "shadows and slightly blown highlights, shallow depth of field, mild film "
        "grain, subtle motion blur in the hands. The subject has realistic skin "
        "texture: visible pores, stray hairs, uneven skin tone, faint blemishes, "
        "asymmetrical features. Clothes are slightly wrinkled and worn. The "
        "background is an ordinary real-world location with everyday clutter. "
        "Imperfect off-center framing, as if taken quickly",
    ),
    "romanticism": (
        "Romanticism",
        "in the style of 19th-century Romanticism, dramatic sublime landscape, "
        "moody atmospheric lighting, sweeping emotional brushwork, oil on canvas",
    ),
    "renaissance": (
        "Renaissance",
        "in the style of an Italian Renaissance oil painting, chiaroscuro lighting, "
        "rich warm earth tones, balanced classical composition, fine detail",
    ),
    "impressionism": (
        "Impressionism",
        "in the style of Impressionism, loose visible brushstrokes, soft dappled "
        "natural light, luminous pastel color palette",
    ),
    "watercolor": (
        "Watercolor",
        "delicate watercolor painting, soft translucent washes, visible paper "
        "texture, gentle bleeding edges",
    ),
    "anime": (
        "Anime",
        "modern anime illustration, clean bold linework, vivid cel shading, "
        "expressive character design",
    ),
    "pixel": (
        "Pixel Art",
        "retro 16-bit pixel art, crisp limited color palette, chunky pixels, "
        "video game sprite aesthetic",
    ),
    "cartoon": (
        "Cartoon",
        "playful cartoon illustration, bold outlines, bright saturated flat colors, "
        "fun exaggerated proportions",
    ),
    "abstract_expressionism": (
        "Abstract Expressionism",
        "in the style of Abstract Expressionism, bold gestural brushstrokes, "
        "dripped and splattered paint, raw emotional energy, forms abstracted "
        "into mood, color, and movement rather than literal detail",
    ),
    "cubism": (
        "Cubism",
        "in the style of Cubism, fragmented geometric planes, multiple "
        "simultaneous viewpoints shown at once, muted earthy palette, "
        "angular abstracted forms",
    ),
    "surrealism": (
        "Surrealism",
        "in the style of Surrealism, dreamlike and uncanny, impossible "
        "juxtapositions, melting or distorted forms, hyper-detailed yet "
        "illogical scene",
    ),
    "geometric_abstraction": (
        "Geometric Abstraction",
        "hard-edge geometric abstraction, flat bold color blocks, clean "
        "precise shapes, Bauhaus-inspired composition, no gradients or texture",
    ),
    "psychedelic": (
        "Psychedelic",
        "psychedelic art, swirling kaleidoscopic patterns, vibrant clashing "
        "neon colors, warped optical-illusion distortion, 1960s "
        "concert-poster energy",
    ),
    "glitch": (
        "Glitch Art",
        "digital glitch art, corrupted pixel-sorting artifacts, RGB channel "
        "shift, scan lines and datamoshing, chaotic distorted digital texture",
    ),
    "vaporwave": (
        "Vaporwave",
        "vaporwave aesthetic, pastel pink and cyan neon glow, retro "
        "80s/90s digital grid, glitchy VHS texture, nostalgic dreamlike "
        "digital collage",
    ),
    "low_poly": (
        "Low Poly",
        "low-poly 3D render, faceted geometric polygons, flat shaded "
        "surfaces, minimalist stylized digital sculpture look",
    ),
    "fractal": (
        "Fractal / Generative",
        "algorithmically generated fractal art, infinitely repeating "
        "self-similar patterns, intricate mathematical symmetry, glowing "
        "generative digital texture",
    ),
}

DEFAULT_STYLE = "realistic"

# Groups the style dropdown into sections: section label -> ordered style keys.
STYLE_GROUPS = [
    ("Classic & Painterly", ["realistic", "romanticism", "renaissance", "impressionism", "watercolor"]),
    ("Illustration", ["anime", "pixel", "cartoon"]),
    ("Abstract & Experimental", ["abstract_expressionism", "cubism", "surrealism", "geometric_abstraction", "psychedelic"]),
    ("Digital & Generative", ["glitch", "vaporwave", "low_poly", "fractal"]),
]


def get_client() -> OpenAI:
    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        raise RuntimeError(
            "OPENAI_API_KEY is not set. Put it in the .env file next to app.py."
        )
    return OpenAI(api_key=api_key)


_firebase_initialized = False


def get_firebase_app():
    """Lazily initialize Firebase so a missing config only breaks Firebase
    features, not the whole app (see README for setup steps)."""
    global _firebase_initialized
    if not _firebase_initialized:
        cred_path = os.environ.get("FIREBASE_CREDENTIALS_PATH", "serviceAccountKey.json")
        if not os.path.exists(cred_path):
            raise RuntimeError(
                f"Firebase service account key not found at '{cred_path}'. In the "
                "Firebase Console, go to Project settings > Service accounts > "
                "Generate new private key, save the downloaded JSON in the project "
                "folder, and (if you named it something other than "
                "serviceAccountKey.json) set FIREBASE_CREDENTIALS_PATH in .env."
            )
        cred = credentials.Certificate(cred_path)
        firebase_admin.initialize_app(cred)
        _firebase_initialized = True


def get_db():
    get_firebase_app()
    return firestore.client()


# Appended to every prompt to fight the glossy "obviously AI" look.
ANTI_AI_LOOK = (
    "Avoid a polished, glossy, digitally rendered look. No airbrushed plastic "
    "skin, no perfect symmetry, no exaggerated saturation, no dramatic rim "
    "lighting, no CGI sheen, no centered hero framing, no stock-photo smile. "
    "It should look like something a real person actually captured or painted, "
    "imperfections included."
)


def build_prompt(user_prompt: str, style: str) -> str:
    _, style_desc = ART_STYLES.get(style, ART_STYLES[DEFAULT_STYLE])
    text = f"{user_prompt}. {style_desc}."
    # The anti-glossy-AI-look guidance only makes sense for photos of people;
    # it fights against what anime/pixel/cartoon/etc. styles are going for.
    if style == "realistic":
        text += f" {ANTI_AI_LOOK}"
    return text


def generate_image(user_prompt: str, style: str) -> bytes:
    """Return raw PNG bytes for the generated image, or raise the last error."""
    client = get_client()
    prompt = build_prompt(user_prompt, style)
    failures = []

    for model in MODELS:
        try:
            kwargs = {"model": model, "prompt": prompt, "n": 1, "size": "1024x1024"}
            if model.startswith("gpt-image"):
                # "medium" trades a bit of detail for noticeably faster generation
                # than the default (effectively "high") quality tier.
                kwargs["quality"] = "medium"
            result = client.images.generate(**kwargs)
            item = result.data[0]

            # dall-e models return a URL; gpt-image models return base64.
            if getattr(item, "b64_json", None):
                return base64.b64decode(item.b64_json)
            if getattr(item, "url", None):
                with urllib.request.urlopen(item.url, timeout=30) as resp:
                    return resp.read()

            failures.append(f"{model}: returned no image data")
        except Exception as exc:  # noqa: BLE001
            failures.append(f"{model}: {exc}")
            continue

    raise RuntimeError(
        "None of the image models worked. Details:\n" + "\n".join(failures)
    )


def generate_image_from_sketch(user_prompt: str, style: str, sketch_bytes: bytes) -> bytes:
    """Use the sketch as a visual guide for the image edit endpoint, steered
    by the same style-aware prompt as a normal generation. Returns PNG bytes."""
    client = get_client()
    prompt = build_prompt(user_prompt, style)
    failures = []

    for model in SKETCH_MODELS:
        try:
            sketch_file = io.BytesIO(sketch_bytes)
            sketch_file.name = "sketch.png"
            result = client.images.edit(
                model=model, image=sketch_file, prompt=prompt, n=1,
                size="1024x1024", quality="medium",
            )
            item = result.data[0]

            if getattr(item, "b64_json", None):
                return base64.b64decode(item.b64_json)
            if getattr(item, "url", None):
                with urllib.request.urlopen(item.url, timeout=30) as resp:
                    return resp.read()

            failures.append(f"{model}: returned no image data")
        except Exception as exc:  # noqa: BLE001
            failures.append(f"{model}: {exc}")
            continue

    raise RuntimeError(
        "None of the sketch-capable models worked. Details:\n" + "\n".join(failures)
    )


def load_gallery() -> list:
    db = get_db()
    docs = db.collection(GALLERY_COLLECTION).order_by(
        "created", direction=firestore.Query.DESCENDING
    ).stream()

    items = []
    for doc in docs:
        data = doc.to_dict()
        data["id"] = doc.id
        data.setdefault("title", data.get("prompt", "Untitled"))
        filename = data.get("filename")
        if filename:
            data["image_url"] = url_for("static", filename=f"gallery/{filename}")
        items.append(data)
    return items


def compose_layers(layers: list) -> bytes:
    """Flatten layers onto a white canvas, newest last so it overlaps
    everything beneath it. Each layer's opacity controls how much of the
    layers below still shows through. Returns PNG bytes."""
    base = None
    for layer in layers:
        img = Image.open(io.BytesIO(layer["image_bytes"])).convert("RGBA")
        opacity = layer.get("opacity", 1.0)
        if opacity < 1.0:
            r, g, b, a = img.split()
            a = a.point(lambda px, o=opacity: int(px * o))
            img = Image.merge("RGBA", (r, g, b, a))
        if base is None:
            base = Image.new("RGBA", img.size, (255, 255, 255, 255))
        elif img.size != base.size:
            img = img.resize(base.size)
        base = Image.alpha_composite(base, img)

    out = io.BytesIO()
    base.convert("RGB").save(out, format="PNG")
    return out.getvalue()


def get_draft_layers() -> list:
    draft_id = session.get("draft_id")
    return LAYER_DRAFTS.get(draft_id, []) if draft_id else []


def get_or_create_draft_id() -> str:
    draft_id = session.get("draft_id")
    if not draft_id or draft_id not in LAYER_DRAFTS:
        draft_id = uuid.uuid4().hex
        session["draft_id"] = draft_id
        LAYER_DRAFTS[draft_id] = []
    return draft_id


@app.route("/", methods=["GET"])
def index():
    try:
        gallery = load_gallery()
        firebase_error = None
    except Exception as exc:  # noqa: BLE001
        gallery = []
        firebase_error = str(exc)

    draft_layers = get_draft_layers()
    draft_preview = None
    if draft_layers:
        composite_bytes = compose_layers(draft_layers)
        draft_preview = "data:image/png;base64," + base64.b64encode(composite_bytes).decode("ascii")

    return render_template(
        "index.html",
        gallery=gallery,
        firebase_error=firebase_error,
        art_styles=ART_STYLES,
        style_groups=STYLE_GROUPS,
        style_descriptions={key: desc for key, (_, desc) in ART_STYLES.items()},
        default_style=DEFAULT_STYLE,
        draft_layers=draft_layers,
        draft_preview=draft_preview,
    )


@app.route("/generate", methods=["POST"])
def generate():
    prompt = request.form.get("prompt", "").strip()
    style = request.form.get("style", DEFAULT_STYLE)
    if style not in ART_STYLES:
        style = DEFAULT_STYLE

    if not prompt:
        flash("Please enter a prompt.", "error")
        return redirect(url_for("index"))

    try:
        image_bytes = generate_image(prompt, style)
    except Exception as exc:  # noqa: BLE001
        flash(f"Could not generate image: {exc}", "error")
        return redirect(url_for("index"))

    filename = f"{uuid.uuid4().hex}.png"
    with open(os.path.join(GALLERY_DIR, filename), "wb") as f:
        f.write(image_bytes)

    try:
        get_db().collection(GALLERY_COLLECTION).add({
            "title": prompt,
            "prompt": prompt,
            "style": style,
            "style_label": ART_STYLES[style][0],
            "filename": filename,
            "created": firestore.SERVER_TIMESTAMP,
            "created_display": datetime.datetime.now().strftime("%b %d, %Y %I:%M %p"),
        })
    except Exception as exc:  # noqa: BLE001
        flash(f"Generated the image but could not save it to Firebase: {exc}", "error")

    return redirect(url_for("index"))


@app.route("/generate-sketch", methods=["POST"])
def generate_sketch():
    prompt = request.form.get("prompt", "").strip()
    style = request.form.get("style", DEFAULT_STYLE)
    if style not in ART_STYLES:
        style = DEFAULT_STYLE
    sketch_data = request.form.get("sketch_data", "")

    if not prompt:
        flash("Please enter a prompt for your sketch.", "error")
        return redirect(url_for("index"))

    if "," not in sketch_data:
        flash("No sketch was captured -- try drawing something first.", "error")
        return redirect(url_for("index"))

    try:
        sketch_bytes = base64.b64decode(sketch_data.split(",", 1)[1])
    except (ValueError, base64.binascii.Error):
        flash("Could not read the sketch. Try again.", "error")
        return redirect(url_for("index"))

    try:
        image_bytes = generate_image_from_sketch(prompt, style, sketch_bytes)
    except Exception as exc:  # noqa: BLE001
        flash(f"Could not generate image from sketch: {exc}", "error")
        return redirect(url_for("index"))

    filename = f"{uuid.uuid4().hex}.png"
    with open(os.path.join(GALLERY_DIR, filename), "wb") as f:
        f.write(image_bytes)

    try:
        get_db().collection(GALLERY_COLLECTION).add({
            "title": prompt,
            "prompt": prompt,
            "style": style,
            "style_label": f"{ART_STYLES[style][0]} (from sketch)",
            "filename": filename,
            "created": firestore.SERVER_TIMESTAMP,
            "created_display": datetime.datetime.now().strftime("%b %d, %Y %I:%M %p"),
        })
    except Exception as exc:  # noqa: BLE001
        flash(f"Generated the image but could not save it to Firebase: {exc}", "error")

    return redirect(url_for("index"))


@app.route("/add-layer", methods=["POST"])
def add_layer():
    prompt = request.form.get("prompt", "").strip()
    style = request.form.get("style", DEFAULT_STYLE)
    if style not in ART_STYLES:
        style = DEFAULT_STYLE

    try:
        opacity = max(10, min(100, int(request.form.get("opacity", 100)))) / 100
    except ValueError:
        opacity = 1.0

    if not prompt:
        flash("Please enter a prompt for the layer.", "error")
        return redirect(url_for("index"))

    try:
        image_bytes = generate_image(prompt, style)
    except Exception as exc:  # noqa: BLE001
        flash(f"Could not generate layer: {exc}", "error")
        return redirect(url_for("index"))

    draft_id = get_or_create_draft_id()
    LAYER_DRAFTS[draft_id].append({
        "image_bytes": image_bytes,
        "opacity": opacity,
        "prompt": prompt,
        "style_label": ART_STYLES[style][0],
    })
    return redirect(url_for("index"))


@app.route("/save-layers", methods=["POST"])
def save_layers():
    layers = get_draft_layers()
    if not layers:
        flash("There are no layers to save yet.", "error")
        return redirect(url_for("index"))

    composite_bytes = compose_layers(layers)
    combined_prompt = " + ".join(layer["prompt"] for layer in layers)

    filename = f"{uuid.uuid4().hex}.png"
    with open(os.path.join(GALLERY_DIR, filename), "wb") as f:
        f.write(composite_bytes)

    try:
        get_db().collection(GALLERY_COLLECTION).add({
            "title": combined_prompt,
            "prompt": combined_prompt,
            "style": "layered",
            "style_label": f"Layered composition ({len(layers)} layers)",
            "filename": filename,
            "created": firestore.SERVER_TIMESTAMP,
            "created_display": datetime.datetime.now().strftime("%b %d, %Y %I:%M %p"),
        })
        LAYER_DRAFTS.pop(session.pop("draft_id", None), None)
    except Exception as exc:  # noqa: BLE001
        flash(f"Could not save the layered piece: {exc}", "error")

    return redirect(url_for("index"))


@app.route("/discard-layers", methods=["POST"])
def discard_layers():
    LAYER_DRAFTS.pop(session.pop("draft_id", None), None)
    return redirect(url_for("index"))


@app.route("/rename/<item_id>", methods=["POST"])
def rename_item(item_id):
    title = request.form.get("title", "").strip() or "Untitled"
    try:
        get_db().collection(GALLERY_COLLECTION).document(item_id).update({"title": title})
    except Exception as exc:  # noqa: BLE001
        flash(f"Could not rename item: {exc}", "error")
    return redirect(url_for("index"))


@app.route("/delete/<item_id>", methods=["POST"])
def delete_item(item_id):
    try:
        db = get_db()
        doc_ref = db.collection(GALLERY_COLLECTION).document(item_id)
        doc = doc_ref.get()
        if doc.exists:
            filename = doc.to_dict().get("filename")
            if filename:
                try:
                    os.remove(os.path.join(GALLERY_DIR, filename))
                except OSError:
                    pass
            doc_ref.delete()
    except Exception as exc:  # noqa: BLE001
        flash(f"Could not delete item: {exc}", "error")
    return redirect(url_for("index"))


@app.route("/clear", methods=["POST"])
def clear_gallery():
    try:
        db = get_db()
        for doc in db.collection(GALLERY_COLLECTION).stream():
            filename = doc.to_dict().get("filename")
            if filename:
                try:
                    os.remove(os.path.join(GALLERY_DIR, filename))
                except OSError:
                    pass
            doc.reference.delete()
    except Exception as exc:  # noqa: BLE001
        flash(f"Could not clear gallery: {exc}", "error")
    return redirect(url_for("index"))


if __name__ == "__main__":
    app.run(debug=True, port=5000)
