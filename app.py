import base64
import datetime
import hashlib
import hmac
import io
import os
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
from PIL import Image
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

load_dotenv()

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", os.urandom(24))
if os.environ.get("RENDER"):
    # Render terminates https at its proxy; trust its forwarded headers.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
app.config.update(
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
USAGE_COLLECTION = "usage"  # one doc per day with a generation counter

# Firestore documents are capped at 1 MiB, so images are stored as WebP and
# shrunk until they fit under this size.
MAX_IMAGE_BYTES = 850_000

# Pieces made before images moved into Firestore live here as local PNGs
# (see migrate_local_gallery_to_firebase.py).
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
    description: str = "", sketch_bytes: bytes = None,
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
    doc_ref.set({
        "title": title,
        "prompt": prompt,
        "style": style,
        "style_label": style_label,
        "description": description,
        "has_sketch": bool(sketch_bytes),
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
        data.setdefault("description", "")
        data["can_edit"] = can_edit(data)
        # Stable per piece (derived from its id) so a piece keeps the same
        # frame and size as new work is added to the wall.
        h = int(hashlib.md5(doc.id.encode()).hexdigest(), 16)
        data["frame"] = ("black", "thin", "white", "canvas")[h % 4]
        data["size"] = ("s", "m", "m", "l")[(h // 4) % 4]
        filename = data.get("filename")
        if filename:  # legacy piece still stored as a local file
            data["image_url"] = url_for("static", filename=f"gallery/{filename}")
        else:
            data["image_url"] = url_for("serve_image", item_id=doc.id)
        if data.get("has_sketch"):
            data["sketch_url"] = url_for("serve_sketch", item_id=doc.id)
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


@app.route("/image/<item_id>")
def serve_image(item_id):
    snap = get_db().collection(IMAGES_COLLECTION).document(item_id).get()
    if not snap.exists:
        abort(404)
    resp = Response(snap.to_dict()["data"], mimetype="image/webp")
    resp.headers["Cache-Control"] = "private, max-age=31536000, immutable"
    return resp


def compose_layers(layers: list, fmt: str = "PNG") -> bytes:
    """Flatten layers onto a white canvas, newest last so it overlaps
    everything beneath it. Each layer's opacity controls how much of the
    layers below still shows through. Returns PNG bytes (or a lighter JPEG,
    used for on-screen previews while you adjust opacity)."""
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
    if fmt == "JPEG":
        base.convert("RGB").save(out, format="JPEG", quality=88)
    else:
        base.convert("RGB").save(out, format="PNG")
    return out.getvalue()


def preview_data_url(layers: list) -> str:
    return "data:image/jpeg;base64," + base64.b64encode(compose_layers(layers, "JPEG")).decode("ascii")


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
        "style_descriptions": {key: desc for key, (_, desc) in ART_STYLES.items()},
        "default_style": DEFAULT_STYLE,
    }


@app.route("/create", methods=["GET"])
def create_page():
    return render_template("create.html", **studio_context())


@app.route("/layers", methods=["GET"])
def layers_page():
    draft_layers = get_draft_layers()
    draft_preview = None
    if draft_layers:
        draft_preview = preview_data_url(draft_layers)
    return render_template(
        "layers.html", draft_layers=draft_layers, draft_preview=draft_preview, **studio_context()
    )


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
        return redirect(url_for("layers_page"))

    blocked = check_generation_allowed("layers_page")
    if blocked:
        return blocked

    try:
        image_bytes = generate_image(prompt, style)
    except Exception as exc:  # noqa: BLE001
        flash(f"Could not generate layer: {exc}", "error")
        return redirect(url_for("layers_page"))

    try:
        record_generation(current_uid())
    except Exception as exc:  # noqa: BLE001
        flash(f"Could not record usage: {exc}", "error")

    draft_id = get_or_create_draft_id()
    LAYER_DRAFTS[draft_id].append({
        "image_bytes": image_bytes,
        "opacity": opacity,
        "prompt": prompt,
        "style_label": ART_STYLES[style][0],
    })
    return redirect(url_for("layers_page"))


@app.route("/layers/opacity", methods=["POST"])
def layer_opacity():
    """Change how much one sheet in the current stack shows through, and
    return the refreshed preview. Sheet 0 is the base, so it stays solid."""
    layers = get_draft_layers()
    data = request.get_json(silent=True) or {}
    try:
        index = int(data["index"])
        percent = max(10, min(100, int(data["opacity"])))
    except (KeyError, TypeError, ValueError):
        abort(400)
    if not 1 <= index < len(layers):
        abort(400)
    layers[index]["opacity"] = percent / 100
    return jsonify(opacity=percent, preview=preview_data_url(layers))


@app.route("/save-layers", methods=["POST"])
def save_layers():
    layers = get_draft_layers()
    if not layers:
        flash("There are no layers to save yet.", "error")
        return redirect(url_for("layers_page"))

    composite_bytes = compose_layers(layers)
    combined_prompt = " + ".join(layer["prompt"] for layer in layers)

    try:
        save_piece(
            composite_bytes, combined_prompt, combined_prompt, "layered",
            f"Layered composition ({len(layers)} layers)",
            clean_description(request.form.get("description", "")),
        )
        LAYER_DRAFTS.pop(session.pop("draft_id", None), None)
    except Exception as exc:  # noqa: BLE001
        flash(f"Could not save the layered piece: {exc}", "error")

    return redirect(url_for("index"))


@app.route("/discard-layers", methods=["POST"])
def discard_layers():
    LAYER_DRAFTS.pop(session.pop("draft_id", None), None)
    return redirect(url_for("layers_page"))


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
            doc.reference.delete()
    except Exception as exc:  # noqa: BLE001
        flash(f"Could not clear gallery: {exc}", "error")
    return redirect(url_for("index"))


if __name__ == "__main__":
    # macOS's AirPlay Receiver can occupy port 5000; set PORT=5001 to dodge it.
    app.run(debug=True, port=int(os.environ.get("PORT", "5000")))
