import base64
import datetime
import hashlib
import hmac
import io
import json
import os
import random
import re
import secrets
import time
import urllib.parse
import urllib.request
import uuid

import firebase_admin
import requests
from dotenv import load_dotenv
from firebase_admin import credentials, firestore
from google.api_core.exceptions import AlreadyExists
from google.auth.transport import requests as google_requests
from google.cloud.firestore_v1.base_query import FieldFilter
from google.oauth2 import id_token as google_id_token
from flask import (
    Flask, Response, abort, flash, jsonify, redirect, render_template, request, session, url_for,
)
from openai import OpenAI
from PIL import Image, ImageDraw
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

load_dotenv()

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", os.urandom(24))
if os.environ.get("RENDER"):
    # Render terminates https at its proxy; trust its forwarded headers.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
# Collages and sketches are posted as image data URLs in form fields, which are
# well over Werkzeug's 500 KB default for a form field.
from flask import Request as _FlaskRequest  # noqa: E402


class _BigFormRequest(_FlaskRequest):
    max_form_memory_size = 48 * 1024 * 1024
    max_form_parts = 2000


app.request_class = _BigFormRequest
app.config.update(
    MAX_CONTENT_LENGTH=64 * 1024 * 1024,
    MAX_FORM_MEMORY_SIZE=48 * 1024 * 1024,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    # Render sets RENDER=true and serves over https; locally we use plain http.
    SESSION_COOKIE_SECURE=bool(os.environ.get("RENDER")),
)

# Invite code required to create an account. Leave it unset to allow open
# sign-ups (fine locally; on a public site it lets anyone spend your credits).
APP_PASSWORD = os.environ.get("APP_PASSWORD", "")

# Usernames (comma-separated) allowed to edit/delete anyone's work and to clear
# the whole collection.
ADMIN_USERS = {u.strip().lower() for u in os.environ.get("ADMIN_USERS", "").split(",") if u.strip()}

# Max successful generations per day across the whole site, and per person
# (protects your OpenAI bill). 0 disables a cap. Admins skip the per-person cap.
DAILY_LIMIT = int(os.environ.get("DAILY_LIMIT", "20"))
DAILY_USER_LIMIT = int(os.environ.get("DAILY_USER_LIMIT", "8"))

GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.environ.get("GOOGLE_CLIENT_SECRET", "")
GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"

USERS_COLLECTION = "users"
USERNAME_RE = re.compile(r"^[A-Za-z0-9_-]{3,24}$")
MIN_PASSWORD_LENGTH = 8
MAX_DESCRIPTION_LENGTH = 600

# The curator's current exhibition (theme) lives in one Firestore document.
SETTINGS_COLLECTION = "settings"
EXHIBITION_DOC = "exhibition"
DEFAULT_EXHIBITION = {
    "number": 1,
    "title": "Open Call",
    "statement": "Make anything you like and hang it under your name. The curator will announce a theme soon.",
}
EXHIBITION_CACHE_SECONDS = 60
_exhibition_cache = {"at": 0.0, "value": None}

GALLERY_COLLECTION = "gallery"
IMAGES_COLLECTION = "gallery_images"  # compressed image bytes, one doc per piece
SKETCHES_COLLECTION = "gallery_sketches"  # the drawing a piece was made from
LAYERS_COLLECTION = "gallery_layers"  # one doc per layer of a collage: "<piece id>_<n>"
MAX_LAYERS = 14
USAGE_COLLECTION = "usage"  # one doc per day with a generation counter

# Firestore documents are capped at 1 MiB, so images are stored as WebP and
# shrunk until they fit under this size.
MAX_IMAGE_BYTES = 850_000

# Pieces made before images moved into Firestore live here as local PNGs
# (see migrate_local_gallery_to_firebase.py).
GALLERY_DIR = os.path.join(app.root_path, "static", "gallery")
os.makedirs(GALLERY_DIR, exist_ok=True)

# Tried in order; the first one your account supports wins.
# Newest first; a model this account lacks just fails over to the next one.
MODELS = [
    "gpt-image-2.6-sunburst", "gpt-image-2.6-flare",
    "gpt-image-2.5-sunburst", "gpt-image-2.5-flare",
    "gpt-image-2", "gpt-image-1.5", "gpt-image-1", "gpt-image-1-mini",
    "dall-e-3", "dall-e-2",
]

# Sketch-to-art uses the image edit endpoint, which only the gpt-image
# models support (dall-e-3 has no edit endpoint at all).
SKETCH_MODELS = [m for m in MODELS if m.startswith("gpt-image")]

# Art styles shown in the dropdown: value -> (label, prompt description)
ART_STYLES = {
    "realistic": (
        "Realistic (photo)",
        "Shot on a 35mm DSLR with a 50mm f/1.8 lens. A candid, unposed documentary "
        "photograph. Available natural light with real shadows and slightly "
        "blown highlights, mild film grain, imperfect off-center framing, as if "
        "taken quickly. Show only what the description asks for: never add "
        "people, faces or animals that it does not mention. If a person is "
        "described, give them realistic skin texture (pores, stray hairs, "
        "uneven tone) and slightly wrinkled, worn clothes. Real-world places "
        "have ordinary everyday detail",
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
    "collage": (
        "Paper Collage",
        "surreal mixed-media paper collage built from cut-out vintage photographs "
        "and printed magazine paper, layered over painted paper strips; real "
        "photographic texture on buildings and objects with torn and hand-cut "
        "edges; clouds and shading made of halftone dot patterns; a big flat sun "
        "or moon disc; swirling pink and orange decorative shapes; visible paper "
        "grain, creases and soft shadows between the layers; a warm retro palette "
        "of teal, coral pink, mustard yellow, cream and deep blue",
    ),
    "collage_flat": (
        "Flat Cut-Paper",
        "flat cut-paper collage in the spirit of Matisse cut-outs: bold simple "
        "hand-cut shapes of solid colour paper, organic and geometric forms layered "
        "with crisp edges, subtle paper fibre texture and soft drop shadows, no "
        "photographic elements, a joyful palette of teal, coral, mustard, cream and navy",
    ),
    "collage_botanical": (
        "Botanical Collage",
        "botanical mixed-media collage: vintage engraved plants and cut-out flower "
        "blooms in red and pink, pressed leaves, hand-painted teal and sage paper, "
        "polka-dot paper circles, torn scraps of old ledger and book pages, one "
        "vintage cut-out focal subject, soft shadows between layers, a palette of "
        "teal, red, mustard, blush and cream",
    ),
    "collage_newsprint": (
        "Newsprint & Cut Letters",
        "black-and-white newspaper collage: torn newsprint with tiny columns of "
        "text, coarse halftone photographs, ransom-note style cut-out lettering "
        "shapes, a few bold red or yellow accent shapes, photocopier grain, hard "
        "shadows and high contrast",
    ),
    "collage_surreal": (
        "Surreal Dreamscape",
        "surreal photo collage in the spirit of Dada and Max Ernst: impossible "
        "shifts of scale, vintage engravings and photographs cut out and combined, "
        "floating architecture, giant moons and eyes, doors opening onto skies, "
        "grainy soft light, a muted palette of sepia, teal and rust with sharp cut edges",
    ),
    "collage_pop": (
        "Pop Magazine",
        "pop-art magazine collage: glossy cut-out photographs with thick white "
        "borders, bold neon pink, electric blue and lemon yellow paper shapes, "
        "halftone Ben-Day dots, starbursts and lightning shapes, bright flat "
        "backgrounds, playful and loud",
    ),
    "collage_space": (
        "Retro Space Age",
        "retro space-age paper collage: cut-out vintage rocket, planet and "
        "astronaut photographs on star-speckled midnight blue paper, halftone "
        "nebulae, orange and cream rings and orbit lines, grainy 1960s print "
        "texture and torn edges",
    ),
    "collage_zine": (
        "Punk Zine",
        "punk photocopied zine collage: high-contrast xerox photographs, torn "
        "strips of tape, marker scribbles, rough cut-out shapes, black and white "
        "with one fluorescent accent colour, crumpled paper and photocopier grain",
    ),
    "collage_scrapbook": (
        "Pastel Scrapbook",
        "soft pastel scrapbook collage: cut-out photographs with scalloped edges, "
        "washi tape strips, stickers, pressed flowers, doily and lace paper in "
        "pastel pink, lavender, mint and butter yellow, handwritten-style notes, "
        "gentle shadows, dreamy and nostalgic",
    ),
    "paper_sculpture": (
        "Layered Paper Sculpture",
        "layered paper-cut sculpture: shapes cut from coloured card in several stacked "
        "layers with real physical depth, each layer casting a soft shadow onto the one "
        "below, crisp precise cut edges, a shallow shadow-box relief look, tactile card "
        "texture, soft diffused studio lighting",
    ),
    "paper_illusion": (
        "Paper Cut-Out Illusion",
        "a clever photograph in which a hand holds a sheet of paper carrying a drawn and "
        "cut-out illustration, lined up with the real scene behind it so the paper and the "
        "world merge into one seamless image, real daylight, shallow depth of field",
    ),
    "childhood_abstract": (
        "Childhood Abstract",
        "large expressive abstract acrylic painting in a naive, childlike spirit: a "
        "pale grey-white scraped ground with loose blocks and fragments of cerulean blue, "
        "mustard, lime green, coral red and a little black, thin scribbled pencil and "
        "oil-stick lines wandering across it, shapes that only hint at windows, boats or "
        "houses, drips, scraped and layered paint, visible brush strokes and thick "
        "impasto, raw, unfinished and unplanned, mostly abstract",
    ),
    "process_art": (
        "Process Art",
        "free, joyful process art as made by young children: big gestural paint marks, "
        "finger-painted smears, drips and splatters, sponge and hand prints, scribbled "
        "crayon lines and torn paper pieces glued down, bright primary colours, imperfect "
        "and spontaneous with no planned subject, the evidence of making is the picture",
    ),
    "auto": (
        "Just my prompt",
        "",
    ),
    "fractal": (
        "Fractal / Generative",
        "algorithmically generated fractal art, infinitely repeating "
        "self-similar patterns, intricate mathematical symmetry, glowing "
        "generative digital texture",
    ),
}

DEFAULT_STYLE = "collage"

# One line per style, shown to people. (ART_STYLES holds the long prompt text.)
STYLE_BLURBS = {
    "realistic": "Photographic, natural light, true-to-life detail.",
    "romanticism": "Moody skies and sweeping, dramatic oil paint.",
    "renaissance": "Classical oil painting in warm tones and soft shadow.",
    "impressionism": "Loose brushstrokes and dappled, glowing light.",
    "watercolor": "Soft, see-through washes on textured paper.",
    "anime": "Clean linework and vivid cel shading.",
    "pixel": "Chunky 16-bit sprites with a limited palette.",
    "cartoon": "Bold outlines and bright, playful colour.",
    "abstract_expressionism": "Gestural paint, drips and raw emotion.",
    "cubism": "Fractured planes seen from many angles at once.",
    "surrealism": "Dreamlike scenes where nothing quite adds up.",
    "geometric_abstraction": "Flat colour blocks and crisp, precise shapes.",
    "psychedelic": "Swirling neon patterns and warped optical effects.",
    "glitch": "Corrupted pixels, colour splits and scan lines.",
    "vaporwave": "Pastel neon, retro grids and nostalgic haze.",
    "low_poly": "Faceted polygons with flat, sculpted shading.",
    "fractal": "Endless self-similar patterns that glow.",
    "collage": "Layered cut paper, halftone dots and a warm retro palette.",
    "collage_flat": "Bold hand-cut colour shapes, like Matisse cut-outs.",
    "collage_botanical": "Pressed flowers, old book pages and polka-dot paper.",
    "collage_newsprint": "Torn newsprint, halftone photos and cut-out letters.",
    "collage_surreal": "Dreamlike scale shifts, in the spirit of Dada.",
    "collage_pop": "Glossy cut-outs, neon paper and Ben-Day dots.",
    "collage_space": "Rockets, planets and halftone nebulae on midnight blue.",
    "collage_zine": "Photocopied, taped and scribbled, in black and one neon.",
    "collage_scrapbook": "Pastel paper, washi tape, stickers and pressed flowers.",
    "paper_sculpture": "Stacked cut card with real depth and soft shadows.",
    "paper_illusion": "A hand-held paper cut-out that merges with the real scene.",
    "childhood_abstract": "Big, loose, childlike acrylic: blocks, scribbles and drips.",
    "process_art": "Free paint, prints and torn paper, like a child's studio.",
    "auto": "No style added. It follows your words exactly.",
}

# Optional viewpoint for generated objects.
OBJECT_VIEWS = {
    "front": "seen straight from the front",
    "side": "seen from the side, in profile",
    "three_quarter": "seen from a three-quarter angle",
    "top": "seen from directly above",
}

# Groups the style dropdown into sections: section label -> ordered style keys.
STYLE_GROUPS = [
    ("Collage", ["collage", "collage_flat", "collage_botanical", "collage_newsprint", "collage_surreal", "collage_pop", "collage_space", "collage_zine", "collage_scrapbook"]),
    ("Paper & Process", ["paper_sculpture", "paper_illusion", "childhood_abstract", "process_art"]),
    ("No style", ["auto"]),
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


def compress_image(png_bytes: bytes) -> bytes:
    """Re-encode as WebP, lowering quality (then size) until it fits in Firestore."""
    img = Image.open(io.BytesIO(png_bytes)).convert("RGB")
    for scale in (1.0, 0.85, 0.7):
        work = img if scale == 1.0 else img.resize(
            (int(img.width * scale), int(img.height * scale)), Image.LANCZOS
        )
        for quality in (90, 82, 74, 66):
            buf = io.BytesIO()
            work.save(buf, format="WEBP", quality=quality, method=4)
            if buf.tell() <= MAX_IMAGE_BYTES:
                return buf.getvalue()
    raise RuntimeError("Could not compress the image small enough to store.")


def compress_layer(png_bytes: bytes) -> bytes:
    """A collage layer as a small WebP that keeps transparency."""
    img = Image.open(io.BytesIO(png_bytes)).convert("RGBA")
    img.thumbnail((512, 512), Image.LANCZOS)
    for quality in (82, 70, 55):
        buf = io.BytesIO()
        img.save(buf, format="WEBP", quality=quality, method=4)
        if buf.tell() <= MAX_IMAGE_BYTES:
            return buf.getvalue()
    raise RuntimeError("Could not compress a layer small enough to store.")


def delete_layers(item_id: str, count: int) -> None:
    db = get_db()
    for i in range(max(0, min(int(count or 0), MAX_LAYERS))):
        db.collection(LAYERS_COLLECTION).document(f"{item_id}_{i}").delete()


def get_exhibition() -> dict:
    """The current exhibition (number, title, curator's statement). Cached briefly;
    falls back to a default so pages never fail because of it."""
    now = time.time()
    if _exhibition_cache["value"] is not None and now - _exhibition_cache["at"] < EXHIBITION_CACHE_SECONDS:
        return _exhibition_cache["value"]
    value = dict(DEFAULT_EXHIBITION)
    try:
        snap = get_db().collection(SETTINGS_COLLECTION).document(EXHIBITION_DOC).get()
        if snap.exists:
            data = snap.to_dict()
            value.update({k: data[k] for k in ("number", "title", "statement") if k in data})
    except Exception:  # noqa: BLE001
        pass
    _exhibition_cache.update(at=now, value=value)
    return value


def set_exhibition(number: int, title: str, statement: str) -> None:
    get_db().collection(SETTINGS_COLLECTION).document(EXHIBITION_DOC).set({
        "number": number, "title": title, "statement": statement,
        "updated": firestore.SERVER_TIMESTAMP,
    })
    _exhibition_cache["value"] = None


def save_piece(
    image_bytes: bytes, title: str, prompt: str, style: str, style_label: str,
    description: str = "", sketch_bytes: bytes = None, layers: list = None,
) -> str:
    """Store a finished piece for the signed-in user: image bytes in one doc,
    metadata (including who made it and which exhibition it hangs in) in
    another, and -- for pieces made from a drawing -- the drawing itself so
    visitors can compare the two. Returns the new piece's id."""
    db = get_db()
    data = compress_image(image_bytes)
    exhibition = get_exhibition()
    doc_ref = db.collection(GALLERY_COLLECTION).document()
    db.collection(IMAGES_COLLECTION).document(doc_ref.id).set({"data": data})
    if sketch_bytes:
        db.collection(SKETCHES_COLLECTION).document(doc_ref.id).set({"data": compress_image(sketch_bytes)})
    layers = layers or []
    for i, layer in enumerate(layers):
        db.collection(LAYERS_COLLECTION).document(f"{doc_ref.id}_{i}").set({"data": layer["data"]})
    doc_ref.set({
        "title": title,
        "prompt": prompt,
        "style": style,
        "style_label": style_label,
        "description": description,
        "has_sketch": bool(sketch_bytes),
        "layers": [{"name": l["name"], "kind": l["kind"]} for l in layers],
        "exhibition": exhibition["number"],
        "exhibition_title": exhibition["title"],
        "creator_id": session.get("uid", ""),
        "creator": session.get("display", ""),
        "created": firestore.SERVER_TIMESTAMP,
        "created_display": datetime.datetime.now().strftime("%b %d, %Y %I:%M %p"),
    })
    return doc_ref.id


def _usage_ref():
    today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    return get_db().collection(USAGE_COLLECTION).document(today)


def daily_limit_message(uid: str):
    """Return a user-facing message if today's cap is hit for the site or for
    this person, else None."""
    if DAILY_LIMIT <= 0 and DAILY_USER_LIMIT <= 0:
        return None
    usage = _usage_ref().get().to_dict() or {}
    if DAILY_LIMIT > 0 and usage.get("count", 0) >= DAILY_LIMIT:
        return (
            f"The site's daily limit of {DAILY_LIMIT} generations has been reached. "
            "Please try again tomorrow (resets at midnight UTC)."
        )
    mine = (usage.get("by_user") or {}).get(uid, 0)
    if DAILY_USER_LIMIT > 0 and uid not in ADMIN_USERS and mine >= DAILY_USER_LIMIT:
        return (
            f"You've used your {DAILY_USER_LIMIT} generations for today. "
            "Please come back tomorrow (resets at midnight UTC)."
        )
    return None


def record_generation(uid: str) -> None:
    if DAILY_LIMIT > 0 or DAILY_USER_LIMIT > 0:
        _usage_ref().set(
            {"count": firestore.Increment(1), "by_user": {uid: firestore.Increment(1)}},
            merge=True,
        )


def check_generation_allowed(back: str = "index"):
    """Return a redirect response if generating isn't allowed right now, else None."""
    try:
        message = daily_limit_message(session.get("uid", ""))
    except Exception as exc:  # noqa: BLE001
        flash(f"Could not check the daily usage limit: {exc}", "error")
        return redirect(url_for(back))
    if message:
        flash(message, "error")
        return redirect(url_for(back))
    return None


# ---- accounts ----
_FAILED_ATTEMPTS: dict = {}  # throttle key -> recent failure timestamps (in memory)
MAX_FAILURES = 8
FAILURE_WINDOW = 600  # seconds


def client_ip() -> str:
    forwarded = request.headers.get("X-Forwarded-For", "")
    return (forwarded.split(",")[0].strip() if forwarded else request.remote_addr) or "unknown"


def _recent_failures(key: str) -> list:
    now = time.time()
    recent = [t for t in _FAILED_ATTEMPTS.get(key, []) if now - t < FAILURE_WINDOW]
    _FAILED_ATTEMPTS[key] = recent
    return recent


def throttled(*keys: str) -> bool:
    return any(len(_recent_failures(k)) >= MAX_FAILURES for k in keys)


def record_failure(*keys: str) -> None:
    for k in keys:
        _recent_failures(k).append(time.time())


def current_uid() -> str:
    return session.get("uid", "")


def is_admin() -> bool:
    return current_uid() in ADMIN_USERS


def can_edit(piece: dict) -> bool:
    return bool(current_uid()) and (is_admin() or piece.get("creator_id") == current_uid())


def clean_description(raw: str) -> str:
    return " ".join(raw.split())[:MAX_DESCRIPTION_LENGTH]


@app.context_processor
def inject_globals():
    return {
        "me": session.get("display", ""),
        "my_uid": current_uid(),
        "is_admin": is_admin(),
        "needs_invite": bool(APP_PASSWORD),
        "exhibition": get_exhibition(),
    }


@app.before_request
def require_login():
    if request.endpoint in ("login", "register", "static", "google_start", "google_callback", "welcome") or current_uid():
        return None
    return redirect(url_for("login"))


def start_session(uid: str, display: str) -> None:
    session.clear()  # drop anything left over from a previous user
    session["uid"] = uid
    session["display"] = display


@app.route("/register", methods=["GET", "POST"])
def register():
    error = None
    form = {"username": "", "invite": ""}
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        confirm = request.form.get("confirm", "")
        invite = request.form.get("invite", "")
        form["username"] = username
        ip_key = f"reg:{client_ip()}"

        if throttled(ip_key):
            error = "Too many attempts. Please wait a few minutes and try again."
        elif APP_PASSWORD and not hmac.compare_digest(invite.encode(), APP_PASSWORD.encode()):
            record_failure(ip_key)
            error = "That invite code isn't right."
        elif not USERNAME_RE.match(username):
            error = "Usernames are 3 to 24 characters: letters, numbers, - and _ only."
        elif len(password) < MIN_PASSWORD_LENGTH:
            error = f"Choose a password of at least {MIN_PASSWORD_LENGTH} characters."
        elif password != confirm:
            error = "The two passwords don't match."
        else:
            uid = username.lower()
            try:
                get_db().collection(USERS_COLLECTION).document(uid).create({
                    "username": username,
                    "password_hash": generate_password_hash(password, method="pbkdf2:sha256"),
                    "created": firestore.SERVER_TIMESTAMP,
                })
            except AlreadyExists:
                error = "That username is already taken."
            except Exception as exc:  # noqa: BLE001
                error = f"Could not create the account: {exc}"
            else:
                start_session(uid, username)
                return redirect(url_for("home"))
    return render_template("auth.html", mode="register", error=error, form=form)


@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    form = {"username": ""}
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        form["username"] = username
        uid = username.lower()
        keys = (f"login-ip:{client_ip()}", f"login-user:{uid}")

        if throttled(*keys):
            error = "Too many failed attempts. Please wait a few minutes and try again."
        else:
            try:
                snap = get_db().collection(USERS_COLLECTION).document(uid).get() if USERNAME_RE.match(username) else None
                user = snap.to_dict() if snap is not None and snap.exists else None
            except Exception as exc:  # noqa: BLE001
                user = None
                error = f"Could not reach the account database: {exc}"
            else:
                if user and user.get("password_hash") and check_password_hash(user["password_hash"], password):
                    start_session(uid, user.get("username", username))
                    return redirect(url_for("home"))
                record_failure(*keys)
                if user and not user.get("password_hash"):
                    error = "That account signs in with Google. Use the Google button above."
                else:
                    error = "Incorrect username or password."
    return render_template("auth.html", mode="login", error=error, form=form)


def slugify_username(text: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9_-]+", "-", text).strip("-_")[:20]
    return slug if len(slug) >= 3 else "artist"


@app.route("/auth/google")
def google_start():
    """Send the visitor to Google's consent screen."""
    if not (GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET):
        flash("Google sign-in isn't set up on this site yet.", "error")
        return redirect(url_for("login"))
    state, nonce = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    session["g_state"], session["g_nonce"] = state, nonce
    params = {
        "client_id": GOOGLE_CLIENT_ID,
        "redirect_uri": url_for("google_callback", _external=True),
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "nonce": nonce,
        "prompt": "select_account",
    }
    return redirect(GOOGLE_AUTH_URL + "?" + urllib.parse.urlencode(params))


@app.route("/auth/google/callback")
def google_callback():
    """Google sends the visitor back here with a one-time code."""
    expected_state = session.pop("g_state", None)
    expected_nonce = session.pop("g_nonce", None)

    if request.args.get("error"):
        flash("Google sign-in was cancelled.", "error")
        return redirect(url_for("login"))
    if not expected_state or not hmac.compare_digest(expected_state, request.args.get("state", "")):
        flash("That Google sign-in expired. Please try again.", "error")
        return redirect(url_for("login"))

    try:
        token_resp = requests.post(GOOGLE_TOKEN_URL, data={
            "code": request.args.get("code", ""),
            "client_id": GOOGLE_CLIENT_ID,
            "client_secret": GOOGLE_CLIENT_SECRET,
            "redirect_uri": url_for("google_callback", _external=True),
            "grant_type": "authorization_code",
        }, timeout=15)
        token_resp.raise_for_status()
        info = google_id_token.verify_oauth2_token(
            token_resp.json()["id_token"], google_requests.Request(), GOOGLE_CLIENT_ID
        )
    except Exception as exc:  # noqa: BLE001
        flash(f"Google sign-in failed: {exc}", "error")
        return redirect(url_for("login"))

    if info.get("nonce") != expected_nonce or not info.get("email_verified"):
        flash("Google couldn't verify that account. Please try again.", "error")
        return redirect(url_for("login"))

    sub = info["sub"]
    try:
        existing = next(iter(
            get_db().collection(USERS_COLLECTION)
            .where(filter=FieldFilter("google_sub", "==", sub)).limit(1).stream()
        ), None)
    except Exception as exc:  # noqa: BLE001
        flash(f"Could not reach the account database: {exc}", "error")
        return redirect(url_for("login"))

    if existing:
        start_session(existing.id, existing.to_dict().get("username", existing.id))
        return redirect(url_for("home"))

    # First visit: let them choose a public username (and enter the invite code).
    session["pending_google"] = {
        "sub": sub,
        "email": info.get("email", ""),
        "name": info.get("name") or info.get("given_name") or info.get("email", "").split("@")[0],
    }
    return redirect(url_for("welcome"))


@app.route("/welcome", methods=["GET", "POST"])
def welcome():
    """Finish creating an account for a first-time Google visitor."""
    pending = session.get("pending_google")
    if not pending:
        return redirect(url_for("login"))

    error = None
    username = slugify_username(pending["name"])
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        invite = request.form.get("invite", "")
        ip_key = f"reg:{client_ip()}"
        if throttled(ip_key):
            error = "Too many attempts. Please wait a few minutes and try again."
        elif APP_PASSWORD and not hmac.compare_digest(invite.encode(), APP_PASSWORD.encode()):
            record_failure(ip_key)
            error = "That invite code isn't right."
        elif not USERNAME_RE.match(username):
            error = "Usernames are 3 to 24 characters: letters, numbers, - and _ only."
        else:
            uid = username.lower()
            try:
                get_db().collection(USERS_COLLECTION).document(uid).create({
                    "username": username,
                    "google_sub": pending["sub"],
                    "email": pending["email"],
                    "created": firestore.SERVER_TIMESTAMP,
                })
            except AlreadyExists:
                error = "That username is already taken."
            except Exception as exc:  # noqa: BLE001
                error = f"Could not create the account: {exc}"
            else:
                start_session(uid, username)
                return redirect(url_for("home"))
    return render_template("welcome.html", error=error, username=username, pending=pending)


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("login"))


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
    if not style_desc:  # "Just my prompt": exactly what was typed
        return user_prompt
    if style.startswith("collage"):  # collage styles are always the restrained, clean look unless asked otherwise
        return build_collage_prompt(user_prompt, style, "", DEFAULT_DENSITY)
    text = f"{user_prompt}. {style_desc}. Include only what the description names: do not add people, buildings or scenery it does not mention."
    # The anti-glossy-AI-look guidance only makes sense for photos of people;
    # it fights against what anime/pixel/cartoon/etc. styles are going for.
    if style == "realistic":
        text += f" {ANTI_AI_LOOK}"
    return text


_PEOPLE_WORDS = re.compile(
    r"\b(person|people|man|men|woman|women|boy|girl|child|children|kid|kids|"
    r"crowd|couple|family|figure|figures|human|portrait|face|player|dancer|"
    r"walker|walking|runner|running|king|queen|soldier|someone|character|"
    r"animal|dog|cat|bird|horse|tourist|pedestrian|silhouette)s?\b", re.I)


def build_scene_prompt(user_prompt: str, style: str) -> str:
    """Prompt for a background scene. Image models follow positive wording far
    better than "don't", so unless the description mentions a person or animal
    the scene is described as an unpopulated place."""
    if style == "realistic":
        look = "A realistic photograph with natural light and fine detail"
    else:
        look = ART_STYLES.get(style, ART_STYLES[DEFAULT_STYLE])[1]
    lk = f" {look}." if look else ""
    if _PEOPLE_WORDS.search(user_prompt):
        return (
            f"{user_prompt}.{lk} Show exactly what is described and nothing extra: "
            "no added buildings, scenery or characters beyond what the description names. "
            "No text or watermarks."
        )
    return (
        f"{user_prompt}.{lk} Paint exactly this scene, filling the whole frame, and "
        "keep it unpopulated and uncluttered. Add nothing the description does not name or "
        "clearly imply: no people, faces, animals or characters, and no extra buildings, "
        "roads, objects, plants or landscape features. A simple description gives a simple "
        "picture (a sky is only sky, an empty room is only the room). "
        "No text or watermarks."
    )


def generate_image(user_prompt: str, style: str, prompt=None) -> bytes:
    """Return raw PNG bytes for the generated image, or raise the last error.
    `prompt` replaces the standard style prompt when given."""
    client = get_client()
    prompt = prompt or build_prompt(user_prompt, style)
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
        data.setdefault("description", "")
        data["can_edit"] = can_edit(data)
        # Stable per piece (derived from its id) so a piece keeps the same
        # frame and size as new work is added to the wall.
        h = int(hashlib.md5(doc.id.encode()).hexdigest(), 16)
        data["frame"] = ("black", "white", "oak")[h % 3]
        filename = data.get("filename")
        if filename:  # legacy piece still stored as a local file
            data["image_url"] = url_for("static", filename=f"gallery/{filename}")
        else:
            data["image_url"] = url_for("serve_image", item_id=doc.id)
        if data.get("has_sketch"):
            data["sketch_url"] = url_for("serve_sketch", item_id=doc.id)
        data["layer_list"] = [
            {"name": l.get("name", ""), "kind": l.get("kind", ""), "url": url_for("serve_layer", item_id=doc.id, idx=i)}
            for i, l in enumerate((data.get("layers") or [])[:MAX_LAYERS]) if isinstance(l, dict)
        ]
        items.append(data)
    # Catalogue numbers run oldest -> newest; items are listed newest first.
    for i, data in enumerate(items):
        data["no"] = len(items) - i
        try:
            data["year"] = data["created_display"].split(",")[1].split()[0]
        except (KeyError, IndexError):
            data["year"] = ""
    return items


@app.route("/sketch-image/<item_id>")
def serve_sketch(item_id):
    snap = get_db().collection(SKETCHES_COLLECTION).document(item_id).get()
    if not snap.exists:
        abort(404)
    resp = Response(snap.to_dict()["data"], mimetype="image/webp")
    resp.headers["Cache-Control"] = "private, max-age=31536000, immutable"
    return resp


@app.route("/layer-image/<item_id>/<int:idx>")
def serve_layer(item_id, idx):
    if idx < 0 or idx >= MAX_LAYERS:
        abort(404)
    snap = get_db().collection(LAYERS_COLLECTION).document(f"{item_id}_{idx}").get()
    if not snap.exists:
        abort(404)
    resp = Response(snap.to_dict()["data"], mimetype="image/webp")
    resp.headers["Cache-Control"] = "private, max-age=31536000, immutable"
    return resp


@app.route("/image/<item_id>")
def serve_image(item_id):
    snap = get_db().collection(IMAGES_COLLECTION).document(item_id).get()
    if not snap.exists:
        abort(404)
    resp = Response(snap.to_dict()["data"], mimetype="image/webp")
    resp.headers["Cache-Control"] = "private, max-age=31536000, immutable"
    return resp


@app.route("/", methods=["GET"])
def home():
    try:
        items = load_gallery()
    except Exception:  # noqa: BLE001
        items = []  # the home page still works if Firestore is unreachable
    artists = {i.get("creator_id") for i in items if i.get("creator_id")}
    return render_template("home.html", latest=items[:5], works=len(items), artists=len(artists))


@app.route("/gallery", methods=["GET"])
def index():
    try:
        gallery = load_gallery()
        firebase_error = None
    except Exception as exc:  # noqa: BLE001
        gallery = []
        firebase_error = str(exc)

    ex_param = request.args.get("ex", "").strip()
    ex_sel = int(ex_param) if ex_param.isdigit() else None
    seen: dict = {}
    for g in gallery:
        n = g.get("exhibition")
        if n is not None:
            entry = seen.setdefault(n, {"number": n, "title": g.get("exhibition_title", ""), "count": 0})
            entry["count"] += 1
    exhibitions = sorted(seen.values(), key=lambda e: -e["number"])
    ex_title = seen[ex_sel]["title"] if ex_sel in seen else ""
    if ex_sel is not None:
        gallery = [g for g in gallery if g.get("exhibition") == ex_sel]

    by = request.args.get("by", "").strip().lower()
    total = len(gallery)
    counts: dict = {}
    for g in gallery:
        if g.get("creator_id"):
            entry = counts.setdefault(g["creator_id"], {"id": g["creator_id"], "name": g.get("creator", ""), "count": 0})
            entry["count"] += 1
    artist_index = sorted(counts.values(), key=lambda a: (-a["count"], a["name"].lower()))
    by_name = ""
    if by:
        gallery = [g for g in gallery if g.get("creator_id") == by]
        by_name = gallery[0].get("creator", by) if gallery else by
    return render_template(
        "gallery.html", gallery=gallery, firebase_error=firebase_error,
        by=by, by_name=by_name, total=total, artist_index=artist_index,
        exhibitions=exhibitions, ex_sel=ex_sel, ex_title=ex_title,
    )


def studio_context() -> dict:
    return {
        "art_styles": ART_STYLES,
        "style_groups": STYLE_GROUPS,
        "style_descriptions": STYLE_BLURBS,
        "style_labels": {key: label for key, (label, _) in ART_STYLES.items()},
        "default_style": DEFAULT_STYLE,
    }


@app.route("/create", methods=["GET"])
def create_page():
    return render_template("create.html", **studio_context())


@app.route("/layers", methods=["GET"])
def layers_page():
    return render_template("layers.html", **studio_context())


@app.route("/sketch", methods=["GET"])
def sketch_page():
    return render_template("sketch.html", **studio_context())


@app.route("/generate", methods=["POST"])
def generate():
    prompt = request.form.get("prompt", "").strip()
    style = request.form.get("style", DEFAULT_STYLE)
    if style not in ART_STYLES:
        style = DEFAULT_STYLE

    if not prompt:
        flash("Please enter a prompt.", "error")
        return redirect(url_for("create_page"))

    blocked = check_generation_allowed("create_page")
    if blocked:
        return blocked

    try:
        if style.startswith("collage"):
            image_bytes = generate_image(prompt, style, compose_prompt(prompt, style, "", DEFAULT_DENSITY))
        else:
            image_bytes = generate_image(prompt, style)
    except Exception as exc:  # noqa: BLE001
        flash(f"Could not generate image: {exc}", "error")
        return redirect(url_for("create_page"))

    try:
        record_generation(current_uid())
        save_piece(
            image_bytes, prompt, prompt, style, ART_STYLES[style][0],
            clean_description(request.form.get("description", "")),
        )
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
        return redirect(url_for("sketch_page"))

    if "," not in sketch_data:
        flash("No sketch was captured -- try drawing something first.", "error")
        return redirect(url_for("sketch_page"))

    try:
        sketch_bytes = base64.b64decode(sketch_data.split(",", 1)[1])
    except (ValueError, base64.binascii.Error):
        flash("Could not read the sketch. Try again.", "error")
        return redirect(url_for("sketch_page"))

    blocked = check_generation_allowed("sketch_page")
    if blocked:
        return blocked

    try:
        image_bytes = generate_image_from_sketch(prompt, style, sketch_bytes)
    except Exception as exc:  # noqa: BLE001
        flash(f"Could not generate image from sketch: {exc}", "error")
        return redirect(url_for("sketch_page"))

    try:
        record_generation(current_uid())
        save_piece(
            image_bytes, prompt, prompt, style, f"{ART_STYLES[style][0]} (from sketch)",
            clean_description(request.form.get("description", "")),
            sketch_bytes=sketch_bytes,
        )
    except Exception as exc:  # noqa: BLE001
        flash(f"Generated the image but could not save it to Firebase: {exc}", "error")

    return redirect(url_for("index"))


def cutout(png_bytes: bytes, crop: bool = True) -> bytes:
    """Turn a generated image into a tidy cut-out: knock out a plain white
    backdrop if the model didn't give real transparency, then crop to the
    subject so objects can be placed and resized freely."""
    img = Image.open(io.BytesIO(png_bytes)).convert("RGBA")
    if img.getchannel("A").getextrema()[0] == 255:  # fully opaque: no transparency came back
        w, h = img.size
        for corner in ((0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)):
            if min(img.getpixel(corner)[:3]) >= 225:  # only if that corner really is white-ish
                ImageDraw.floodfill(img, corner, (255, 255, 255, 0), thresh=40)
    bbox = img.getchannel("A").point(lambda v: 255 if v > 12 else 0).getbbox()
    if not bbox:
        raise RuntimeError("The model returned an empty image. Try describing the object differently.")
    pad = 6
    box = (max(0, bbox[0] - pad), max(0, bbox[1] - pad), min(img.width, bbox[2] + pad), min(img.height, bbox[3] + pad))
    if crop:
        img = img.crop(box)
    out = io.BytesIO()
    img.save(out, format="PNG", optimize=True)
    return out.getvalue()


MAX_REFS = 3
REF_NOTE = (
    "Use the attached picture(s) only as inspiration for colour palette, mood, "
    "texture and composition. Do not copy them, and do not reproduce any real "
    "person or existing artwork from them."
)


def parse_refs(raw) -> list:
    """Inspiration / photo uploads from the editor: up to MAX_REFS image data
    URLs, each re-encoded as a bounded PNG. Returns a list of PNG byte strings."""
    out = []
    if not isinstance(raw, list):
        return out
    for item in raw[:MAX_REFS]:
        if not isinstance(item, str) or "," not in item:
            continue
        try:
            img = Image.open(io.BytesIO(_data_url_bytes(item, 8_000_000)))
            img = img.convert("RGBA")
            img.thumbnail((1024, 1024))
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            out.append(buf.getvalue())
        except Exception:  # noqa: BLE001
            continue
    return out


def _model_image(client, model: str, prompt: str, refs, **extra) -> bytes:
    """One image from `model`: an edit guided by `refs` when given, otherwise a
    plain generation. Returns the raw image bytes."""
    kwargs = {"model": model, "prompt": prompt, "n": 1, "size": "1024x1024", "quality": "medium"}
    kwargs.update(extra)
    if refs:
        files = []
        for i, data in enumerate(refs):
            f = io.BytesIO(data)
            f.name = f"reference{i + 1}.png"
            files.append(f)
        item = client.images.edit(image=files if len(files) > 1 else files[0], **kwargs).data[0]
    else:
        item = client.images.generate(**kwargs).data[0]
    if getattr(item, "b64_json", None):
        return base64.b64decode(item.b64_json)
    raise RuntimeError("returned no image data")


def _declined(text: str) -> bool:
    return "moderation_blocked" in text or "safety system" in text


DECLINED_MESSAGE = (
    "That request was declined by the image model's safety system. "
    "Try describing it differently (avoid famous characters and real people)."
)


def _isolated(prompt_base: str, refs, what: str, crop: bool = True) -> bytes:
    """Try transparent, then plain-white backdrop, on each capable model."""
    client = get_client()
    attempts = (
        ("transparent", prompt_base + " Transparent background."),
        ("plain", prompt_base + " On a plain pure white background."),
    )
    failures = []
    for model in SKETCH_MODELS:
        for mode, prompt in attempts:
            try:
                extra = {"background": "transparent", "output_format": "png"} if mode == "transparent" else {}
                return cutout(_model_image(client, model, prompt, refs, **extra), crop)
            except Exception as exc:  # noqa: BLE001
                text = str(exc)
                if _declined(text):
                    raise RuntimeError(DECLINED_MESSAGE) from exc
                failures.append(f"{model} ({mode}): {text}")
    raise RuntimeError(f"Could not make {what}. Details:\n" + "\n".join(failures))


def generate_object(user_prompt: str, style: str, view: str = "", refs=None) -> bytes:
    """One isolated object on a transparent background, cropped to the subject.
    `refs` (optional) are inspiration pictures that steer the look."""
    if style == "realistic":
        look = "a realistic photograph with natural light and fine detail"
    else:
        look = ART_STYLES.get(style, ART_STYLES[DEFAULT_STYLE])[1]
    lk = f" {look}." if look else ""
    angle = f" {OBJECT_VIEWS[view].capitalize()}." if view in OBJECT_VIEWS else ""
    base = (
        f"{user_prompt}.{lk}{angle} A single isolated subject, fully visible and centered with empty space "
        "around it. No ground, no shadow, no scenery, no frame, no text."
    )
    if refs:
        base = f"{REF_NOTE} {base}"
    return _isolated(base, refs, "that object")


def generate_from_drawing(user_prompt: str, style: str, refs) -> bytes:
    """A finished object built from the person's own drawing (refs[0]) plus their
    description. Any further refs are inspiration only."""
    if style == "realistic":
        look = "a realistic photograph with natural light and fine detail"
    else:
        look = ART_STYLES.get(style, ART_STYLES[DEFAULT_STYLE])[1]
    lk = f" {look}." if look else ""
    base = (
        "The first attached image is a rough hand drawing. Turn it into a finished "
        f"{user_prompt}, keeping the drawing's shape, pose, proportions and layout.{lk} "
        "A single isolated subject, fully visible and centered with empty space around it. "
        "No ground, no shadow, no scenery, no frame, no text."
    )
    if len(refs) > 1:
        base = ("Use the other attached pictures only as inspiration for colour, mood and texture; "
                "do not copy them. ") + base
    return _isolated(base, refs, "that object")


def cut_out_photo(photo: bytes) -> bytes:
    """Lift the main subject out of an uploaded photo onto transparency."""
    base = (
        "Cut out the main subject of this photo and keep it exactly as it is: same "
        "colours, details and proportions. Remove everything else, including the "
        "background, ground and shadows. Fully visible, centered, with empty space around it."
    )
    return _isolated(base, [photo], "a cut-out")


DENSITIES = ("clean", "balanced", "rich")
DEFAULT_DENSITY = "rich"  # the full, richly layered collage; Clean and Balanced are options
CLEAN_FLAVOR = {
    "collage_flat": "flat hand-cut shapes of solid colour paper",
    "collage_botanical": "a few pressed leaves or a single flower bloom",
    "collage_newsprint": "a scrap of newsprint and a halftone patch, in black and white",
    "collage_surreal": "one surreal shift of scale, in muted sepia and teal",
    "collage_pop": "bold flat neon colour and a small Ben-Day dot patch",
    "collage_space": "midnight blue paper with a few stars and one planet",
    "collage_zine": "high-contrast xerox texture and one strip of tape",
    "collage_scrapbook": "soft pastel paper and one strip of washi tape",
}
CLEAN_COLLAGE_LOOK = (
    "a refined, clean image of a single clear subject with generous negative space, and only subtle hints "
    "of paper collage: a torn or cut paper edge, one layered paper shape, a small halftone patch and fine paper grain"
)
DENSITY_LAYOUT = {
    "clean": (
        "Calm and uncluttered: one clear focal subject with generous empty space around it and at most three "
        "distinct elements. The collage character comes only from a few subtle hints (a torn or cut paper edge, "
        "a single layered paper shape, a small halftone patch, light paper grain). A clean, harmonious image, "
        "not a busy montage."
    ),
    "balanced": (
        "A balanced composition: one clear focal subject, a few supporting elements and real breathing room "
        "around them."
    ),
    "rich": (
        "One cohesive, dense, richly layered composition that fills the whole frame, with many varied elements "
        "(at least five distinct objects) at different scales, and a clear foreground, middle ground and sky or "
        "backdrop."
    ),
}


MEANING_PROMPT = {
    "symbolic": (
        "If the idea is abstract (an emotion or concept), express it through one simple symbolic form as in the art "
        "direction, never the literal objects associated with the word."
    ),
    "abstract": (
        "If the idea is abstract (an emotion or concept), the picture is an abstract composition with no literal "
        "objects, symbols or figures associated with the word."
    ),
}


def build_collage_prompt(user_prompt: str, style: str = "collage", direction: str = "", density: str = DEFAULT_DENSITY, meaning: str = "symbolic") -> str:
    density = density if density in DENSITIES else DEFAULT_DENSITY
    look = ART_STYLES.get(style, ART_STYLES["collage"])[1] or ART_STYLES["collage"][1]
    if density == "clean":
        look = CLEAN_COLLAGE_LOOK + (f"; flavour: {CLEAN_FLAVOR[style]}" if style in CLEAN_FLAVOR else "")
    idea = f"A finished collage-style image of: {user_prompt}."
    if direction:
        idea += f" Art direction: {direction}"
    if density == "rich":
        return (
            f"{idea} Style: {look}. {DENSITY_LAYOUT['rich']} Original artwork; any person shown must not be "
            "a recognizable real person. Tasteful and suitable for all ages: nothing erotic, sensual or "
            "suggestive, and no close-ups of lips or mouths. No text or watermarks."
        )
    return (
        f"{idea} Style: {look}. {DENSITY_LAYOUT[density]} The idea decides the colours, lighting and "
        "backdrop, so follow the art direction rather than any stock look, and avoid stock motifs (sun "
        "discs, swirling ribbons, halftone clouds) unless the idea calls for them. "
        + MEANING_PROMPT.get(meaning, MEANING_PROMPT["symbolic"]) +
        " Any person shown must not be a recognizable real person. Tasteful and suitable for all ages: "
        "nothing erotic, sensual or suggestive, and no close-ups of lips or mouths. No text or watermarks."
    )


def generate_collage(user_prompt: str, refs=None) -> bytes:
    """A whole finished collage in one image, optionally guided by inspiration pictures."""
    prompt = build_collage_prompt(user_prompt)
    if not refs:
        return generate_image(user_prompt, "collage", prompt)
    client = get_client()
    failures = []
    for model in SKETCH_MODELS:
        try:
            return _model_image(client, model, f"{REF_NOTE} {prompt}", refs)
        except Exception as exc:  # noqa: BLE001
            if _declined(str(exc)):
                raise RuntimeError(DECLINED_MESSAGE) from exc
            failures.append(f"{model}: {exc}")
    raise RuntimeError("Could not make that collage. Details:\n" + "\n".join(failures))


def generate_scene(user_prompt: str, style: str, refs=None) -> bytes:
    """A full-page background scene, optionally guided by inspiration pictures."""
    prompt = build_scene_prompt(user_prompt, style)
    if not refs:
        return generate_image(user_prompt, style, prompt)
    client = get_client()
    failures = []
    for model in SKETCH_MODELS:
        try:
            return _model_image(client, model, f"{REF_NOTE} {prompt}", refs)
        except Exception as exc:  # noqa: BLE001
            if _declined(str(exc)):
                raise RuntimeError(DECLINED_MESSAGE) from exc
            failures.append(f"{model}: {exc}")
    raise RuntimeError("Could not make that scene. Details:\n" + "\n".join(failures))


PLANNER_MODELS = ["gpt-5.5", "gpt-4.1", "gpt-4.1-mini", "gpt-4o"]  # strongest first; it must locate things precisely
MAX_ELEMENTS = 5


_PALETTES = [
    "ink black, bone white and one signal red", "dusty rose, sage green and charcoal", "midnight blue, silver and acid yellow",
    "burnt orange, olive and cream", "violet, lime and deep brown", "faded denim blue, tan and brick red",
    "emerald, gold and black", "pale grey, pastel pink and a single cobalt blue", "rust, mustard and forest green",
    "teal, magenta and ivory", "sepia, cream and oxblood", "turquoise, tangerine and navy",
]
_BACKDROPS_CLEAN = [
    "a soft gradient of painted paper", "a plain textured wall", "a calm open field", "soft mist", "still water",
    "an empty horizon", "a single flat colour field with a faint paper grain", "a quiet forest edge",
]
_BACKDROPS = [
    "a night street seen through rain", "a patterned wallpaper room with a torn corner", "a wide empty field under heavy weather",
    "an old map and ledger paper surface", "an ocean or shoreline", "a dark theatre stage", "layered painted colour fields with no scenery",
    "a rooftop skyline at dusk", "a forest of cut paper trees", "a plain studio wall with a single window", "a dense crowd of faint figures",
    "a vast starless sky of crumpled paper",
]
DIRECTOR_COUNT = {
    "clean": "at most two quiet supporting forms (or none), lots of calm empty space and a restrained palette of two or three colours, with the collage character coming only from subtle hints such as a torn paper edge or one layered paper shape",
    "balanced": "two or three supporting elements that carry the feeling, with real breathing room",
    "rich": "three to five supporting elements that carry the feeling",
}
DIRECTOR_MODELS = ["gpt-4.1", "gpt-4.1-mini", "gpt-4o"]


MEANINGS = ("symbolic", "abstract")
MEANING_RULES = {
    "symbolic": (
        "If it is ABSTRACT, the artwork is SEMI-ABSTRACT: choose ONE simple, universal symbolic form that "
        "suggests the idea (for example a loop or spiral that never ends, a chain or knot of paper links, a "
        "hollow or cracked vessel, a staircase leading nowhere, a door left ajar, a tide pulling out, a tangled "
        "thread, a tower of stacked shapes), built from simplified torn and cut paper shapes, with colour, space "
        "and composition adding the feeling. It must be a symbol, never the literal objects tied to the word: for "
        "addiction no pills, bottles, syringes, drinks or cigarettes; for love no hearts, roses or couples; for "
        "anger no fists or explosions. A small simplified figure is allowed only if essential, and never holding "
        "or reaching for such objects. A viewer should sense the idea from the symbol and the mood."
    ),
    "abstract": (
        "If it is ABSTRACT, the artwork must be a fully abstract composition: express the idea through shape, "
        "colour, texture, rhythm, scale, tension, space and the structure of torn and layered paper, with no "
        "literal objects, no symbols and no figures. Do NOT depict the literal things associated with the word "
        "(for addiction no pills, bottles, syringes, drinks, cigarettes or reaching hands; for love no hearts, "
        "roses or couples). A viewer should feel the idea without recognizing any symbol."
    ),
}


def art_direction(user_prompt: str, style: str, mood: str = "", density: str = "clean", meaning: str = "symbolic") -> str:
    """A short art direction for the idea. Concrete ideas (a tree, a city) are depicted plainly;
    abstract ones (an emotion, a concept) become abstract compositions, never the literal objects
    associated with the word. Returns "" if it cannot be made."""
    label = ART_STYLES.get(style, ART_STYLES[DEFAULT_STYLE])[0]
    ask = (
        f'You are the art director for a {label} artwork. The client\'s idea is: "{user_prompt}".'
        + (f' The feeling to aim for: "{mood}".' if mood else "")
        + " First decide whether the idea is CONCRETE (a tree, a city, a person, an animal) or ABSTRACT (an "
        "emotion, a concept, a state of mind). If it is concrete, describe it plainly and beautifully. "
        + MEANING_RULES.get(meaning, MEANING_RULES["symbolic"])
        + " Say: the dominant form and how the pieces relate, "
        + DIRECTOR_COUNT.get(density, DIRECTOR_COUNT["clean"]) + ", the colour palette and lighting that fit "
        "the mood (not necessarily bright or cheerful), and the composition and scale. Keep it tasteful and "
        "suitable for all ages: nothing erotic, sensual or suggestive, no bare bodies, and no gore. Do not "
        "name artists or real people, and do not mention text. 60 to 90 words. Do not state whether the idea is concrete "
        "or abstract. Reply with the direction only."
    )
    # Every picture starts from a different palette and backdrop so they do not all look alike.
    ask += (
        f" Starting point for variety (adapt or ignore it if the mood demands): palette of {random.choice(_PALETTES)}; "
        f"backdrop of {random.choice(_BACKDROPS_CLEAN if density == 'clean' else _BACKDROPS)}. Do not fall back "
        "on stock motifs such as a big sun disc, swirling ribbons or halftone clouds unless the idea truly calls for them."
    )
    client = get_client()
    for model in DIRECTOR_MODELS:
        try:
            resp = client.chat.completions.create(model=model, messages=[{"role": "user", "content": ask}])
            text = " ".join((resp.choices[0].message.content or "").split())
            if text:
                return text[:900]
        except Exception as exc:  # noqa: BLE001
            app.logger.warning("Art direction failed on %s: %s", model, exc)
    return ""


def compose_prompt(user_prompt: str, style: str, direction: str = "", density: str = DEFAULT_DENSITY, meaning: str = "symbolic") -> str:
    """One whole, cohesive picture to split into layers afterwards."""
    if style.startswith("collage"):
        return build_collage_prompt(user_prompt, style, direction, density, meaning)
    text = build_prompt(user_prompt, style)
    if style == "auto":
        return text
    if direction:
        text = f"{user_prompt}. Art direction: {direction} {text[len(user_prompt) + 2:]}"
    layout = {
        "clean": "Calm and uncluttered: one clear focal subject with generous empty space.",
        "balanced": "One clear focal subject with a few supporting elements and some breathing room.",
        "rich": "One cohesive composition that fills the whole frame.",
    }[density if density in DENSITIES else DEFAULT_DENSITY]
    return f"{text} {layout} Tasteful and suitable for all ages: nothing erotic or suggestive."


def plan_layers(image_bytes: bytes) -> list:
    """Ask a vision model which separate things in the picture can be cut out and moved.
    Returns up to MAX_ELEMENTS dicts: name, desc and a box (x, y, w, h as 0-1 fractions),
    ordered furthest back to nearest front. Returns [] if it cannot tell."""
    img = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    img.thumbnail((768, 768))
    # A labelled grid (every 10%) makes the model's positions much more exact.
    grid = ImageDraw.Draw(img, "RGBA")
    for pct in range(10, 100, 10):
        pos = round(pct / 100 * img.width)
        grid.line([(pos, 0), (pos, img.height)], fill=(255, 255, 255, 150), width=1)
        grid.line([(0, pos), (img.width, pos)], fill=(255, 255, 255, 150), width=1)
        for xy in ((pos + 2, 2), (2, pos + 2), (pos + 2, img.height - 14), (img.width - 22, pos + 2)):
            grid.text(xy, str(pct), fill=(255, 255, 0, 255))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    data_url = "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
    instruction = (
        "You are splitting this artwork into layers so each part can be moved separately. "
        "The image has a yellow-labelled grid with a line every 10% (10 to 90) along both axes; read positions "
        "off the grid. "
        f"List up to {MAX_ELEMENTS} distinct foreground elements that could be cut out on their own "
        "(for example a building, a car, the sun, a cloud, a tree, a figure). Skip the plain "
        "background, sky and ground. Order them from furthest back to nearest front. For each give: "
        '"name" (2 to 4 words), "desc" (one sentence with shapes and colours, so it can be redrawn alone), '
        'and a tight bounding box "x","y","w","h" as fractions 0 to 1 of the image width and height '
        "(x, y is the top-left corner). Reply with JSON only: {\"elements\": [...]}."
    )
    client = get_client()
    last = None
    for model in PLANNER_MODELS:
        try:
            resp = client.chat.completions.create(
                model=model, response_format={"type": "json_object"},
                messages=[{"role": "user", "content": [
                    {"type": "text", "text": instruction},
                    {"type": "image_url", "image_url": {"url": data_url}},
                ]}],
            )
            return _clean_plan(json.loads(resp.choices[0].message.content))
        except Exception as exc:  # noqa: BLE001
            last = exc
    app.logger.warning("Layer planner failed: %s", last)
    return []


def _clean_plan(raw) -> list:
    items = raw.get("elements") if isinstance(raw, dict) else None
    out, seen = [], set()
    for e in (items if isinstance(items, list) else []):
        try:
            name = " ".join(str(e.get("name", "")).split())[:40]
            desc = " ".join(str(e.get("desc", "")).split())[:240]
            x, y, w, h = (float(e[k]) for k in ("x", "y", "w", "h"))
        except (AttributeError, KeyError, TypeError, ValueError):
            continue
        x, y = min(max(x, 0.0), 0.98), min(max(y, 0.0), 0.98)
        w, h = min(max(w, 0.0), 1.0 - x), min(max(h, 0.0), 1.0 - y)
        if not name or name.lower() in seen or w < 0.04 or h < 0.04:
            continue
        seen.add(name.lower())
        out.append({"name": name, "desc": desc, "x": round(x, 4), "y": round(y, 4), "w": round(w, 4), "h": round(h, 4)})
        if len(out) >= MAX_ELEMENTS:
            break
    return out


def extract_element(name: str, desc: str, artwork: bytes) -> bytes:
    """One element of a finished artwork, redrawn alone on a transparent background."""
    what = f"{name} ({desc})" if desc else name
    base = (
        f"The attached image is a finished artwork. Extract only the {what} from it as one separate "
        "cut-out. Redraw it complete, even where other things cover it, exactly as it looks in the "
        "artwork: same shapes, colours, texture and style. Keep it exactly where it is in the "
        "artwork: the same position, size and angle in the frame. Show nothing else, no ground, "
        "no shadow, no text."
    )
    return _isolated(base, [artwork], f"the {name}", crop=False)


def redraw_element(name: str, change: str, artwork: bytes) -> bytes:
    """One element of the artwork redrawn alone, with a requested change applied."""
    base = (
        f"The attached image is a finished artwork. Take only the {name} from it and redraw it as one separate "
        f"cut-out with this change applied: {change}. Keep its shape, style, texture, and its position and size in "
        "the frame; everything about it that the change does not mention stays the same. Show nothing else, no "
        "ground, no shadow, no text."
    )
    return _isolated(base, [artwork], f"the {name}", crop=False)


def revise_whole(change: str, artwork: bytes) -> bytes:
    """Redraw a whole picture with one change, keeping everything else the same."""
    client = get_client()
    prompt = (
        "The attached image is a finished artwork. Apply this change and keep everything else exactly the same "
        f"(same composition, style, colours and texture unless the change says otherwise): {change}. "
        "No text or watermarks."
    )
    failures = []
    for model in SKETCH_MODELS:
        try:
            return _model_image(client, model, prompt, [artwork])
        except Exception as exc:  # noqa: BLE001
            if _declined(str(exc)):
                raise RuntimeError(DECLINED_MESSAGE) from exc
            failures.append(f"{model}: {exc}")
    raise RuntimeError("Could not make that change. Details:\n" + "\n".join(failures))


def make_backdrop(names: list, artwork: bytes) -> bytes:
    """The artwork with the listed elements removed and the scenery behind them filled in."""
    client = get_client()
    gone = "; ".join(names)
    prompt = (
        "The attached image is a finished artwork. Recreate it exactly, but remove these elements "
        f"completely: {gone}. Fill in what would naturally be behind them so the scene is complete. "
        "Keep everything else identical: same style, colours, texture and composition. Add nothing new. "
        "No text or watermarks."
    ) if names else "Recreate the attached image exactly, with the same style, colours, texture and composition."
    failures = []
    for model in SKETCH_MODELS:
        try:
            return _model_image(client, model, prompt, [artwork])
        except Exception as exc:  # noqa: BLE001
            if _declined(str(exc)):
                raise RuntimeError(DECLINED_MESSAGE) from exc
            failures.append(f"{model}: {exc}")
    raise RuntimeError("Could not make the background. Details:\n" + "\n".join(failures))


@app.route("/layers/compose", methods=["POST"])
def layers_compose():
    """Step one of a composed collage: the whole picture, plus a plan of the
    separate elements in it (the editor then draws each element and the empty
    background as layers). Returns JSON."""
    data = request.get_json(silent=True) or {}
    prompt = " ".join(str(data.get("prompt", "")).split())[:400]
    style = data.get("style") if data.get("style") in ART_STYLES else DEFAULT_STYLE
    split = bool(data.get("split", True))
    mood = " ".join(str(data.get("mood", "")).split())[:80]
    density = data.get("density") if data.get("density") in DENSITIES else DEFAULT_DENSITY
    meaning = data.get("meaning") if data.get("meaning") in MEANINGS else "symbolic"
    if not prompt:
        return jsonify(error="Describe what to make first."), 400
    try:
        message = daily_limit_message(current_uid())
    except Exception as exc:  # noqa: BLE001
        return jsonify(error=f"Could not check the daily usage limit: {exc}"), 503
    if message:
        return jsonify(error=message), 429
    direction = art_direction(prompt, style, mood, density, meaning) if style != "auto" and (density != "rich" or mood) else ""
    try:
        raw = generate_image(prompt, style, compose_prompt(prompt, style, direction, density, meaning))
    except Exception as exc:  # noqa: BLE001
        return jsonify(error=str(exc)), 502
    try:
        record_generation(current_uid())
    except Exception:  # noqa: BLE001
        pass
    elements = plan_layers(raw) if split else []
    pic = Image.open(io.BytesIO(raw)).convert("RGB")
    buf = io.BytesIO()
    pic.save(buf, format="JPEG", quality=90)
    return jsonify(image="data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii"), elements=elements, direction=direction)


REVISE_MODELS = ["gpt-4.1", "gpt-5.5", "gpt-4.1-mini"]
BLEND_MODES = ("source-over", "multiply", "screen", "overlay", "soft-light")
TEXTURES = ("none", "halftone", "newsprint", "grain", "crumple", "film", "canvas", "speckle", "aged", "lines", "dots")
OVERLAYS = ("none", "grain", "film", "crumple", "canvas", "speckle", "aged", "lines", "dots")
EDGES = ("none", "shadow", "rim", "torn")
MAX_REVISE_OPS = 12
REVISE_SPEC = (
    "You are the editing assistant for a layered paper-collage editor. The user looks at the picture and tells "
    "you what to fix. Turn their request into a short list of operations on the layers. Positions are fractions "
    "of the canvas width and height (0,0 is the top-left corner, 1,1 the bottom-right). Layers are listed from the "
    "bottom of the stack to the top; each has an id, a name, its centre (cx, cy), its size (w, h) as fractions, "
    "opacity (0 to 1), blend, edge and texture.\n"
    "Allowed operations (use layer ids exactly as listed):\n"
    '{"op":"delete","layer":ID}\n'
    '{"op":"move","layer":ID,"x":0-1,"y":0-1}  (new centre)  or  {"op":"move","layer":ID,"dx":-1..1,"dy":-1..1}  (shift)\n'
    '{"op":"resize","layer":ID,"factor":0.1-5}  (multiplies the size; "smaller" is about 0.7, "bigger" about 1.4)\n'
    '{"op":"rotate","layer":ID,"degrees":-180..180}  (turns it by this many degrees)\n'
    '{"op":"flip","layer":ID}\n'
    '{"op":"opacity","layer":ID,"value":0.05-1}\n'
    '{"op":"blend","layer":ID,"mode":"source-over|multiply|screen|overlay|soft-light"}\n'
    '{"op":"edge","layer":ID,"mode":"none|shadow|rim|torn"}\n'
    '{"op":"texture","layer":ID,"type":"none|halftone|newsprint|grain|crumple|film|canvas|speckle|aged|lines|dots","amount":5-100}\n'
    '{"op":"front","layer":ID} or {"op":"back","layer":ID}\n'
    '{"op":"overlay","type":"none|grain|film|crumple|canvas|speckle|aged|lines|dots","amount":5-100}  (a texture over the whole collage)\n'
    '{"op":"redraw","layer":ID,"prompt":"what that layer should look like now"}  (AI redraws that one layer, for colour or content changes)\n'
    '{"op":"add","prompt":"the new element","x":0-1,"y":0-1,"size":0.05-0.8}  (AI makes a new layer; size is its larger side as a fraction)\n'
    '{"op":"background","prompt":"the new empty backdrop"}  (AI repaints the background)\n'
    '{"op":"whole","prompt":"the change to the whole picture"}  (AI redraws the whole picture as one flat image, which loses the layers: use it ONLY when the request cannot be done with the other operations, for example changing the weather or time of day of everything)\n'
    "Prefer the cheap operations (move, resize, opacity, texture and so on) over redraw, add or background. "
    "Do not invent layers. If a request is unclear or impossible, return no operations and explain in the message. "
    'Reply with JSON only: {"message":"one short sentence saying what you will do","ops":[...]}.'
)


def _num(v, lo, hi):
    f = float(v)
    return max(lo, min(hi, f))


def clean_revise_ops(raw, layer_ids: set) -> list:
    ops = []
    for o in (raw if isinstance(raw, list) else [])[:MAX_REVISE_OPS]:
        try:
            kind = str(o.get("op"))
            if kind in ("delete", "flip", "front", "back"):
                lid = int(o["layer"]); assert lid in layer_ids
                ops.append({"op": kind, "layer": lid})
            elif kind == "move":
                lid = int(o["layer"]); assert lid in layer_ids
                if "x" in o and "y" in o:
                    ops.append({"op": "move", "layer": lid, "x": _num(o["x"], 0, 1), "y": _num(o["y"], 0, 1)})
                else:
                    ops.append({"op": "move", "layer": lid, "dx": _num(o["dx"], -1, 1), "dy": _num(o["dy"], -1, 1)})
            elif kind == "resize":
                lid = int(o["layer"]); assert lid in layer_ids
                ops.append({"op": kind, "layer": lid, "factor": _num(o["factor"], 0.1, 5)})
            elif kind == "rotate":
                lid = int(o["layer"]); assert lid in layer_ids
                ops.append({"op": kind, "layer": lid, "degrees": _num(o["degrees"], -180, 180)})
            elif kind == "opacity":
                lid = int(o["layer"]); assert lid in layer_ids
                ops.append({"op": kind, "layer": lid, "value": _num(o["value"], 0.05, 1)})
            elif kind == "blend":
                lid = int(o["layer"]); assert lid in layer_ids and o["mode"] in BLEND_MODES
                ops.append({"op": kind, "layer": lid, "mode": o["mode"]})
            elif kind == "edge":
                lid = int(o["layer"]); assert lid in layer_ids and o["mode"] in EDGES
                ops.append({"op": kind, "layer": lid, "mode": o["mode"]})
            elif kind == "texture":
                lid = int(o["layer"]); assert lid in layer_ids and o["type"] in TEXTURES
                ops.append({"op": kind, "layer": lid, "type": o["type"], "amount": _num(o.get("amount", 50), 5, 100)})
            elif kind == "overlay":
                assert o["type"] in OVERLAYS
                ops.append({"op": kind, "type": o["type"], "amount": _num(o.get("amount", 40), 5, 100)})
            elif kind == "redraw":
                lid = int(o["layer"]); assert lid in layer_ids
                text = " ".join(str(o["prompt"]).split())[:240]; assert text
                ops.append({"op": kind, "layer": lid, "prompt": text})
            elif kind == "add":
                text = " ".join(str(o["prompt"]).split())[:240]; assert text
                ops.append({"op": kind, "prompt": text, "x": _num(o["x"], 0, 1), "y": _num(o["y"], 0, 1), "size": _num(o.get("size", 0.3), 0.05, 0.8)})
            elif kind in ("background", "whole"):
                text = " ".join(str(o["prompt"]).split())[:300]; assert text
                ops.append({"op": kind, "prompt": text})
        except (AssertionError, AttributeError, KeyError, TypeError, ValueError):
            continue
    return ops


@app.route("/layers/revise", methods=["POST"])
def layers_revise():
    """Turn "make the sun smaller, remove the dog" into operations on the layers."""
    data = request.get_json(silent=True) or {}
    instruction = " ".join(str(data.get("instruction", "")).split())[:400]
    if not instruction:
        return jsonify(error="Say what you want changed."), 400
    layers = []
    for l in (data.get("layers") if isinstance(data.get("layers"), list) else [])[:40]:
        try:
            layers.append({
                "id": int(l["id"]), "name": " ".join(str(l.get("name", "")).split())[:60], "kind": str(l.get("kind", ""))[:12],
                "cx": round(_num(l.get("cx", 0.5), -1, 2), 3), "cy": round(_num(l.get("cy", 0.5), -1, 2), 3),
                "w": round(_num(l.get("w", 0.3), 0, 4), 3), "h": round(_num(l.get("h", 0.3), 0, 4), 3),
                "opacity": round(_num(l.get("opacity", 1), 0, 1), 2), "blend": str(l.get("blend", "source-over"))[:12],
                "edge": str(l.get("edge", "none"))[:8], "texture": str(l.get("texture", "none"))[:10],
            })
        except (KeyError, TypeError, ValueError):
            continue
    ids = {l["id"] for l in layers}
    content = [{"type": "text", "text": f"{REVISE_SPEC}\n\nLayers (bottom to top): {json.dumps(layers)}\n\nUser request: {instruction}"}]
    refs = parse_refs([data.get("image")])
    if refs:
        img = Image.open(io.BytesIO(refs[0])).convert("RGB")
        img.thumbnail((768, 768))
        buf = io.BytesIO(); img.save(buf, format="JPEG", quality=85)
        content.append({"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")}})
    client = get_client()
    last = None
    for model in REVISE_MODELS:
        try:
            resp = client.chat.completions.create(
                model=model, response_format={"type": "json_object"}, messages=[{"role": "user", "content": content}])
            raw = json.loads(resp.choices[0].message.content)
            message = " ".join(str(raw.get("message", "")).split())[:240] if isinstance(raw, dict) else ""
            return jsonify(message=message, ops=clean_revise_ops(raw.get("ops") if isinstance(raw, dict) else [], ids))
        except Exception as exc:  # noqa: BLE001
            last = exc
    return jsonify(error=f"Could not work out that change: {last}"), 502


@app.route("/layers/split", methods=["POST"])
def layers_split():
    """Plan the separate elements of a picture that is already on the canvas."""
    data = request.get_json(silent=True) or {}
    refs = parse_refs([data.get("image")])
    if not refs:
        return jsonify(error="The picture to split is missing."), 400
    return jsonify(elements=plan_layers(refs[0]))


@app.route("/layers/make", methods=["POST"])
def layers_make():
    """Make an object (transparent cut-out) or a full-page background scene
    for the collage editor. Returns JSON with an image data URL."""
    data = request.get_json(silent=True) or {}
    kind = data.get("kind")
    prompt = " ".join(str(data.get("prompt", "")).split())[:400]
    style = data.get("style") if data.get("style") in ART_STYLES else DEFAULT_STYLE
    view = data.get("view") if data.get("view") in OBJECT_VIEWS else ""
    refs = parse_refs(data.get("refs"))
    if kind == "cutout":
        if not refs:
            return jsonify(error="Add a photo first."), 400
    elif kind == "drawing":
        if not refs or not prompt:
            return jsonify(error="Draw something and describe it first."), 400
    elif kind == "revise_all":
        if not refs or not prompt:
            return jsonify(error="The picture or the change is missing."), 400
    elif kind in ("extract", "backdrop", "redraw"):
        if not refs:
            return jsonify(error="The artwork to split is missing."), 400
        if kind in ("extract", "redraw") and not prompt:
            return jsonify(error="Name the element to extract."), 400
    elif kind not in ("object", "scene", "collage") or not prompt:
        return jsonify(error="Describe what to make first."), 400

    try:
        message = daily_limit_message(current_uid())
    except Exception as exc:  # noqa: BLE001
        return jsonify(error=f"Could not check the daily usage limit: {exc}"), 503
    if message:
        return jsonify(error=message), 429

    try:
        if kind == "cutout":
            payload, mime = cut_out_photo(refs[0]), "image/png"
        elif kind == "extract":
            name, _, desc = prompt.partition("|")
            payload, mime = extract_element(name.strip(), desc.strip(), refs[0]), "image/png"
        elif kind == "redraw":
            name, _, change = prompt.partition("|")
            payload, mime = redraw_element(name.strip(), change.strip(), refs[0]), "image/png"
        elif kind == "revise_all":
            payload, mime = _jpeg(revise_whole(prompt, refs[0])), "image/jpeg"
        elif kind == "backdrop":
            raw = make_backdrop([n.strip() for n in prompt.split("|") if n.strip()], refs[0])
            payload, mime = _jpeg(raw), "image/jpeg"
        elif kind == "drawing":
            payload, mime = generate_from_drawing(prompt, style, refs), "image/png"
        elif kind == "object":
            payload, mime = generate_object(prompt, style, view, refs), "image/png"
        else:
            raw = generate_collage(prompt, refs) if kind == "collage" else generate_scene(prompt, style, refs)
            scene = Image.open(io.BytesIO(raw)).convert("RGB")
            buf = io.BytesIO()
            scene.save(buf, format="JPEG", quality=90)
            payload, mime = buf.getvalue(), "image/jpeg"
    except Exception as exc:  # noqa: BLE001
        return jsonify(error=str(exc)), 502

    try:
        record_generation(current_uid())
    except Exception:  # noqa: BLE001
        pass  # the image was made; don't lose it over a counter hiccup
    return jsonify(image=f"data:{mime};base64," + base64.b64encode(payload).decode("ascii"))


def _jpeg(raw: bytes) -> bytes:
    buf = io.BytesIO()
    Image.open(io.BytesIO(raw)).convert("RGB").save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def _data_url_bytes(data_url: str, limit: int = 15_000_000) -> bytes:
    """Decode and sanity-check an image data URL from the editor."""
    raw = base64.b64decode(data_url.split(",", 1)[1])
    if len(raw) > limit:
        raise ValueError("too large")
    Image.open(io.BytesIO(raw)).verify()
    return raw


@app.route("/layers/unify", methods=["POST"])
def layers_unify():
    """Redraw the whole arranged collage as one cohesive image in a single style."""
    data = request.get_json(silent=True) or {}
    style = data.get("style") if data.get("style") in ART_STYLES else DEFAULT_STYLE
    try:
        raw = _data_url_bytes(str(data.get("image", "")))
    except Exception:  # noqa: BLE001
        return jsonify(error="Could not read the collage. Please try again."), 400

    try:
        message = daily_limit_message(current_uid())
    except Exception as exc:  # noqa: BLE001
        return jsonify(error=f"Could not check the daily usage limit: {exc}"), 503
    if message:
        return jsonify(error=message), 429

    brief = (
        "Redraw this collage as one cohesive picture. Keep every object exactly where it is, with the same "
        "size, angle, colours and overlaps, and keep the background. Make everything share one consistent "
        "style, lighting and level of detail"
    )
    try:
        result = generate_image_from_sketch(brief, style, raw)
        img = Image.open(io.BytesIO(result)).convert("RGB")
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=90)
    except Exception as exc:  # noqa: BLE001
        return jsonify(error=str(exc)), 502

    try:
        record_generation(current_uid())
    except Exception:  # noqa: BLE001
        pass
    return jsonify(image="data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii"))


@app.route("/save-collage", methods=["POST"])
def save_collage():
    """Save the flattened collage from the editor as a piece in the gallery."""
    data_url = request.form.get("collage_data", "")
    if "," not in data_url:
        flash("There's nothing to save yet. Add an object or a background first.", "error")
        return redirect(url_for("layers_page"))
    try:
        raw = _data_url_bytes(data_url)
    except Exception:  # noqa: BLE001
        flash("Could not read the collage image. Please try saving again.", "error")
        return redirect(url_for("layers_page"))

    # If the collage was unified in one style, keep the arranged version beside it.
    original = None
    unified_style = request.form.get("unified_style", "")
    if unified_style in ART_STYLES and "," in request.form.get("original_data", ""):
        try:
            original = _data_url_bytes(request.form["original_data"])
        except Exception:  # noqa: BLE001
            original = None

    try:
        parts = json.loads(request.form.get("parts", "[]"))
        parts = parts if isinstance(parts, list) else []
    except ValueError:
        parts = []
    names = [" ".join(str(p.get("name", "")).split())[:80] for p in parts[:24] if isinstance(p, dict)]
    names = [n for n in names if n]
    objects = sum(1 for p in parts[:24] if isinstance(p, dict) and p.get("kind") == "object")
    prompt = " + ".join(names)[:300] or "Collage"
    title = " ".join(request.form.get("title", "").split())[:120] or (names[0] if names else "Untitled collage")
    label = f"Collage ({objects} object{'s' if objects != 1 else ''})" if objects else "Collage"
    if original:
        label += f", unified in {ART_STYLES[unified_style][0]}"

    # The separate layers, so visitors can take the finished piece apart.
    layers = []
    try:
        incoming = json.loads(request.form.get("layers_data", "[]"))
    except ValueError:
        incoming = []
    for item in (incoming if isinstance(incoming, list) else [])[:MAX_LAYERS]:
        try:
            layers.append({
                "name": " ".join(str(item.get("name", "")).split())[:80] or "Layer",
                "kind": str(item.get("kind", ""))[:20],
                "data": compress_layer(_data_url_bytes(str(item.get("image", "")), 6_000_000)),
            })
        except Exception:  # noqa: BLE001
            continue  # a bad layer shouldn't lose the whole piece

    try:
        save_piece(
            raw, title, prompt, "collage", label, clean_description(request.form.get("description", "")),
            sketch_bytes=original, layers=layers,
        )
    except Exception as exc:  # noqa: BLE001
        flash(f"Could not save the collage: {exc}", "error")
        return redirect(url_for("layers_page"))
    return redirect(url_for("index"))


@app.route("/curate", methods=["GET", "POST"])
def curate():
    """The curator sets the current exhibition's theme (admins only)."""
    if not is_admin():
        abort(403)
    current = get_exhibition()
    if request.method == "POST":
        title = " ".join(request.form.get("title", "").split())[:80] or current["title"]
        statement = " ".join(request.form.get("statement", "").split())[:500]
        opening_next = request.form.get("action") == "next"
        try:
            number = current["number"] + 1 if opening_next else current["number"]
            set_exhibition(number, title, statement)
            flash(
                f"Exhibition No. {number} is now open: {title}." if opening_next else "Exhibition updated.",
                "ok",
            )
        except Exception as exc:  # noqa: BLE001
            flash(f"Could not save the exhibition: {exc}", "error")
        return redirect(url_for("curate"))
    return render_template("curate.html", current=current)


@app.route("/rename/<item_id>", methods=["POST"])
def rename_item(item_id):
    """Update a piece's title and description (its maker or an admin only)."""
    title = request.form.get("title", "").strip()[:120] or "Untitled"
    try:
        doc_ref = get_db().collection(GALLERY_COLLECTION).document(item_id)
        snap = doc_ref.get()
        if not snap.exists:
            abort(404)
        if not can_edit(snap.to_dict()):
            abort(403)
        update = {"title": title}
        if "description" in request.form:
            update["description"] = clean_description(request.form["description"])
        doc_ref.update(update)
    except Exception as exc:  # noqa: BLE001
        if hasattr(exc, "code") and exc.code in (403, 404):
            raise
        flash(f"Could not save changes: {exc}", "error")
    return redirect(url_for("index"))


@app.route("/delete/<item_id>", methods=["POST"])
def delete_item(item_id):
    """Remove a piece (its maker or an admin only)."""
    try:
        db = get_db()
        doc_ref = db.collection(GALLERY_COLLECTION).document(item_id)
        doc = doc_ref.get()
        if doc.exists:
            data = doc.to_dict()
            if not can_edit(data):
                abort(403)
            filename = data.get("filename")
            if filename:
                try:
                    os.remove(os.path.join(GALLERY_DIR, filename))
                except OSError:
                    pass
            db.collection(IMAGES_COLLECTION).document(item_id).delete()
            db.collection(SKETCHES_COLLECTION).document(item_id).delete()
            delete_layers(item_id, len(data.get("layers") or []))
            doc_ref.delete()
    except Exception as exc:  # noqa: BLE001
        if hasattr(exc, "code") and exc.code in (403, 404):
            raise
        flash(f"Could not delete item: {exc}", "error")
    return redirect(url_for("index"))


@app.route("/clear", methods=["POST"])
def clear_gallery():
    """Wipe the whole collection (admins only)."""
    if not is_admin():
        abort(403)
    try:
        db = get_db()
        for doc in db.collection(GALLERY_COLLECTION).stream():
            filename = doc.to_dict().get("filename")
            if filename:
                try:
                    os.remove(os.path.join(GALLERY_DIR, filename))
                except OSError:
                    pass
            db.collection(IMAGES_COLLECTION).document(doc.id).delete()
            db.collection(SKETCHES_COLLECTION).document(doc.id).delete()
            delete_layers(doc.id, len(doc.to_dict().get("layers") or []))
            doc.reference.delete()
    except Exception as exc:  # noqa: BLE001
        flash(f"Could not clear gallery: {exc}", "error")
    return redirect(url_for("index"))


if __name__ == "__main__":
    # macOS's AirPlay Receiver can occupy port 5000; set PORT=5001 to dodge it.
    app.run(debug=True, port=int(os.environ.get("PORT", "5000")))
