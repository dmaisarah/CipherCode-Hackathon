import csv
import html
import io
import json
import os
import re
import secrets
import smtplib
import sqlite3
import string
import threading
import time
from datetime import datetime, timedelta, timezone
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr, formatdate, make_msgid
from functools import wraps

from flask import (
    Flask,
    Response,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    send_from_directory,
    session,
    url_for,
)
from jinja2 import DictLoader
from werkzeug.security import check_password_hash, generate_password_hash

# ==============================================================================
# CONFIGURATION
# ==============================================================================
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("DB_PATH", os.path.join(BASE_DIR, "mbm_events.db"))

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "mbm-event-super-secret-key-2026")

# Image uploads (event logo/banner, booth profile/cover/gallery pictures)
UPLOAD_DIR = os.environ.get("UPLOAD_DIR", os.path.join(BASE_DIR, "uploads"))
os.makedirs(UPLOAD_DIR, exist_ok=True)
ALLOWED_IMAGE_EXT = {"png", "jpg", "jpeg", "gif", "webp"}
app.config["MAX_CONTENT_LENGTH"] = 32 * 1024 * 1024  # 32 MB per request

# Gmail SMTP Settings
SMTP_HOST = os.environ.get("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
SMTP_EMAIL = os.environ.get("SMTP_EMAIL", "mbm.event04@gmail.com")
SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD", "xwdb atvk rtbf stgr").replace(" ", "")


def now_myt_dt():
    """Return current naive datetime in Malaysia Time (UTC+8)."""
    return (datetime.now(timezone.utc) + timedelta(hours=8)).replace(tzinfo=None)


def now_myt():
    return now_myt_dt().strftime("%Y-%m-%d %H:%M:%S")


def slugify(text):
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", text.lower()).strip("-")
    return slug or f"event-{secrets.token_hex(3)}"


def generate_temp_password(length=10):
    chars = string.ascii_letters + string.digits + "!@#$"
    return "".join(secrets.choice(chars) for _ in range(length))


def generate_participant_code(prefix="MBM"):
    year = now_myt_dt().strftime("%Y")
    rand_digits = "".join(secrets.choice(string.digits) for _ in range(6))
    return f"{prefix}{year}{rand_digits}"


def save_image(file_storage):
    """Save an uploaded image and return its public path (/media/xxx.jpg), or '' if invalid."""
    if not file_storage or not file_storage.filename:
        return ""
    name = file_storage.filename
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if ext not in ALLOWED_IMAGE_EXT:
        return ""
    stored = f"{secrets.token_hex(12)}.{ext}"
    file_storage.save(os.path.join(UPLOAD_DIR, stored))
    return f"/media/{stored}"


def delete_media(path):
    """Delete a previously uploaded file (ignores external URLs)."""
    if path and path.startswith("/media/"):
        try:
            os.remove(os.path.join(UPLOAD_DIR, os.path.basename(path)))
        except OSError:
            pass


def parse_gallery(raw):
    try:
        data = json.loads(raw or "[]")
    except (ValueError, TypeError):
        return []
    return [x for x in data if isinstance(x, str)] if isinstance(data, list) else []


# ==============================================================================
# EMAIL ENGINE (GMAIL SMTP - ANTI-SPAM RFC HEADERS + MULTIPART PLAIN & HTML)
# ==============================================================================
def _html_to_plain(html_body):
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", "", html_body, flags=re.I | re.S)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"</(p|div|h1|h2|h3|h4|li|tr)>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    lines = [line.strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


def _build_mime_message(to_email, subject, html_body, bulk=False):
    msg = MIMEMultipart("alternative")
    msg["Subject"] = Header(subject, "utf-8")
    msg["From"] = formataddr(("MBM Event System", SMTP_EMAIL))
    msg["To"] = to_email
    msg["Reply-To"] = SMTP_EMAIL
    msg["Date"] = formatdate(localtime=True)
    domain = SMTP_EMAIL.split("@")[-1] if "@" in SMTP_EMAIL else "gmail.com"
    msg["Message-ID"] = make_msgid(domain=domain)
    # Standard headers that mailbox providers look for. Bulk/announcement mail gets an
    # unsubscribe hint; one-to-one mail is flagged as an automatic transactional message.
    if bulk:
        msg["List-Unsubscribe"] = f"<mailto:{SMTP_EMAIL}?subject=Unsubscribe>"
    else:
        msg["Auto-Submitted"] = "auto-generated"

    plain_body = _html_to_plain(html_body)
    msg.attach(MIMEText(plain_body, "plain", "utf-8"))
    msg.attach(MIMEText(html_body, "html", "utf-8"))
    return msg


def send_email_sync(to_email, subject, html_body):
    try:
        msg = _build_mime_message(to_email, subject, html_body)
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=10) as server:
            server.ehlo()
            server.starttls()
            server.ehlo()
            server.login(SMTP_EMAIL, SMTP_PASSWORD)
            server.sendmail(SMTP_EMAIL, [to_email], msg.as_string())
        return True, "Sent"
    except Exception as exc:
        print(f"[SMTP ERROR] Failed sending to {to_email}: {exc}")
        return False, str(exc)


def send_email_async(to_email, subject, html_body):
    threading.Thread(
        target=send_email_sync, args=(to_email, subject, html_body), daemon=True
    ).start()


def send_bulk_emails_async(recipients, subject, html_body):
    def _worker():
        if not recipients:
            return
        try:
            with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=15) as server:
                server.ehlo()
                server.starttls()
                server.ehlo()
                server.login(SMTP_EMAIL, SMTP_PASSWORD)
                for idx, email_addr in enumerate(recipients):
                    try:
                        msg = _build_mime_message(email_addr, subject, html_body, bulk=True)
                        server.sendmail(SMTP_EMAIL, [email_addr], msg.as_string())
                        if idx < len(recipients) - 1:
                            time.sleep(1.5)
                    except Exception as inner_err:
                        print(f"[SMTP BULK ERROR] {email_addr}: {inner_err}")
        except Exception as exc:
            print(f"[SMTP BULK CONNECTION ERROR] {exc}")

    threading.Thread(target=_worker, daemon=True).start()


def build_email_card(title, subtitle, body_html, primary_color="#4F39C8"):
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{title}</title>
</head>
<body style="margin:0;padding:16px;background-color:#f3f4f6;font-family:Arial,Helvetica,sans-serif;">
  <div style="max-width:560px;margin:0 auto;border:1px solid #e5e7eb;border-radius:16px;overflow:hidden;background:#ffffff;">
    <div style="background:{primary_color};color:#ffffff;padding:22px 26px;">
      <h2 style="margin:0;font-size:20px;line-height:1.3;">{title}</h2>
      <p style="margin:6px 0 0;opacity:0.92;font-size:13px;">{subtitle}</p>
    </div>
    <div style="padding:22px 26px;color:#1f2937;font-size:14px;line-height:1.6;">
      {body_html}
    </div>
    <div style="background:#f9fafb;padding:14px 26px;color:#6b7280;font-size:12px;text-align:center;border-top:1px solid #e5e7eb;">
      You are receiving this email because you registered for an event on the MBM Event Management System.<br>Need help? Just reply to this email.
    </div>
  </div>
</body>
</html>"""


# ==============================================================================
# DATABASE SETUP & HELPERS
# ==============================================================================
def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH, timeout=15)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


@app.teardown_appcontext
def close_db(exception):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    db = sqlite3.connect(DB_PATH, timeout=15)
    db.row_factory = sqlite3.Row
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            full_name TEXT NOT NULL,
            email TEXT UNIQUE NOT NULL,
            phone TEXT DEFAULT '',
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL CHECK(role IN ('master_admin', 'event_admin', 'participant')),
            participant_code TEXT UNIQUE,
            must_change_password INTEGER DEFAULT 0,
            reset_code TEXT,
            reset_expires TEXT,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            slug TEXT UNIQUE NOT NULL,
            name TEXT NOT NULL,
            organizer TEXT NOT NULL,
            admin_user_id INTEGER NOT NULL,
            tagline TEXT DEFAULT 'Belia Berdaya, Malaysia Sejahtera',
            event_dates TEXT DEFAULT '2 - 4 Dec 2026',
            venue TEXT DEFAULT 'Malaysia Convention Centre',
            description TEXT DEFAULT '',
            announcement TEXT DEFAULT '',
            primary_color TEXT DEFAULT '#4F39C8',
            accent_color TEXT DEFAULT '#7C3AED',
            logo_url TEXT DEFAULT '',
            banner_url TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            FOREIGN KEY (admin_user_id) REFERENCES users(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS booths (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            description TEXT DEFAULT '',
            location TEXT DEFAULT '',
            min_stay_seconds INTEGER DEFAULT 60,
            points_reward INTEGER DEFAULT 1,
            icon_emoji TEXT DEFAULT '🏛️',
            is_active INTEGER DEFAULT 1,
            created_at TEXT NOT NULL,
            FOREIGN KEY (event_id) REFERENCES events(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS event_participants (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            total_points INTEGER DEFAULT 0,
            joined_at TEXT NOT NULL,
            UNIQUE(event_id, user_id),
            FOREIGN KEY (event_id) REFERENCES events(id) ON DELETE CASCADE,
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS checkins (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id INTEGER NOT NULL,
            booth_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            checkin_time TEXT NOT NULL,
            checkout_time TEXT,
            status TEXT NOT NULL CHECK(status IN ('checked_in', 'checked_out')),
            points_earned INTEGER DEFAULT 0,
            FOREIGN KEY (event_id) REFERENCES events(id) ON DELETE CASCADE,
            FOREIGN KEY (booth_id) REFERENCES booths(id) ON DELETE CASCADE,
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS prizes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            description TEXT DEFAULT '',
            min_points INTEGER DEFAULT 10,
            stock INTEGER DEFAULT 100,
            icon_emoji TEXT DEFAULT '🎁',
            FOREIGN KEY (event_id) REFERENCES events(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS redemptions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id INTEGER NOT NULL,
            prize_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            redeemed_by_admin_id INTEGER,
            points_at_redemption INTEGER DEFAULT 0,
            redeemed_at TEXT NOT NULL,
            FOREIGN KEY (event_id) REFERENCES events(id) ON DELETE CASCADE,
            FOREIGN KEY (prize_id) REFERENCES prizes(id) ON DELETE CASCADE,
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS email_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id INTEGER NOT NULL,
            sent_by_user_id INTEGER NOT NULL,
            audience TEXT NOT NULL,
            subject TEXT NOT NULL,
            body TEXT NOT NULL,
            recipient_count INTEGER DEFAULT 0,
            sent_at TEXT NOT NULL,
            FOREIGN KEY (event_id) REFERENCES events(id) ON DELETE CASCADE
        );
        """
    )

    # Lightweight migration: add booth picture/detail columns to existing databases
    booth_cols = {r["name"] for r in db.execute("PRAGMA table_info(booths)").fetchall()}
    for col, ddl in (
        ("profile_image", "TEXT DEFAULT ''"),
        ("cover_image", "TEXT DEFAULT ''"),
        ("gallery", "TEXT DEFAULT '[]'"),
        ("details", "TEXT DEFAULT ''"),
    ):
        if col not in booth_cols:
            db.execute(f"ALTER TABLE booths ADD COLUMN {col} {ddl}")
    db.commit()

    try:
        master = db.execute("SELECT id FROM users WHERE role = 'master_admin'").fetchone()
        if not master:
            ts = now_myt()
            db.execute(
                """INSERT INTO users (full_name, email, phone, password_hash, role, must_change_password, created_at)
                   VALUES (?, ?, ?, ?, 'master_admin', 0, ?)""",
                ("Master Administrator", "master@mbm.my", "0120000001", generate_password_hash("Master@123"), ts),
            )
            cur = db.execute(
                """INSERT INTO users (full_name, email, phone, password_hash, role, must_change_password, created_at)
                   VALUES (?, ?, ?, ?, 'event_admin', 0, ?)""",
                ("MBM Event Admin", "admin@mbm.my", "0120000002", generate_password_hash("Admin@123"), ts),
            )
            event_admin_id = cur.lastrowid

            cur = db.execute(
                """INSERT INTO events (slug, name, organizer, admin_user_id, tagline, event_dates, venue,
                   description, announcement, primary_color, accent_color, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    "hari-belia-negara",
                    "Hari Belia Negara",
                    "Majlis Belia Malaysia (MBM)",
                    event_admin_id,
                    "Belia Berdaya, Malaysia Sejahtera",
                    "2 - 4 Dec 2026",
                    "Malaysia Convention Centre",
                    "Visit booths, have staff scan your QR code on entry and exit, earn points, and redeem prizes!",
                    "Show your Identity QR code to booth staff to Check In and Check Out.",
                    "#4F39C8",
                    "#7C3AED",
                    ts,
                ),
            )
            event_id = cur.lastrowid

            booths_seed = [
                ("Youth Innovation Booth", "Explore startup demos & youth tech showcases.", "Hall A - Booth 01", 60, 1, "🏛️"),
                ("Digital Youth Zone", "Hands-on AI, coding, and esports arena.", "Hall A - Booth 02", 60, 2, "💻"),
                ("Career Guidance Booth", "Resume clinic & direct youth job matching.", "Hall B - Booth 05", 60, 2, "💼"),
            ]
            booth_ids = []
            for b_name, b_desc, b_loc, b_sec, b_pts, b_icon in booths_seed:
                bcur = db.execute(
                    """INSERT INTO booths (event_id, name, description, location, min_stay_seconds, points_reward, icon_emoji, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (event_id, b_name, b_desc, b_loc, b_sec, b_pts, b_icon, ts),
                )
                booth_ids.append(bcur.lastrowid)

            db.execute(
                """INSERT INTO prizes (event_id, name, description, min_points, stock, icon_emoji)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (event_id, "Lucky Draw", "Official entry into the Hari Belia Negara Grand Lucky Draw.", 10, 500, "🎟️"),
            )
            db.execute(
                """INSERT INTO prizes (event_id, name, description, min_points, stock, icon_emoji)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (event_id, "Merchandise Kit", "Exclusive MBM tote bag, lanyard, and youth jersey.", 13, 250, "🎁"),
            )

            pcur = db.execute(
                """INSERT INTO users (full_name, email, phone, password_hash, role, participant_code, must_change_password, created_at)
                   VALUES (?, ?, ?, ?, 'participant', ?, 0, ?)""",
                ("Dewi Maisarah", "dewi@example.com", "0198887766", generate_password_hash("User@123"), "HBN2026001234", ts),
            )
            dewi_id = pcur.lastrowid
            db.execute(
                "INSERT INTO event_participants (event_id, user_id, total_points, joined_at) VALUES (?, ?, ?, ?)",
                (event_id, dewi_id, 12, ts),
            )
            db.execute(
                """INSERT INTO checkins (event_id, booth_id, user_id, checkin_time, checkout_time, status, points_earned)
                   VALUES (?, ?, ?, ?, ?, 'checked_out', ?)""",
                (event_id, booth_ids[0], dewi_id, "2026-12-02 10:25:00", "2026-12-02 10:30:00", 1),
            )
            db.execute(
                """INSERT INTO checkins (event_id, booth_id, user_id, checkin_time, checkout_time, status, points_earned)
                   VALUES (?, ?, ?, ?, ?, 'checked_out', ?)""",
                (event_id, booth_ids[1], dewi_id, "2026-12-02 09:40:00", "2026-12-02 09:45:00", 2),
            )
            db.commit()
    except sqlite3.IntegrityError:
        db.rollback()
    finally:
        db.close()


# ==============================================================================
# AUTHENTICATION & ACCESS CONTROL
# ==============================================================================
def current_user():
    uid = session.get("user_id")
    if not uid:
        return None
    if not hasattr(g, "_current_user"):
        g._current_user = get_db().execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
    return g._current_user


@app.context_processor
def inject_globals():
    return {"current_user": current_user()}


@app.before_request
def enforce_password_change():
    allowed_endpoints = {"change_password", "logout", "static"}
    user = current_user()
    if user and user["must_change_password"] == 1:
        if request.endpoint and request.endpoint not in allowed_endpoints:
            flash("For your security, please set a new password before continuing.", "warning")
            return redirect(url_for("change_password"))


def login_required(role=None):
    def decorator(f):
        @wraps(f)
        def wrapper(*args, **kwargs):
            user = current_user()
            if not user:
                flash("Please log in to continue.", "warning")
                return redirect(url_for("index"))
            if role and user["role"] != role:
                flash("You do not have permission to access that page.", "danger")
                return redirect(url_for("dashboard_redirect"))
            return f(*args, **kwargs)
        return wrapper
    return decorator


def get_admin_event():
    user = current_user()
    if not user:
        return None
    return get_db().execute("SELECT * FROM events WHERE admin_user_id = ?", (user["id"],)).fetchone()


@app.route("/media/<path:filename>")
def media(filename):
    return send_from_directory(UPLOAD_DIR, filename, max_age=86400)


@app.errorhandler(413)
def too_large(_e):
    flash("Upload too large. Please keep all pictures under 32 MB in total.", "danger")
    return redirect(request.referrer or url_for("index"))


# ==============================================================================
# ROUTES: LANDING, AUTH, FORGOT PASSWORD & MANDATORY PASSWORD CHANGE
# ==============================================================================
@app.route("/")
def index():
    events = get_db().execute("SELECT * FROM events ORDER BY id DESC").fetchall()
    return render_template("landing.html", events=events)


@app.route("/dashboard")
@login_required()
def dashboard_redirect():
    user = current_user()
    if user["role"] == "master_admin":
        return redirect(url_for("master_dashboard"))
    if user["role"] == "event_admin":
        return redirect(url_for("admin_dashboard"))
    db = get_db()
    ep = db.execute(
        """SELECT e.slug FROM event_participants ep
           JOIN events e ON e.id = ep.event_id
           WHERE ep.user_id = ? ORDER BY ep.id DESC LIMIT 1""",
        (user["id"],),
    ).fetchone()
    if ep:
        return redirect(url_for("participant_home", slug=ep["slug"]))
    ev = db.execute("SELECT slug FROM events ORDER BY id ASC LIMIT 1").fetchone()
    if ev:
        return redirect(url_for("participant_home", slug=ev["slug"]))
    return redirect(url_for("index"))


@app.route("/e/<slug>")
def event_landing(slug):
    db = get_db()
    event = db.execute("SELECT * FROM events WHERE slug = ?", (slug,)).fetchone()
    if not event:
        flash("Event not found.", "danger")
        return redirect(url_for("index"))
    user = current_user()
    if user and user["role"] == "participant":
        db.execute(
            "INSERT OR IGNORE INTO event_participants (event_id, user_id, total_points, joined_at) VALUES (?, ?, 0, ?)",
            (event["id"], user["id"], now_myt()),
        )
        db.commit()
        return redirect(url_for("participant_home", slug=slug))
    return render_template("event_auth.html", event=event)


@app.route("/login", methods=["POST"])
def login():
    email = request.form.get("email", "").strip().lower()
    password = request.form.get("password", "")
    event_slug = request.form.get("event_slug", "").strip()

    db = get_db()
    user = db.execute("SELECT * FROM users WHERE lower(email) = ?", (email,)).fetchone()
    if not user or not check_password_hash(user["password_hash"], password):
        flash("Invalid email or password.", "danger")
        return redirect(url_for("event_landing", slug=event_slug) if event_slug else url_for("index"))

    session["user_id"] = user["id"]

    if user["must_change_password"] == 1:
        flash("Welcome! Please change your temporary password to activate your account.", "warning")
        return redirect(url_for("change_password"))

    if user["role"] == "participant" and event_slug:
        ev = db.execute("SELECT id FROM events WHERE slug = ?", (event_slug,)).fetchone()
        if ev:
            db.execute(
                "INSERT OR IGNORE INTO event_participants (event_id, user_id, total_points, joined_at) VALUES (?, ?, 0, ?)",
                (ev["id"], user["id"], now_myt()),
            )
            db.commit()
            return redirect(url_for("participant_home", slug=event_slug))

    return redirect(url_for("dashboard_redirect"))


@app.route("/register", methods=["POST"])
def register():
    full_name = request.form.get("full_name", "").strip()
    email = request.form.get("email", "").strip().lower()
    phone = request.form.get("phone", "").strip()
    password = request.form.get("password", "")
    event_slug = request.form.get("event_slug", "").strip()

    if not full_name or not email or len(password) < 6:
        flash("Please provide full name, valid email, and a password (min 6 characters).", "danger")
        return redirect(url_for("event_landing", slug=event_slug) if event_slug else url_for("index"))

    db = get_db()
    if db.execute("SELECT id FROM users WHERE lower(email) = ?", (email,)).fetchone():
        flash("This email is already registered. Please log in.", "warning")
        return redirect(url_for("event_landing", slug=event_slug) if event_slug else url_for("index"))

    event = db.execute("SELECT * FROM events WHERE slug = ?", (event_slug,)).fetchone() if event_slug else None
    if not event:
        event = db.execute("SELECT * FROM events ORDER BY id ASC LIMIT 1").fetchone()

    prefix = re.sub(r"[^A-Z]", "", (event["name"][:3].upper() if event else "MBM")) or "MBM"
    p_code = generate_participant_code(prefix)
    while db.execute("SELECT id FROM users WHERE participant_code = ?", (p_code,)).fetchone():
        p_code = generate_participant_code(prefix)

    ts = now_myt()
    cur = db.execute(
        """INSERT INTO users (full_name, email, phone, password_hash, role, participant_code, must_change_password, created_at)
           VALUES (?, ?, ?, ?, 'participant', ?, 0, ?)""",
        (full_name, email, phone, generate_password_hash(password), p_code, ts),
    )
    user_id = cur.lastrowid

    if event:
        db.execute(
            "INSERT OR IGNORE INTO event_participants (event_id, user_id, total_points, joined_at) VALUES (?, ?, 0, ?)",
            (event["id"], user_id, ts),
        )
    db.commit()

    ev_name = event["name"] if event else "MBM Event Portal"
    ev_color = event["primary_color"] if event else "#4F39C8"
    send_email_async(
        email,
        f"Welcome to {ev_name} - Your ID: {p_code}",
        build_email_card(
            f"Welcome to {ev_name}!",
            "Participant Registration Confirmed",
            f"<p>Hi <strong>{full_name}</strong>,</p>"
            f"<p>Your registration for <strong>{ev_name}</strong> is confirmed!</p>"
            f"<div style='background:#f3f4f6;padding:14px;border-radius:10px;margin:14px 0;'>"
            f"<div><strong>Participant ID:</strong> <span style='font-family:monospace;font-size:16px;color:{ev_color};'>{p_code}</span></div>"
            f"<div><strong>Email:</strong> {email}</div></div>"
            f"<p>Show your Identity QR code to booth staff to Check In, Check Out, earn points, and collect prizes.</p>",
            ev_color,
        ),
    )

    session["user_id"] = user_id
    flash(f"Registration successful! Your Participant ID is {p_code}.", "success")
    return redirect(url_for("participant_home", slug=event["slug"]) if event else url_for("dashboard_redirect"))


@app.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        db = get_db()
        user = db.execute("SELECT * FROM users WHERE lower(email) = ?", (email,)).fetchone()
        if not user:
            flash("No account found with that email address.", "danger")
            return redirect(url_for("forgot_password"))

        otp = "".join(secrets.choice(string.digits) for _ in range(6))
        expires = (now_myt_dt() + timedelta(minutes=15)).strftime("%Y-%m-%d %H:%M:%S")
        db.execute("UPDATE users SET reset_code = ?, reset_expires = ? WHERE id = ?", (otp, expires, user["id"]))
        db.commit()

        html_mail = build_email_card(
            "Password Reset Verification Code",
            "MBM Event Management System",
            f"<p>Hi <strong>{user['full_name']}</strong>,</p>"
            f"<p>Use this 6-digit verification code within 15 minutes to reset your password:</p>"
            f"<div style='text-align:center;margin:18px 0;'>"
            f"<span style='display:inline-block;background:#eef2ff;color:#4F39C8;font-size:28px;font-weight:bold;letter-spacing:6px;padding:12px 24px;border-radius:12px;border:1px solid #c7d2fe;'>{otp}</span>"
            f"</div>",
        )
        ok, err = send_email_sync(email, "Your Password Reset Code - MBM Event System", html_mail)
        if ok:
            flash(f"A 6-digit verification code has been emailed to {email}.", "success")
        else:
            flash(f"SMTP could not send ({err}). If running on PythonAnywhere Free, outbound SMTP is blocked by the host.", "warning")
        return redirect(url_for("reset_password", email=email))

    return render_template("forgot_password.html")


@app.route("/reset-password", methods=["GET", "POST"])
def reset_password():
    prefill_email = request.args.get("email", "")
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        code = request.form.get("code", "").strip()
        new_pw = request.form.get("new_password", "")
        confirm_pw = request.form.get("confirm_password", "")

        if len(new_pw) < 6 or new_pw != confirm_pw:
            flash("Passwords must match and be at least 6 characters long.", "danger")
            return redirect(url_for("reset_password", email=email))

        db = get_db()
        user = db.execute("SELECT * FROM users WHERE lower(email) = ?", (email,)).fetchone()
        if not user or not user["reset_code"] or user["reset_code"] != code:
            flash("Invalid verification code.", "danger")
            return redirect(url_for("reset_password", email=email))

        if user["reset_expires"] and now_myt() > user["reset_expires"]:
            flash("Verification code has expired. Please request a new one.", "danger")
            return redirect(url_for("forgot_password"))

        db.execute(
            "UPDATE users SET password_hash = ?, reset_code = NULL, reset_expires = NULL, must_change_password = 0 WHERE id = ?",
            (generate_password_hash(new_pw), user["id"]),
        )
        db.commit()

        send_email_async(
            email,
            "Password Changed Successfully",
            build_email_card("Password Updated", "Security Notification", f"<p>Hi <strong>{user['full_name']}</strong>,</p><p>Your password was reset on {now_myt()}.</p>"),
        )
        flash("Your password has been reset! You can now log in.", "success")
        return redirect(url_for("index"))

    return render_template("reset_password.html", email=prefill_email)


@app.route("/change-password", methods=["GET", "POST"])
@login_required()
def change_password():
    user = current_user()
    if request.method == "POST":
        current_pw = request.form.get("current_password", "")
        new_pw = request.form.get("new_password", "")
        confirm_pw = request.form.get("confirm_password", "")

        if not check_password_hash(user["password_hash"], current_pw):
            flash("Current / temporary password is incorrect.", "danger")
            return redirect(url_for("change_password"))
        if len(new_pw) < 6 or new_pw != confirm_pw:
            flash("New passwords must match and be at least 6 characters.", "danger")
            return redirect(url_for("change_password"))
        if new_pw == current_pw:
            flash("Please choose a different password from your temporary password.", "warning")
            return redirect(url_for("change_password"))

        db = get_db()
        db.execute(
            "UPDATE users SET password_hash = ?, must_change_password = 0 WHERE id = ?",
            (generate_password_hash(new_pw), user["id"]),
        )
        db.commit()

        send_email_async(
            user["email"],
            "Account Password Updated",
            build_email_card("Password Changed", "Account Security Notice", f"<p>Hi <strong>{user['full_name']}</strong>,</p><p>Your password was updated on {now_myt()}.</p>"),
        )
        flash("Password updated successfully!", "success")
        return redirect(url_for("dashboard_redirect"))

    return render_template("change_password.html", forced=(user["must_change_password"] == 1))


@app.route("/logout")
def logout():
    session.clear()
    flash("You have been logged out.", "info")
    return redirect(url_for("index"))


# ==============================================================================
# ROUTES: MASTER ADMIN (OVERALL PEOPLE ENTERED + CSV DOWNLOADS + CREATE ADMINS)
# ==============================================================================
@app.route("/master")
@login_required(role="master_admin")
def master_dashboard():
    db = get_db()
    filter_event_id = request.args.get("event_id", "").strip()
    search_q = request.args.get("q", "").strip()

    events = db.execute(
        """SELECT e.*, u.email AS admin_email, u.full_name AS admin_name, u.must_change_password,
                  (SELECT COUNT(*) FROM event_participants ep WHERE ep.event_id = e.id) AS participant_count,
                  (SELECT COUNT(DISTINCT c.user_id) FROM checkins c WHERE c.event_id = e.id) AS entered_unique_count,
                  (SELECT COUNT(*) FROM booths b WHERE b.event_id = e.id) AS booth_count,
                  (SELECT COUNT(*) FROM checkins c WHERE c.event_id = e.id) AS checkin_count
           FROM events e
           JOIN users u ON u.id = e.admin_user_id
           ORDER BY e.id DESC"""
    ).fetchall()

    totals = {
        "events": len(events),
        "participants": db.execute("SELECT COUNT(*) FROM users WHERE role = 'participant'").fetchone()[0],
        "entered_people": db.execute("SELECT COUNT(DISTINCT user_id) FROM checkins").fetchone()[0],
        "checkins": db.execute("SELECT COUNT(*) FROM checkins").fetchone()[0],
        "redemptions": db.execute("SELECT COUNT(*) FROM redemptions").fetchone()[0],
    }

    sql = """
        SELECT e.id AS event_id, e.name AS event_name, e.organizer,
               u.participant_code, u.full_name, u.email, u.phone,
               COALESCE(ep.total_points, 0) AS total_points,
               MIN(c.checkin_time) AS first_entry_time,
               MAX(COALESCE(c.checkout_time, c.checkin_time)) AS last_activity_time,
               COUNT(c.id) AS total_scans,
               COUNT(DISTINCT c.booth_id) AS unique_booths
        FROM checkins c
        JOIN users u ON u.id = c.user_id
        JOIN events e ON e.id = c.event_id
        LEFT JOIN event_participants ep ON ep.event_id = c.event_id AND ep.user_id = c.user_id
        WHERE 1=1
    """
    params = []
    if filter_event_id:
        sql += " AND c.event_id = ?"
        params.append(filter_event_id)
    if search_q:
        sql += " AND (u.full_name LIKE ? OR u.email LIKE ? OR u.participant_code LIKE ? OR e.name LIKE ?)"
        like = f"%{search_q}%"
        params.extend([like, like, like, like])

    sql += " GROUP BY c.event_id, c.user_id ORDER BY first_entry_time DESC"
    entered_people = db.execute(sql, params).fetchall()

    return render_template(
        "master_dashboard.html",
        events=events,
        totals=totals,
        entered_people=entered_people,
        filter_event_id=filter_event_id,
        search_q=search_q,
    )


@app.route("/master/export-entered-csv")
@login_required(role="master_admin")
def master_export_entered_csv():
    db = get_db()
    event_id = request.args.get("event_id", "").strip()
    sql = """
        SELECT e.name AS event_name, e.organizer,
               u.participant_code, u.full_name, u.email, u.phone,
               COALESCE(ep.total_points, 0) AS total_points,
               MIN(c.checkin_time) AS first_entry_time,
               MAX(COALESCE(c.checkout_time, c.checkin_time)) AS last_activity_time,
               COUNT(c.id) AS total_scans,
               COUNT(DISTINCT c.booth_id) AS unique_booths_visited,
               SUM(CASE WHEN c.status = 'checked_out' THEN 1 ELSE 0 END) AS completed_booths,
               (SELECT COUNT(*) FROM redemptions r WHERE r.event_id = c.event_id AND r.user_id = c.user_id) AS prizes_redeemed
        FROM checkins c
        JOIN users u ON u.id = c.user_id
        JOIN events e ON e.id = c.event_id
        LEFT JOIN event_participants ep ON ep.event_id = c.event_id AND ep.user_id = c.user_id
    """
    params = []
    if event_id:
        sql += " WHERE c.event_id = ?"
        params.append(event_id)
    sql += " GROUP BY c.event_id, c.user_id ORDER BY e.name ASC, first_entry_time DESC"

    rows = db.execute(sql, params).fetchall()
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([
        "Event Name", "Organizer", "Participant ID", "Full Name", "Email", "Phone",
        "Total Points", "First Entry Time", "Last Activity Time",
        "Total Booth Entries", "Unique Booths Visited", "Completed Booths", "Prizes Redeemed",
    ])
    for r in rows:
        writer.writerow([
            r["event_name"], r["organizer"], r["participant_code"], r["full_name"],
            r["email"], r["phone"], r["total_points"], r["first_entry_time"],
            r["last_activity_time"], r["total_scans"], r["unique_booths_visited"],
            r["completed_booths"], r["prizes_redeemed"],
        ])
    fname = f"overall_entered_event_{event_id}.csv" if event_id else "overall_people_entered_all_events.csv"
    return Response(output.getvalue(), mimetype="text/csv", headers={"Content-Disposition": f"attachment; filename={fname}"})


@app.route("/master/export-registered-csv")
@login_required(role="master_admin")
def master_export_registered_csv():
    db = get_db()
    event_id = request.args.get("event_id", "").strip()
    sql = """
        SELECT e.name AS event_name, e.organizer, u.participant_code, u.full_name, u.email, u.phone,
               ep.total_points, ep.joined_at,
               (SELECT COUNT(*) FROM checkins c WHERE c.event_id = ep.event_id AND c.user_id = ep.user_id) AS total_entries
        FROM event_participants ep
        JOIN users u ON u.id = ep.user_id
        JOIN events e ON e.id = ep.event_id
    """
    params = []
    if event_id:
        sql += " WHERE ep.event_id = ?"
        params.append(event_id)
    sql += " ORDER BY e.name ASC, ep.joined_at DESC"

    rows = db.execute(sql, params).fetchall()
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Event Name", "Organizer", "Participant ID", "Full Name", "Email", "Phone", "Total Points", "Registered At", "Entered Event?", "Total Booth Scans"])
    for r in rows:
        writer.writerow([
            r["event_name"], r["organizer"], r["participant_code"], r["full_name"], r["email"],
            r["phone"], r["total_points"], r["joined_at"], "Yes" if r["total_entries"] > 0 else "No", r["total_entries"],
        ])
    fname = f"all_registered_event_{event_id}.csv" if event_id else "all_registered_participants.csv"
    return Response(output.getvalue(), mimetype="text/csv", headers={"Content-Disposition": f"attachment; filename={fname}"})


@app.route("/master/export-logs-csv")
@login_required(role="master_admin")
def master_export_logs_csv():
    db = get_db()
    event_id = request.args.get("event_id", "").strip()
    sql = """
        SELECT e.name AS event_name, b.name AS booth_name, u.participant_code, u.full_name,
               u.email, u.phone, c.checkin_time, c.checkout_time, c.status, c.points_earned
        FROM checkins c
        JOIN events e ON e.id = c.event_id
        JOIN booths b ON b.id = c.booth_id
        JOIN users u ON u.id = c.user_id
    """
    params = []
    if event_id:
        sql += " WHERE c.event_id = ?"
        params.append(event_id)
    sql += " ORDER BY c.id DESC"

    rows = db.execute(sql, params).fetchall()
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Event Name", "Booth / Program", "Participant ID", "Full Name", "Email", "Phone", "Check-In Time", "Check-Out Time", "Status", "Points Earned"])
    for r in rows:
        writer.writerow([
            r["event_name"], r["booth_name"], r["participant_code"], r["full_name"], r["email"],
            r["phone"], r["checkin_time"], r["checkout_time"] or "", r["status"], r["points_earned"],
        ])
    fname = f"detailed_scan_logs_event_{event_id}.csv" if event_id else "overall_detailed_scan_logs.csv"
    return Response(output.getvalue(), mimetype="text/csv", headers={"Content-Disposition": f"attachment; filename={fname}"})


@app.route("/master/create-event-admin", methods=["POST"])
@login_required(role="master_admin")
def master_create_event_admin():
    event_name = request.form.get("event_name", "").strip()
    organizer = request.form.get("organizer", "").strip()
    email = request.form.get("email", "").strip().lower()
    admin_name = request.form.get("admin_name", "").strip() or f"{organizer} Admin"

    if not event_name or not organizer or not email:
        flash("Nama Event, Organizer, and Email are all required.", "danger")
        return redirect(url_for("master_dashboard"))

    db = get_db()
    if db.execute("SELECT id FROM users WHERE lower(email) = ?", (email,)).fetchone():
        flash(f"An account with email {email} already exists.", "danger")
        return redirect(url_for("master_dashboard"))

    temp_pw = generate_temp_password(10)
    ts = now_myt()
    cur = db.execute(
        """INSERT INTO users (full_name, email, phone, password_hash, role, must_change_password, created_at)
           VALUES (?, ?, '', ?, 'event_admin', 1, ?)""",
        (admin_name, email, generate_password_hash(temp_pw), ts),
    )
    admin_uid = cur.lastrowid

    base_slug = slugify(event_name)
    slug = base_slug
    counter = 1
    while db.execute("SELECT id FROM events WHERE slug = ?", (slug,)).fetchone():
        slug = f"{base_slug}-{counter}"
        counter += 1

    ev_cur = db.execute(
        """INSERT INTO events (slug, name, organizer, admin_user_id, tagline, event_dates, venue,
           description, announcement, primary_color, accent_color, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            slug, event_name, organizer, admin_uid,
            f"Organized by {organizer}", "Upcoming 2026", "Main Convention Hall",
            f"Official interactive event portal for {event_name}.",
            f"Welcome to {event_name}! Show your QR code to booth staff to Check In & Check Out.",
            "#4F39C8", "#7C3AED", ts,
        ),
    )
    event_id = ev_cur.lastrowid

    db.execute(
        """INSERT INTO booths (event_id, name, description, location, min_stay_seconds, points_reward, icon_emoji, created_at)
           VALUES (?, ?, ?, ?, 60, 1, '🏛️', ?)""",
        (event_id, "Main Program Booth", "Customize this booth or add more from your dashboard.", "Main Hall", ts),
    )
    db.execute(
        """INSERT INTO prizes (event_id, name, description, min_points, stock, icon_emoji)
           VALUES (?, 'Event Starter Prize', 'Customizable reward for active participants.', 5, 100, '🎁')""",
        (event_id,),
    )
    db.commit()

    login_link = request.host_url.rstrip("/") + url_for("index")
    event_public_link = request.host_url.rstrip("/") + url_for("event_landing", slug=slug)
    html_mail = build_email_card(
        f"You're Invited as Event Admin: {event_name}",
        f"Organized by {organizer}",
        f"<p>Hi <strong>{admin_name}</strong>,</p>"
        f"<p>Master Admin has created your Event Admin account for <strong>{event_name}</strong> (Organizer: <strong>{organizer}</strong>).</p>"
        f"<div style='background:#f3f4f6;padding:16px;border-radius:12px;margin:16px 0;'>"
        f"<div><strong>Login Portal:</strong> <a href='{login_link}'>{login_link}</a></div>"
        f"<div><strong>Your Event Public Page:</strong> <a href='{event_public_link}'>{event_public_link}</a></div>"
        f"<div style='margin-top:8px;'><strong>Email:</strong> {email}</div>"
        f"<div><strong>Temporary Password:</strong> <code style='background:#e0e7ff;padding:3px 8px;border-radius:6px;font-weight:bold;color:#3730a3;'>{temp_pw}</code></div>"
        f"</div><p><strong>Important:</strong> You must change this temporary password immediately on first login.</p>",
    )
    ok, err = send_email_sync(email, f"Event Admin Credentials - {event_name}", html_mail)
    if ok:
        flash(f"Event Admin created for '{event_name}'! Credentials emailed to {email} (Temp Password: {temp_pw}).", "success")
    else:
        flash(f"Event Admin created for '{event_name}', but SMTP email failed ({err}). Share Temp Password manually: {temp_pw}", "warning")
    return redirect(url_for("master_dashboard"))


@app.route("/master/reset-admin-pw/<int:user_id>", methods=["POST"])
@login_required(role="master_admin")
def master_reset_admin_pw(user_id):
    db = get_db()
    user = db.execute("SELECT * FROM users WHERE id = ? AND role = 'event_admin'", (user_id,)).fetchone()
    if not user:
        flash("Event Admin not found.", "danger")
        return redirect(url_for("master_dashboard"))

    temp_pw = generate_temp_password(10)
    db.execute("UPDATE users SET password_hash = ?, must_change_password = 1 WHERE id = ?", (generate_password_hash(temp_pw), user_id))
    db.commit()

    html_mail = build_email_card(
        "Temporary Password Reset by Master Admin",
        "MBM Event Management System",
        f"<p>Hi <strong>{user['full_name']}</strong>,</p><p>Your new temporary password is:</p>"
        f"<p style='font-size:18px;font-family:monospace;background:#eef2ff;padding:12px;border-radius:8px;color:#3730a3;'><strong>{temp_pw}</strong></p>",
    )
    ok, err = send_email_sync(user["email"], "Event Admin Password Reset", html_mail)
    if ok:
        flash(f"New temporary password sent to {user['email']} (Temp: {temp_pw}).", "success")
    else:
        flash(f"Password reset (Temp: {temp_pw}), but SMTP failed: {err}", "warning")
    return redirect(url_for("master_dashboard"))


@app.route("/master/delete-event/<int:event_id>", methods=["POST"])
@login_required(role="master_admin")
def master_delete_event(event_id):
    db = get_db()
    ev = db.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
    if ev:
        db.execute("DELETE FROM events WHERE id = ?", (event_id,))
        db.execute("DELETE FROM users WHERE id = ? AND role = 'event_admin'", (ev["admin_user_id"],))
        db.commit()
        flash(f"Event '{ev['name']}' and its admin account have been deleted.", "info")
    return redirect(url_for("master_dashboard"))


# ==============================================================================
# ROUTES: EVENT / BOOTH ADMIN DASHBOARD & QR SCANNER
# ==============================================================================
@app.route("/admin")
@login_required(role="event_admin")
def admin_dashboard():
    event = get_admin_event()
    if not event:
        flash("No event is assigned to this admin account.", "danger")
        return redirect(url_for("logout"))

    db = get_db()
    eid = event["id"]

    stats = {
        "participants": db.execute("SELECT COUNT(*) FROM event_participants WHERE event_id = ?", (eid,)).fetchone()[0],
        "checkins": db.execute("SELECT COUNT(*) FROM checkins WHERE event_id = ?", (eid,)).fetchone()[0],
        "points": db.execute("SELECT COALESCE(SUM(total_points), 0) FROM event_participants WHERE event_id = ?", (eid,)).fetchone()[0],
        "redeemed": db.execute("SELECT COUNT(*) FROM redemptions WHERE event_id = ?", (eid,)).fetchone()[0],
    }

    top_booths = db.execute(
        """SELECT b.*, COUNT(c.id) AS total_entries, COUNT(DISTINCT c.user_id) AS unique_visitors,
                  COALESCE(SUM(c.points_earned), 0) AS points_awarded
           FROM booths b LEFT JOIN checkins c ON c.booth_id = b.id
           WHERE b.event_id = ? GROUP BY b.id ORDER BY points_awarded DESC, total_entries DESC""",
        (eid,),
    ).fetchall()

    hours_labels = [f"{h:02d}:00" for h in range(8, 21)]
    in_map = {h: 0 for h in hours_labels}
    out_map = {h: 0 for h in hours_labels}
    for r in db.execute("SELECT checkin_time, checkout_time FROM checkins WHERE event_id = ?", (eid,)).fetchall():
        if r["checkin_time"] and len(r["checkin_time"]) >= 13:
            hr = r["checkin_time"][11:13] + ":00"
            if hr in in_map:
                in_map[hr] += 1
        if r["checkout_time"] and len(r["checkout_time"]) >= 13:
            hr = r["checkout_time"][11:13] + ":00"
            if hr in out_map:
                out_map[hr] += 1

    chart_data = {
        "labels": hours_labels,
        "checkins": [in_map[h] for h in hours_labels],
        "checkouts": [out_map[h] for h in hours_labels],
    }

    recent_logs = db.execute(
        """SELECT c.*, u.full_name, u.participant_code, b.name AS booth_name
           FROM checkins c JOIN users u ON u.id = c.user_id JOIN booths b ON b.id = c.booth_id
           WHERE c.event_id = ? ORDER BY c.id DESC LIMIT 8""",
        (eid,),
    ).fetchall()

    return render_template(
        "admin_dashboard.html", event=event, active_nav="dashboard",
        stats=stats, top_booths=top_booths, chart_data=chart_data, recent_logs=recent_logs,
    )


@app.route("/admin/booths", methods=["GET", "POST"])
@login_required(role="event_admin")
def admin_booths():
    event = get_admin_event()
    db = get_db()

    if request.method == "POST":
        booth_id = request.form.get("booth_id", "").strip()
        name = request.form.get("name", "").strip()
        description = request.form.get("description", "").strip()
        details = request.form.get("details", "").strip()
        location = request.form.get("location", "").strip()
        min_stay = max(5, int(request.form.get("min_stay_seconds", 60) or 60))
        points = max(1, int(request.form.get("points_reward", 1) or 1))
        icon_emoji = request.form.get("icon_emoji", "🏛️").strip() or "🏛️"
        is_active = 1 if request.form.get("is_active") == "1" else 0

        if not name:
            flash("Booth / Program name is required.", "danger")
            return redirect(url_for("admin_booths"))

        existing = None
        if booth_id:
            existing = db.execute("SELECT * FROM booths WHERE id = ? AND event_id = ?", (booth_id, event["id"])).fetchone()
            if not existing:
                flash("Booth not found.", "danger")
                return redirect(url_for("admin_booths"))

        # --- pictures: profile, cover/background, gallery ---
        profile = existing["profile_image"] if existing else ""
        cover = existing["cover_image"] if existing else ""
        gallery = parse_gallery(existing["gallery"]) if existing else []

        if request.form.get("remove_profile") == "1":
            delete_media(profile)
            profile = ""
        if request.form.get("remove_cover") == "1":
            delete_media(cover)
            cover = ""
        for gpath in request.form.getlist("remove_gallery"):
            if gpath in gallery:
                gallery.remove(gpath)
                delete_media(gpath)

        new_profile = save_image(request.files.get("profile_image"))
        if new_profile:
            delete_media(profile)
            profile = new_profile
        new_cover = save_image(request.files.get("cover_image"))
        if new_cover:
            delete_media(cover)
            cover = new_cover
        for f in request.files.getlist("gallery_images"):
            p = save_image(f)
            if p and len(gallery) < 12:
                gallery.append(p)
        gallery_json = json.dumps(gallery)

        if existing:
            db.execute(
                """UPDATE booths SET name=?, description=?, details=?, location=?, min_stay_seconds=?,
                   points_reward=?, icon_emoji=?, is_active=?, profile_image=?, cover_image=?, gallery=?
                   WHERE id=? AND event_id=?""",
                (name, description, details, location, min_stay, points, icon_emoji, is_active,
                 profile, cover, gallery_json, booth_id, event["id"]),
            )
            flash(f"Program / Booth '{name}' updated!", "success")
        else:
            db.execute(
                """INSERT INTO booths (event_id, name, description, details, location, min_stay_seconds, points_reward,
                   icon_emoji, is_active, profile_image, cover_image, gallery, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?)""",
                (event["id"], name, description, details, location, min_stay, points, icon_emoji,
                 profile, cover, gallery_json, now_myt()),
            )
            flash(f"New Program / Booth '{name}' created!", "success")
        db.commit()
        return redirect(url_for("admin_booths"))

    booths = db.execute(
        """SELECT b.*, COUNT(c.id) AS total_entries,
                  SUM(CASE WHEN c.status = 'checked_in' THEN 1 ELSE 0 END) AS active_inside,
                  SUM(CASE WHEN c.status = 'checked_out' THEN 1 ELSE 0 END) AS completed_count,
                  COUNT(DISTINCT c.user_id) AS unique_visitors,
                  COALESCE(SUM(c.points_earned), 0) AS total_points_given
           FROM booths b LEFT JOIN checkins c ON c.booth_id = b.id
           WHERE b.event_id = ? GROUP BY b.id ORDER BY b.id DESC""",
        (event["id"],),
    ).fetchall()
    return render_template("admin_booths.html", event=event, booths=booths, active_nav="booths")


@app.route("/admin/booths/delete/<int:booth_id>", methods=["POST"])
@login_required(role="event_admin")
def admin_delete_booth(booth_id):
    event = get_admin_event()
    db = get_db()
    booth = db.execute("SELECT * FROM booths WHERE id = ? AND event_id = ?", (booth_id, event["id"])).fetchone()
    if booth:
        delete_media(booth["profile_image"])
        delete_media(booth["cover_image"])
        for gpath in parse_gallery(booth["gallery"]):
            delete_media(gpath)
    db.execute("DELETE FROM booths WHERE id = ? AND event_id = ?", (booth_id, event["id"]))
    db.commit()
    flash("Booth deleted.", "info")
    return redirect(url_for("admin_booths"))


@app.route("/admin/scanner")
@login_required(role="event_admin")
def admin_scanner():
    event = get_admin_event()
    booths = get_db().execute("SELECT * FROM booths WHERE event_id = ? AND is_active = 1 ORDER BY name", (event["id"],)).fetchall()
    return render_template("admin_scanner.html", event=event, booths=booths, active_nav="scanner")


@app.route("/admin/api/booth-inside")
@login_required(role="event_admin")
def admin_api_booth_inside():
    event = get_admin_event()
    booth_id = request.args.get("booth_id", "").strip()
    if not booth_id:
        return jsonify({"ok": True, "inside": []})

    db = get_db()
    booth = db.execute("SELECT * FROM booths WHERE id = ? AND event_id = ?", (booth_id, event["id"])).fetchone()
    if not booth:
        return jsonify({"ok": True, "inside": []})

    rows = db.execute(
        """SELECT c.id, c.checkin_time, u.full_name, u.participant_code
           FROM checkins c JOIN users u ON u.id = c.user_id
           WHERE c.event_id = ? AND c.booth_id = ? AND c.status = 'checked_in'
           ORDER BY c.id DESC""",
        (event["id"], booth_id),
    ).fetchall()

    now_dt = now_myt_dt()
    inside = []
    for r in rows:
        start_dt = datetime.strptime(r["checkin_time"], "%Y-%m-%d %H:%M:%S")
        elapsed = max(0, int((now_dt - start_dt).total_seconds()))
        rem = max(0, booth["min_stay_seconds"] - elapsed)
        inside.append({
            "id": r["id"], "full_name": r["full_name"], "participant_code": r["participant_code"],
            "checkin_time": r["checkin_time"], "elapsed": elapsed, "remaining": rem, "ready": rem == 0,
        })
    return jsonify({"ok": True, "min_stay_seconds": booth["min_stay_seconds"], "inside": inside})


@app.route("/admin/api/scan-checkin", methods=["POST"])
@login_required(role="event_admin")
def admin_api_scan_checkin():
    """Staff QR Scan: 1st scan = Check-In (starts timer), 2nd scan = Check-Out (enforces stay timer & awards points)."""
    event = get_admin_event()
    data = request.get_json(silent=True) or {}
    code = (data.get("participant_code") or "").strip().upper()
    booth_id = data.get("booth_id")
    mode = data.get("mode", "auto")
    allow_early = bool(data.get("allow_early", False))

    db = get_db()
    participant = db.execute("SELECT * FROM users WHERE upper(participant_code) = ? AND role = 'participant'", (code,)).fetchone()
    if not participant:
        return jsonify({"ok": False, "message": f"Participant ID '{code}' not found."}), 404

    booth = db.execute("SELECT * FROM booths WHERE id = ? AND event_id = ?", (booth_id, event["id"])).fetchone()
    if not booth:
        return jsonify({"ok": False, "message": "Please select a valid booth."}), 400

    ts = now_myt()
    now_dt = now_myt_dt()
    db.execute(
        "INSERT OR IGNORE INTO event_participants (event_id, user_id, total_points, joined_at) VALUES (?, ?, 0, ?)",
        (event["id"], participant["id"], ts),
    )

    open_ci = db.execute(
        """SELECT * FROM checkins
           WHERE event_id = ? AND booth_id = ? AND user_id = ? AND status = 'checked_in'
           ORDER BY id DESC LIMIT 1""",
        (event["id"], booth["id"], participant["id"]),
    ).fetchone()

    if mode == "checkin" or (mode == "auto" and not open_ci):
        if open_ci:
            start_dt = datetime.strptime(open_ci["checkin_time"], "%Y-%m-%d %H:%M:%S")
            rem = max(0, booth["min_stay_seconds"] - max(0, int((now_dt - start_dt).total_seconds())))
            return jsonify({"ok": False, "action": "already_in", "message": f"{participant['full_name']} is ALREADY checked in ({rem}s left)."})
        db.execute(
            "INSERT INTO checkins (event_id, booth_id, user_id, checkin_time, status, points_earned) VALUES (?, ?, ?, ?, 'checked_in', 0)",
            (event["id"], booth["id"], participant["id"], ts),
        )
        db.commit()
        return jsonify({
            "ok": True, "action": "checked_in",
            "message": f"CHECKED IN: {participant['full_name']} ({participant['participant_code']}) at {booth['name']}. Timer started ({booth['min_stay_seconds']}s)!",
        })

    if not open_ci:
        return jsonify({"ok": False, "action": "not_checked_in", "message": f"{participant['full_name']} has NOT checked in at {booth['name']} yet. Scan them IN first!"}), 400

    start_dt = datetime.strptime(open_ci["checkin_time"], "%Y-%m-%d %H:%M:%S")
    elapsed = max(0, int((now_dt - start_dt).total_seconds()))
    remaining = max(0, booth["min_stay_seconds"] - elapsed)
    if remaining > 0 and not allow_early:
        return jsonify({"ok": False, "action": "too_early", "remaining": remaining, "message": f"TOO EARLY: {participant['full_name']} must stay {remaining}s more before check-out!"}), 400

    pts = booth["points_reward"]
    db.execute("UPDATE checkins SET checkout_time = ?, status = 'checked_out', points_earned = ? WHERE id = ?", (ts, pts, open_ci["id"]))
    db.execute("UPDATE event_participants SET total_points = total_points + ? WHERE event_id = ? AND user_id = ?", (pts, event["id"], participant["id"]))
    db.commit()

    ep = db.execute("SELECT total_points FROM event_participants WHERE event_id = ? AND user_id = ?", (event["id"], participant["id"])).fetchone()
    send_email_async(
        participant["email"],
        f"You earned +{pts} pt(s) at {booth['name']}!",
        build_email_card(
            "Check-Out Successful!", event["name"],
            f"<p>Hi <strong>{participant['full_name']}</strong>,</p>"
            f"<p>Booth staff scanned you out from <strong>{booth['name']}</strong> and you earned <strong>+{pts} point(s)</strong>!</p>"
            f"<p>Your new total: <strong>{ep['total_points']} pts</strong>.</p>",
            event["primary_color"],
        ),
    )
    return jsonify({
        "ok": True, "action": "checked_out",
        "message": f"CHECKED OUT: {participant['full_name']} earned +{pts} pt(s)! New total: {ep['total_points']} pts.",
    })


@app.route("/admin/prizes", methods=["GET", "POST"])
@login_required(role="event_admin")
def admin_prizes():
    event = get_admin_event()
    db = get_db()
    if request.method == "POST":
        prize_id = request.form.get("prize_id", "").strip()
        name = request.form.get("name", "").strip()
        description = request.form.get("description", "").strip()
        min_points = max(1, int(request.form.get("min_points", 10) or 10))
        stock = max(0, int(request.form.get("stock", 100) or 100))
        icon_emoji = request.form.get("icon_emoji", "🎁").strip() or "🎁"
        if not name:
            flash("Prize name is required.", "danger")
            return redirect(url_for("admin_prizes"))
        if prize_id:
            db.execute("UPDATE prizes SET name=?, description=?, min_points=?, stock=?, icon_emoji=? WHERE id=? AND event_id=?",
                       (name, description, min_points, stock, icon_emoji, prize_id, event["id"]))
            flash(f"Prize '{name}' updated!", "success")
        else:
            db.execute("INSERT INTO prizes (event_id, name, description, min_points, stock, icon_emoji) VALUES (?, ?, ?, ?, ?, ?)",
                       (event["id"], name, description, min_points, stock, icon_emoji))
            flash(f"Prize '{name}' added!", "success")
        db.commit()
        return redirect(url_for("admin_prizes"))

    prizes = db.execute(
        "SELECT p.*, (SELECT COUNT(*) FROM redemptions r WHERE r.prize_id = p.id) AS redeemed_count FROM prizes p WHERE p.event_id = ? ORDER BY p.min_points ASC",
        (event["id"],),
    ).fetchall()
    redemptions = db.execute(
        """SELECT r.*, u.full_name, u.participant_code, p.name AS prize_name
           FROM redemptions r JOIN users u ON u.id = r.user_id JOIN prizes p ON p.id = r.prize_id
           WHERE r.event_id = ? ORDER BY r.id DESC LIMIT 20""",
        (event["id"],),
    ).fetchall()
    return render_template("admin_prizes.html", event=event, prizes=prizes, redemptions=redemptions, active_nav="prizes")


@app.route("/admin/prizes/delete/<int:prize_id>", methods=["POST"])
@login_required(role="event_admin")
def admin_delete_prize(prize_id):
    event = get_admin_event()
    db = get_db()
    db.execute("DELETE FROM prizes WHERE id = ? AND event_id = ?", (prize_id, event["id"]))
    db.commit()
    flash("Prize deleted.", "info")
    return redirect(url_for("admin_prizes"))


@app.route("/admin/api/participant-lookup")
@login_required(role="event_admin")
def admin_api_participant_lookup():
    event = get_admin_event()
    code = request.args.get("code", "").strip().upper()
    db = get_db()
    user = db.execute("SELECT * FROM users WHERE upper(participant_code) = ? AND role = 'participant'", (code,)).fetchone()
    if not user:
        return jsonify({"ok": False, "message": f"Participant ID '{code}' not found."}), 404

    ep = db.execute("SELECT * FROM event_participants WHERE event_id = ? AND user_id = ?", (event["id"], user["id"])).fetchone()
    pts = ep["total_points"] if ep else 0
    prizes = db.execute("SELECT * FROM prizes WHERE event_id = ? ORDER BY min_points DESC", (event["id"],)).fetchall()
    redeemed_ids = {r["prize_id"] for r in db.execute("SELECT prize_id FROM redemptions WHERE event_id = ? AND user_id = ?", (event["id"], user["id"])).fetchall()}

    return jsonify({
        "ok": True,
        "user": {"id": user["id"], "full_name": user["full_name"], "email": user["email"], "participant_code": user["participant_code"], "total_points": pts},
        "prizes": [
            {
                "id": p["id"], "name": p["name"], "min_points": p["min_points"], "stock": p["stock"], "icon_emoji": p["icon_emoji"],
                "eligible": pts >= p["min_points"] and p["stock"] > 0 and p["id"] not in redeemed_ids,
                "already_redeemed": p["id"] in redeemed_ids,
            }
            for p in prizes
        ],
    })


@app.route("/admin/api/redeem-prize", methods=["POST"])
@login_required(role="event_admin")
def admin_api_redeem_prize():
    event = get_admin_event()
    admin = current_user()
    data = request.get_json(silent=True) or {}
    code = (data.get("participant_code") or "").strip().upper()
    prize_id = data.get("prize_id")

    db = get_db()
    user = db.execute("SELECT * FROM users WHERE upper(participant_code) = ?", (code,)).fetchone()
    prize = db.execute("SELECT * FROM prizes WHERE id = ? AND event_id = ?", (prize_id, event["id"])).fetchone()
    if not user or not prize:
        return jsonify({"ok": False, "message": "Invalid participant or prize."}), 400

    ep = db.execute("SELECT total_points FROM event_participants WHERE event_id = ? AND user_id = ?", (event["id"], user["id"])).fetchone()
    pts = ep["total_points"] if ep else 0
    if pts < prize["min_points"]:
        return jsonify({"ok": False, "message": f"Insufficient points ({pts}/{prize['min_points']} pts)."}), 400
    if prize["stock"] <= 0:
        return jsonify({"ok": False, "message": "This prize is out of stock."}), 400
    if db.execute("SELECT id FROM redemptions WHERE event_id = ? AND prize_id = ? AND user_id = ?", (event["id"], prize["id"], user["id"])).fetchone():
        return jsonify({"ok": False, "message": "Participant already redeemed this prize."}), 400

    ts = now_myt()
    db.execute(
        "INSERT INTO redemptions (event_id, prize_id, user_id, redeemed_by_admin_id, points_at_redemption, redeemed_at) VALUES (?, ?, ?, ?, ?, ?)",
        (event["id"], prize["id"], user["id"], admin["id"], pts, ts),
    )
    db.execute("UPDATE prizes SET stock = stock - 1 WHERE id = ?", (prize["id"],))
    db.commit()

    send_email_async(
        user["email"],
        f"Prize Redeemed: {prize['name']} - {event['name']}",
        build_email_card(
            "Congratulations! Prize Redeemed", event["name"],
            f"<p>Hi <strong>{user['full_name']}</strong>,</p><p>You redeemed <strong>{prize['icon_emoji']} {prize['name']}</strong> at {ts}.</p>",
            event["primary_color"],
        ),
    )
    return jsonify({"ok": True, "message": f"Confirmed! {user['full_name']} redeemed {prize['name']}."})


@app.route("/admin/participants")
@login_required(role="event_admin")
def admin_participants():
    event = get_admin_event()
    db = get_db()
    q = request.args.get("q", "").strip()
    booth_filter = request.args.get("booth_id", "").strip()
    booths = db.execute("SELECT * FROM booths WHERE event_id = ? ORDER BY name", (event["id"],)).fetchall()

    sql = """
        SELECT u.id, u.full_name, u.email, u.phone, u.participant_code, ep.total_points, ep.joined_at,
               (SELECT COUNT(*) FROM checkins c WHERE c.event_id = ep.event_id AND c.user_id = u.id) AS visits,
               (SELECT COUNT(*) FROM redemptions r WHERE r.event_id = ep.event_id AND r.user_id = u.id) AS prizes_claimed
        FROM event_participants ep JOIN users u ON u.id = ep.user_id WHERE ep.event_id = ?
    """
    params = [event["id"]]
    if q:
        sql += " AND (u.full_name LIKE ? OR u.email LIKE ? OR u.participant_code LIKE ?)"
        like = f"%{q}%"
        params.extend([like, like, like])
    if booth_filter:
        sql += " AND EXISTS (SELECT 1 FROM checkins c2 WHERE c2.user_id = u.id AND c2.booth_id = ?)"
        params.append(booth_filter)
    sql += " ORDER BY ep.total_points DESC, ep.id DESC"
    participants = db.execute(sql, params).fetchall()
    return render_template("admin_participants.html", event=event, participants=participants, booths=booths, q=q, booth_filter=booth_filter, active_nav="participants")


@app.route("/admin/export-csv")
@login_required(role="event_admin")
def admin_export_csv():
    event = get_admin_event()
    rows = get_db().execute(
        """SELECT u.participant_code, u.full_name, u.email, u.phone, ep.total_points, ep.joined_at,
                  (SELECT COUNT(*) FROM checkins c WHERE c.event_id = ep.event_id AND c.user_id = u.id) AS total_entries,
                  (SELECT COUNT(*) FROM checkins c WHERE c.event_id = ep.event_id AND c.user_id = u.id AND c.status = 'checked_out') AS completed_booths,
                  (SELECT COUNT(*) FROM redemptions r WHERE r.event_id = ep.event_id AND r.user_id = u.id) AS prizes_redeemed
           FROM event_participants ep JOIN users u ON u.id = ep.user_id WHERE ep.event_id = ? ORDER BY ep.total_points DESC""",
        (event["id"],),
    ).fetchall()
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Participant ID", "Full Name", "Email", "Phone", "Total Points", "Joined At", "Total Entries", "Booths Completed", "Prizes Redeemed"])
    for r in rows:
        writer.writerow([r["participant_code"], r["full_name"], r["email"], r["phone"], r["total_points"], r["joined_at"], r["total_entries"], r["completed_booths"], r["prizes_redeemed"]])
    return Response(output.getvalue(), mimetype="text/csv", headers={"Content-Disposition": f"attachment; filename={event['slug']}_participants.csv"})


@app.route("/admin/push-email", methods=["GET", "POST"])
@login_required(role="event_admin")
def admin_push_email():
    event = get_admin_event()
    db = get_db()
    booths = db.execute("SELECT * FROM booths WHERE event_id = ? ORDER BY name", (event["id"],)).fetchall()

    if request.method == "POST":
        audience = request.form.get("audience", "all")
        booth_id = request.form.get("booth_id", "").strip()
        min_pts = int(request.form.get("min_points", 0) or 0)
        subject = request.form.get("subject", "").strip()
        message = request.form.get("message", "").strip()
        if not subject or not message:
            flash("Subject and message body are required.", "danger")
            return redirect(url_for("admin_push_email"))

        if audience == "booth" and booth_id:
            rows = db.execute("SELECT DISTINCT u.email FROM checkins c JOIN users u ON u.id = c.user_id WHERE c.event_id = ? AND c.booth_id = ?", (event["id"], booth_id)).fetchall()
            audience_label = f"Booth #{booth_id} Visitors"
        elif audience == "points":
            rows = db.execute("SELECT u.email FROM event_participants ep JOIN users u ON u.id = ep.user_id WHERE ep.event_id = ? AND ep.total_points >= ?", (event["id"], min_pts)).fetchall()
            audience_label = f"Participants with >= {min_pts} pts"
        else:
            rows = db.execute("SELECT u.email FROM event_participants ep JOIN users u ON u.id = ep.user_id WHERE ep.event_id = ?", (event["id"],)).fetchall()
            audience_label = "All Event Participants"

        recipients = [r["email"] for r in rows]
        if not recipients:
            flash("No participants matched the selected audience.", "warning")
            return redirect(url_for("admin_push_email"))

        html_mail = build_email_card(subject, f"{event['name']} • {event['organizer']}", f"<div>{message.replace(chr(10), '<br>')}</div>", event["primary_color"])
        send_bulk_emails_async(recipients, f"[{event['name']}] {subject}", html_mail)
        db.execute(
            "INSERT INTO email_logs (event_id, sent_by_user_id, audience, subject, body, recipient_count, sent_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (event["id"], current_user()["id"], audience_label, subject, message, len(recipients), now_myt()),
        )
        db.commit()
        flash(f"Push email queued for {len(recipients)} participant(s) via Gmail SMTP!", "success")
        return redirect(url_for("admin_push_email"))

    logs = db.execute("SELECT * FROM email_logs WHERE event_id = ? ORDER BY id DESC LIMIT 15", (event["id"],)).fetchall()
    return render_template("admin_push_email.html", event=event, booths=booths, logs=logs, active_nav="push_email")


@app.route("/admin/settings", methods=["GET", "POST"])
@login_required(role="event_admin")
def admin_settings():
    event = get_admin_event()
    db = get_db()
    if request.method == "POST":
        logo_url = request.form.get("logo_url", "").strip()
        banner_url = request.form.get("banner_url", "").strip()
        if request.form.get("remove_logo") == "1":
            delete_media(event["logo_url"])
            logo_url = ""
        if request.form.get("remove_banner") == "1":
            delete_media(event["banner_url"])
            banner_url = ""
        new_logo = save_image(request.files.get("logo_file"))
        if new_logo:
            delete_media(event["logo_url"])
            logo_url = new_logo
        new_banner = save_image(request.files.get("banner_file"))
        if new_banner:
            delete_media(event["banner_url"])
            banner_url = new_banner
        db.execute(
            """UPDATE events SET name=?, organizer=?, tagline=?, event_dates=?, venue=?,
               description=?, announcement=?, primary_color=?, accent_color=?, logo_url=?, banner_url=? WHERE id=?""",
            (
                request.form.get("name", "").strip() or event["name"],
                request.form.get("organizer", "").strip() or event["organizer"],
                request.form.get("tagline", "").strip(),
                request.form.get("event_dates", "").strip(),
                request.form.get("venue", "").strip(),
                request.form.get("description", "").strip(),
                request.form.get("announcement", "").strip(),
                request.form.get("primary_color", "#4F39C8").strip(),
                request.form.get("accent_color", "#7C3AED").strip(),
                logo_url,
                banner_url,
                event["id"],
            ),
        )
        db.commit()
        flash("Event page customization saved! All participant screens updated live.", "success")
        return redirect(url_for("admin_settings"))

    public_url = request.host_url.rstrip("/") + url_for("event_landing", slug=event["slug"])
    return render_template("admin_settings.html", event=event, public_url=public_url, active_nav="settings")


# ==============================================================================
# ROUTES: PARTICIPANT MOBILE APP UI (STAFF-SCAN ONLY + LIVE AUTO-SYNC)
# ==============================================================================
def load_participant_event(slug):
    db = get_db()
    event = db.execute("SELECT * FROM events WHERE slug = ?", (slug,)).fetchone()
    if not event:
        return None, None
    user = current_user()
    db.execute(
        "INSERT OR IGNORE INTO event_participants (event_id, user_id, total_points, joined_at) VALUES (?, ?, 0, ?)",
        (event["id"], user["id"], now_myt()),
    )
    db.commit()
    ep = db.execute("SELECT * FROM event_participants WHERE event_id = ? AND user_id = ?", (event["id"], user["id"])).fetchone()
    return event, ep


@app.route("/app/<slug>/api/status")
@login_required(role="participant")
def participant_api_status(slug):
    event, ep = load_participant_event(slug)
    if not event:
        return jsonify({"ok": False}), 404
    db = get_db()
    uid = current_user()["id"]

    active_ci = db.execute(
        """SELECT c.id, c.booth_id, c.checkin_time, b.name AS booth_name, b.min_stay_seconds, b.points_reward, b.icon_emoji
           FROM checkins c JOIN booths b ON b.id = c.booth_id
           WHERE c.event_id = ? AND c.user_id = ? AND c.status = 'checked_in' ORDER BY c.id DESC LIMIT 1""",
        (event["id"], uid),
    ).fetchone()

    active_data = None
    if active_ci:
        start_dt = datetime.strptime(active_ci["checkin_time"], "%Y-%m-%d %H:%M:%S")
        elapsed = max(0, int((now_myt_dt() - start_dt).total_seconds()))
        rem = max(0, active_ci["min_stay_seconds"] - elapsed)
        active_data = {
            "id": active_ci["id"], "booth_id": active_ci["booth_id"], "booth_name": active_ci["booth_name"],
            "icon_emoji": active_ci["icon_emoji"], "min_stay_seconds": active_ci["min_stay_seconds"],
            "points_reward": active_ci["points_reward"], "remaining_seconds": rem, "ready_for_checkout": rem == 0,
        }

    latest_out = db.execute(
        """SELECT c.id, c.booth_id, c.checkout_time, c.points_earned, b.name AS booth_name
           FROM checkins c JOIN booths b ON b.id = c.booth_id
           WHERE c.event_id = ? AND c.user_id = ? AND c.status = 'checked_out' ORDER BY c.id DESC LIMIT 1""",
        (event["id"], uid),
    ).fetchone()

    return jsonify({
        "ok": True,
        "total_points": ep["total_points"],
        "active_checkin": active_data,
        "latest_checkout": dict(latest_out) if latest_out else None,
    })


@app.route("/app/<slug>/home")
@login_required(role="participant")
def participant_home(slug):
    event, ep = load_participant_event(slug)
    if not event:
        flash("Event not found.", "danger")
        return redirect(url_for("index"))
    db = get_db()
    booths = db.execute("SELECT * FROM booths WHERE event_id = ? AND is_active = 1 ORDER BY id ASC", (event["id"],)).fetchall()
    active_ci = db.execute(
        """SELECT c.*, b.name AS booth_name, b.min_stay_seconds FROM checkins c JOIN booths b ON b.id = c.booth_id
           WHERE c.event_id = ? AND c.user_id = ? AND c.status = 'checked_in' ORDER BY c.id DESC LIMIT 1""",
        (event["id"], current_user()["id"]),
    ).fetchone()
    return render_template("p_home.html", event=event, ep=ep, booths=booths, active_ci=active_ci, tab="home")


@app.route("/app/<slug>/booth/<int:booth_id>")
@login_required(role="participant")
def participant_booth(slug, booth_id):
    event, ep = load_participant_event(slug)
    if not event:
        return redirect(url_for("index"))
    db = get_db()
    booth = db.execute("SELECT * FROM booths WHERE id = ? AND event_id = ?", (booth_id, event["id"])).fetchone()
    if not booth:
        flash("Booth not found.", "danger")
        return redirect(url_for("participant_home", slug=slug))

    open_ci = db.execute(
        "SELECT * FROM checkins WHERE event_id = ? AND booth_id = ? AND user_id = ? AND status = 'checked_in' ORDER BY id DESC LIMIT 1",
        (event["id"], booth_id, current_user()["id"]),
    ).fetchone()
    remaining_seconds = booth["min_stay_seconds"]
    if open_ci:
        start_dt = datetime.strptime(open_ci["checkin_time"], "%Y-%m-%d %H:%M:%S")
        remaining_seconds = max(0, booth["min_stay_seconds"] - max(0, int((now_myt_dt() - start_dt).total_seconds())))
    return render_template("p_booth.html", event=event, ep=ep, booth=booth, open_ci=open_ci, remaining_seconds=remaining_seconds, tab="home")


@app.route("/app/<slug>/checkout-success/<int:checkin_id>")
@login_required(role="participant")
def participant_checkout_success(slug, checkin_id):
    event, ep = load_participant_event(slug)
    if not event:
        return redirect(url_for("index"))
    ci = get_db().execute(
        """SELECT c.*, b.name AS booth_name FROM checkins c JOIN booths b ON b.id = c.booth_id
           WHERE c.id = ? AND c.event_id = ? AND c.user_id = ? AND c.status = 'checked_out'""",
        (checkin_id, event["id"], current_user()["id"]),
    ).fetchone()
    if not ci:
        return redirect(url_for("participant_home", slug=slug))
    return render_template("p_checkout_success.html", event=event, ep=ep, ci=ci, tab="points")


@app.route("/app/<slug>/points")
@login_required(role="participant")
def participant_points(slug):
    event, ep = load_participant_event(slug)
    if not event:
        return redirect(url_for("index"))
    db = get_db()
    prizes = db.execute("SELECT * FROM prizes WHERE event_id = ? ORDER BY min_points ASC", (event["id"],)).fetchall()
    history = db.execute(
        """SELECT c.*, b.name AS booth_name, b.icon_emoji FROM checkins c JOIN booths b ON b.id = c.booth_id
           WHERE c.event_id = ? AND c.user_id = ? AND c.status = 'checked_out' ORDER BY c.id DESC""",
        (event["id"], current_user()["id"]),
    ).fetchall()
    return render_template("p_points.html", event=event, ep=ep, prizes=prizes, history=history, tab="points")


@app.route("/app/<slug>/prizes")
@login_required(role="participant")
def participant_prizes(slug):
    event, ep = load_participant_event(slug)
    if not event:
        return redirect(url_for("index"))
    db = get_db()
    prizes = db.execute("SELECT * FROM prizes WHERE event_id = ? ORDER BY min_points DESC", (event["id"],)).fetchall()
    redeemed_rows = db.execute(
        """SELECT r.*, p.name AS prize_name, p.icon_emoji FROM redemptions r JOIN prizes p ON p.id = r.prize_id
           WHERE r.event_id = ? AND r.user_id = ? ORDER BY r.id DESC""",
        (event["id"], current_user()["id"]),
    ).fetchall()
    redeemed_ids = {r["prize_id"] for r in redeemed_rows}
    return render_template("p_prizes.html", event=event, ep=ep, prizes=prizes, redeemed_ids=redeemed_ids, redeemed_rows=redeemed_rows, tab="prizes")


@app.route("/app/<slug>/profile")
@login_required(role="participant")
def participant_profile(slug):
    event, ep = load_participant_event(slug)
    if not event:
        return redirect(url_for("index"))
    all_events = get_db().execute("SELECT * FROM events ORDER BY id DESC").fetchall()
    return render_template("p_profile.html", event=event, ep=ep, all_events=all_events, tab="profile")


# ==============================================================================
# EMBEDDED HTML TEMPLATES (RESPONSIVE PHONE-FIRST + DESKTOP)
# ==============================================================================
TEMPLATES = {
    "base.html": r"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, viewport-fit=cover" />
  <title>{% block title %}MBM Event System{% endblock %}</title>
  <script src="https://cdn.tailwindcss.com"></script>
  <script src="https://cdnjs.cloudflare.com/ajax/libs/qrcodejs/1.0.0/qrcode.min.js"></script>
  <script src="https://cdn.jsdelivr.net/npm/chart.js"></script>
  <script src="https://unpkg.com/html5-qrcode"></script>
  <link href="https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@400;500;600;700;800&display=swap" rel="stylesheet">
  <style>
    *, *::before, *::after { box-sizing: border-box; }
    html, body { font-family: 'Plus Jakarta Sans', sans-serif; overflow-x: hidden; -webkit-tap-highlight-color: transparent; }
    .safe-pb { padding-bottom: max(0.65rem, env(safe-area-inset-bottom)); }
  </style>
  <script>
    function renderSingleQR(target, text, size) {
      const el = typeof target === 'string' ? document.getElementById(target) : target;
      if (!el || !text) return;
      el.innerHTML = '';
      const temp = document.createElement('div');
      new QRCode(temp, {
        text: String(text),
        width: size,
        height: size,
        correctLevel: QRCode.CorrectLevel.M
      });
      const canvas = temp.querySelector('canvas');
      if (canvas) {
        const img = document.createElement('img');
        img.src = canvas.toDataURL('image/png');
        img.alt = 'QR Code';
        img.width = size;
        img.height = size;
        img.style.width = size + 'px';
        img.style.height = size + 'px';
        img.style.display = 'block';
        el.appendChild(img);
      } else {
        const existingImg = temp.querySelector('img');
        if (existingImg) {
          existingImg.style.width = size + 'px';
          existingImg.style.height = size + 'px';
          existingImg.style.display = 'block';
          el.appendChild(existingImg);
        }
      }
    }
  </script>
</head>
<body class="bg-slate-50 text-slate-800 min-h-[100dvh]">
  {% with messages = get_flashed_messages(with_categories=true) %}
    {% if messages %}
      <div class="fixed top-3 left-3 right-3 sm:left-auto sm:right-4 sm:max-w-md z-50 space-y-2">
        {% for cat, msg in messages %}
          <div class="px-4 py-3 rounded-xl shadow-lg text-sm font-medium flex items-center justify-between gap-3 border
            {% if cat == 'success' %}bg-emerald-50 text-emerald-800 border-emerald-200
            {% elif cat == 'danger' %}bg-rose-50 text-rose-800 border-rose-200
            {% elif cat == 'warning' %}bg-amber-50 text-amber-800 border-amber-200
            {% else %}bg-indigo-50 text-indigo-800 border-indigo-200{% endif %}">
            <span class="break-words">{{ msg }}</span>
            <button onclick="this.parentElement.remove()" class="opacity-60 hover:opacity-100 font-bold text-lg leading-none shrink-0">&times;</button>
          </div>
        {% endfor %}
      </div>
    {% endif %}
  {% endwith %}
  {% block body %}{% endblock %}
</body>
</html>""",

    "landing.html": r"""{% extends "base.html" %}
{% block title %}MBM Event Management Portal{% endblock %}
{% block body %}
<div class="min-h-[100dvh] w-full bg-gradient-to-br from-indigo-950 via-purple-900 to-indigo-800 text-white overflow-x-hidden">
  <nav class="max-w-6xl mx-auto px-4 sm:px-6 py-4 flex flex-wrap items-center justify-between gap-3">
    <div class="flex items-center gap-3 min-w-0">
      <div class="w-10 h-10 rounded-xl bg-white/15 backdrop-blur flex items-center justify-center font-extrabold shrink-0">MBM</div>
      <div class="min-w-0">
        <div class="font-bold text-base sm:text-lg leading-tight truncate">MBM Event Hub</div>
        <div class="text-[11px] sm:text-xs text-indigo-200 truncate">Booth QR Check-In, Points & Prize System</div>
      </div>
    </div>
    <div class="flex items-center gap-2 shrink-0">
      {% if current_user %}
        <a href="{{ url_for('dashboard_redirect') }}" class="px-3.5 py-2 rounded-xl bg-white text-indigo-900 font-semibold text-xs sm:text-sm">Dashboard</a>
        <a href="{{ url_for('logout') }}" class="px-3.5 py-2 rounded-xl bg-white/10 text-xs sm:text-sm">Logout</a>
      {% else %}
        <a href="#admin-login" class="px-3.5 py-2 rounded-xl bg-white/15 text-xs sm:text-sm font-semibold">Sign In</a>
      {% endif %}
    </div>
  </nav>

  <main class="max-w-6xl mx-auto px-4 sm:px-6 py-6 sm:py-10 grid grid-cols-1 lg:grid-cols-12 gap-8 items-start">
    <div class="lg:col-span-7 min-w-0 space-y-5">
      <span class="inline-block px-3 py-1 rounded-full bg-white/15 text-[11px] font-semibold tracking-wide">MULTI-EVENT QR PLATFORM</span>
      <h1 class="text-3xl sm:text-5xl font-extrabold leading-tight break-words">Interactive Event & Booth Engagement System</h1>
      <p class="text-indigo-100 text-sm sm:text-lg">Select an event below to register or log in, present your QR code to booth staff, earn points, and redeem prizes.</p>
      <div class="space-y-3 pt-2">
        <h2 class="text-xs sm:text-sm uppercase tracking-wider text-indigo-200 font-bold">Active Events & Programs</h2>
        {% for ev in events %}
          <a href="{{ url_for('event_landing', slug=ev.slug) }}"
             class="w-full bg-white text-slate-800 rounded-2xl p-4 sm:p-5 shadow-xl hover:scale-[1.01] transition flex items-center justify-between gap-3">
            <div class="flex items-center gap-3 sm:gap-4 min-w-0 flex-1">
              <div class="w-12 h-12 sm:w-14 sm:h-14 rounded-2xl flex items-center justify-center text-white font-extrabold text-lg shrink-0" style="background: {{ ev.primary_color }};">
                {% if ev.logo_url %}<img src="{{ ev.logo_url }}" class="w-full h-full object-cover rounded-2xl" />{% else %}{{ ev.name[:2].upper() }}{% endif %}
              </div>
              <div class="min-w-0 flex-1">
                <h3 class="font-extrabold text-base sm:text-lg text-slate-900 truncate">{{ ev.name }}</h3>
                <p class="text-xs text-slate-500 truncate">{{ ev.organizer }} &bull; {{ ev.event_dates }}</p>
                <p class="text-xs sm:text-sm text-slate-600 mt-0.5 truncate">{{ ev.tagline }}</p>
              </div>
            </div>
            <span class="px-3 sm:px-4 py-2 rounded-xl text-white text-xs sm:text-sm font-semibold shrink-0 whitespace-nowrap" style="background: {{ ev.primary_color }};">Enter &rarr;</span>
          </a>
        {% else %}
          <div class="bg-white/10 rounded-2xl p-6 text-indigo-200 text-sm">No events created yet.</div>
        {% endfor %}
      </div>
    </div>

    <div id="admin-login" class="lg:col-span-5 min-w-0 w-full">
      <div class="w-full bg-white text-slate-800 rounded-3xl p-6 sm:p-7 shadow-2xl">
        <h2 class="text-xl font-extrabold text-slate-900">Portal Sign In</h2>
        <p class="text-xs sm:text-sm text-slate-500 mb-5">Master Admin, Event / Program Admin, or Participant</p>
        <form method="POST" action="{{ url_for('login') }}" class="space-y-4">
          <div>
            <label class="block text-xs font-bold uppercase text-slate-500 mb-1">Email Address</label>
            <input type="email" name="email" required placeholder="you@example.com" class="w-full px-4 py-3 rounded-xl border border-slate-200 text-base sm:text-sm focus:outline-none focus:ring-2 focus:ring-indigo-500" />
          </div>
          <div>
            <label class="block text-xs font-bold uppercase text-slate-500 mb-1">Password</label>
            <input type="password" name="password" required placeholder="••••••••" class="w-full px-4 py-3 rounded-xl border border-slate-200 text-base sm:text-sm focus:outline-none focus:ring-2 focus:ring-indigo-500" />
          </div>
          <div class="flex justify-end">
            <a href="{{ url_for('forgot_password') }}" class="text-xs font-semibold text-indigo-600 hover:underline">Forgot Password?</a>
          </div>
          <button type="submit" class="w-full py-3 rounded-xl bg-indigo-600 hover:bg-indigo-700 text-white font-bold shadow-lg">Log In</button>
        </form>
        <div class="mt-6 pt-5 border-t border-slate-100 text-xs text-slate-500 space-y-1.5 break-words">
          <div class="font-bold text-slate-700">Quick Demo Credentials:</div>
          <div>Master Admin: <code class="bg-slate-100 px-1.5 py-0.5 rounded break-all">master@mbm.my</code> / <code class="bg-slate-100 px-1.5 py-0.5 rounded">Master@123</code></div>
          <div>Event Admin: <code class="bg-slate-100 px-1.5 py-0.5 rounded break-all">admin@mbm.my</code> / <code class="bg-slate-100 px-1.5 py-0.5 rounded">Admin@123</code></div>
          <div>Participant: <code class="bg-slate-100 px-1.5 py-0.5 rounded break-all">dewi@example.com</code> / <code class="bg-slate-100 px-1.5 py-0.5 rounded">User@123</code></div>
        </div>
      </div>
    </div>
  </main>
</div>
{% endblock %}""",

    "event_auth.html": r"""{% extends "base.html" %}
{% block title %}{{ event.name }} - Login / Register{% endblock %}
{% block body %}
<div class="min-h-[100dvh] w-full bg-slate-100 flex items-center justify-center p-4">
  <div class="w-full max-w-[430px] mx-auto bg-white rounded-[28px] sm:rounded-[34px] shadow-2xl overflow-hidden border border-slate-200 flex flex-col">
    <div class="relative px-6 pt-8 pb-7 text-center" style="background: linear-gradient(180deg, #ffffff 0%, {{ event.primary_color }}22 100%);">
      {% if event.logo_url %}
        <img src="{{ event.logo_url }}" class="h-14 mx-auto mb-3 object-contain rounded-xl" />
      {% else %}
        <div class="inline-flex items-center gap-2 px-3 py-1.5 rounded-full bg-white shadow-sm border border-slate-100 mb-3 max-w-full">
          <span class="w-2.5 h-2.5 rounded-full shrink-0" style="background: {{ event.primary_color }};"></span>
          <span class="text-xs font-extrabold tracking-wide text-slate-700 truncate">{{ event.organizer }}</span>
        </div>
      {% endif %}
      <h1 class="text-2xl sm:text-3xl font-extrabold tracking-tight uppercase break-words" style="color: {{ event.primary_color }};">{{ event.name }}</h1>
      <p class="text-sm font-medium text-slate-600 mt-1 break-words">"{{ event.tagline }}"</p>
      <p class="text-xs text-slate-500 mt-2 break-words">{{ event.event_dates }} &bull; {{ event.venue }}</p>
      {% if event.banner_url %}<img src="{{ event.banner_url }}" class="w-full h-32 object-cover rounded-2xl mt-4 shadow" />{% endif %}
    </div>

    <div class="p-6">
      <div class="grid grid-cols-2 gap-2 p-1 bg-slate-100 rounded-2xl mb-5">
        <button type="button" id="btn-tab-login" onclick="switchAuth('login')" class="w-full py-2.5 rounded-xl text-sm font-bold text-white shadow transition" style="background: {{ event.primary_color }};">Log In</button>
        <button type="button" id="btn-tab-reg" onclick="switchAuth('register')" class="w-full py-2.5 rounded-xl text-sm font-bold text-slate-600 transition">Register</button>
      </div>

      <form id="form-login" method="POST" action="{{ url_for('login') }}" class="space-y-3.5">
        <input type="hidden" name="event_slug" value="{{ event.slug }}" />
        <input type="email" name="email" required placeholder="Email Address" class="w-full px-4 py-3 rounded-xl border border-slate-200 text-base sm:text-sm focus:outline-none focus:ring-2 focus:ring-indigo-500" />
        <input type="password" name="password" required placeholder="Password" class="w-full px-4 py-3 rounded-xl border border-slate-200 text-base sm:text-sm focus:outline-none focus:ring-2 focus:ring-indigo-500" />
        <div class="flex justify-between items-center text-xs pt-0.5">
          <a href="{{ url_for('index') }}" class="text-slate-400 hover:text-slate-600">&larr; All Events</a>
          <a href="{{ url_for('forgot_password') }}" class="font-semibold hover:underline" style="color: {{ event.primary_color }};">Forgot Password?</a>
        </div>
        <button type="submit" class="w-full py-3.5 rounded-full text-white font-bold shadow-lg" style="background: {{ event.primary_color }};">Log In</button>
      </form>

      <form id="form-register" method="POST" action="{{ url_for('register') }}" class="space-y-3 hidden">
        <input type="hidden" name="event_slug" value="{{ event.slug }}" />
        <input type="text" name="full_name" required placeholder="Full Name (e.g., Dewi Maisarah)" class="w-full px-4 py-3 rounded-xl border border-slate-200 text-base sm:text-sm focus:outline-none focus:ring-2 focus:ring-indigo-500" />
        <input type="email" name="email" required placeholder="Email Address" class="w-full px-4 py-3 rounded-xl border border-slate-200 text-base sm:text-sm focus:outline-none focus:ring-2 focus:ring-indigo-500" />
        <input type="text" name="phone" placeholder="Phone Number (Optional)" class="w-full px-4 py-3 rounded-xl border border-slate-200 text-base sm:text-sm focus:outline-none focus:ring-2 focus:ring-indigo-500" />
        <input type="password" name="password" required minlength="6" placeholder="Create Password (min 6 chars)" class="w-full px-4 py-3 rounded-xl border border-slate-200 text-base sm:text-sm focus:outline-none focus:ring-2 focus:ring-indigo-500" />
        <button type="submit" class="w-full py-3.5 rounded-full text-white font-bold shadow-lg" style="background: {{ event.primary_color }};">Create Participant Account</button>
      </form>
    </div>
  </div>
</div>
<script>
function switchAuth(mode) {
  const l = document.getElementById('form-login'), r = document.getElementById('form-register');
  const bl = document.getElementById('btn-tab-login'), br = document.getElementById('btn-tab-reg');
  const c = {{ event.primary_color|tojson }};
  if (mode === 'login') {
    l.classList.remove('hidden'); r.classList.add('hidden');
    bl.style.background = c; bl.classList.add('text-white','shadow'); bl.classList.remove('text-slate-600');
    br.style.background = 'transparent'; br.classList.remove('text-white','shadow'); br.classList.add('text-slate-600');
  } else {
    r.classList.remove('hidden'); l.classList.add('hidden');
    br.style.background = c; br.classList.add('text-white','shadow'); br.classList.remove('text-slate-600');
    bl.style.background = 'transparent'; bl.classList.remove('text-white','shadow'); bl.classList.add('text-slate-600');
  }
}
</script>
{% endblock %}""",

    "forgot_password.html": r"""{% extends "base.html" %}
{% block title %}Forgot Password{% endblock %}
{% block body %}
<div class="min-h-[100dvh] flex items-center justify-center p-4 bg-slate-100">
  <div class="w-full max-w-md bg-white rounded-3xl shadow-xl p-6 sm:p-8">
    <h1 class="text-2xl font-extrabold text-slate-900">Forgot Password</h1>
    <p class="text-sm text-slate-500 mt-1 mb-6">Enter your email and we will send a 6-digit reset code via Gmail SMTP.</p>
    <form method="POST" class="space-y-4">
      <input type="email" name="email" required placeholder="you@example.com" class="w-full px-4 py-3 rounded-xl border border-slate-200 text-base sm:text-sm" />
      <button type="submit" class="w-full py-3 rounded-xl bg-indigo-600 hover:bg-indigo-700 text-white font-bold">Send Verification Code</button>
    </form>
    <div class="mt-5 text-center text-sm"><a href="{{ url_for('index') }}" class="text-indigo-600 font-semibold hover:underline">&larr; Back to Login</a></div>
  </div>
</div>
{% endblock %}""",

    "reset_password.html": r"""{% extends "base.html" %}
{% block title %}Reset Password{% endblock %}
{% block body %}
<div class="min-h-[100dvh] flex items-center justify-center p-4 bg-slate-100">
  <div class="w-full max-w-md bg-white rounded-3xl shadow-xl p-6 sm:p-8">
    <h1 class="text-2xl font-extrabold text-slate-900">Enter Reset Code</h1>
    <p class="text-sm text-slate-500 mt-1 mb-6">Check your inbox for the 6-digit code from <strong>mbm.event04@gmail.com</strong>.</p>
    <form method="POST" class="space-y-4">
      <input type="email" name="email" required value="{{ email }}" class="w-full px-4 py-3 rounded-xl border border-slate-200 text-base sm:text-sm" />
      <input type="text" name="code" required maxlength="6" placeholder="123456" class="w-full px-4 py-3 rounded-xl border border-slate-200 text-center text-lg font-mono tracking-widest" />
      <input type="password" name="new_password" required minlength="6" placeholder="New Password" class="w-full px-4 py-3 rounded-xl border border-slate-200 text-base sm:text-sm" />
      <input type="password" name="confirm_password" required minlength="6" placeholder="Confirm New Password" class="w-full px-4 py-3 rounded-xl border border-slate-200 text-base sm:text-sm" />
      <button type="submit" class="w-full py-3 rounded-xl bg-indigo-600 hover:bg-indigo-700 text-white font-bold">Update Password</button>
    </form>
  </div>
</div>
{% endblock %}""",

    "change_password.html": r"""{% extends "base.html" %}
{% block title %}Change Password{% endblock %}
{% block body %}
<div class="min-h-[100dvh] flex items-center justify-center p-4 bg-gradient-to-br from-indigo-50 to-purple-50">
  <div class="w-full max-w-md bg-white rounded-3xl shadow-xl p-6 sm:p-8 border border-indigo-100">
    {% if forced %}
      <span class="inline-block px-3 py-1 rounded-full bg-amber-100 text-amber-800 text-xs font-bold mb-3">FIRST LOGIN REQUIRED</span>
      <h1 class="text-2xl font-extrabold text-slate-900">Set Your New Password</h1>
      <p class="text-sm text-slate-500 mt-1 mb-6">Please replace your temporary password before accessing your event dashboard.</p>
    {% else %}
      <h1 class="text-2xl font-extrabold text-slate-900 mb-6">Change Password</h1>
    {% endif %}
    <form method="POST" class="space-y-4">
      <input type="password" name="current_password" required placeholder="Current / Temporary Password" class="w-full px-4 py-3 rounded-xl border border-slate-200 text-base sm:text-sm" />
      <input type="password" name="new_password" required minlength="6" placeholder="New Password (min 6 chars)" class="w-full px-4 py-3 rounded-xl border border-slate-200 text-base sm:text-sm" />
      <input type="password" name="confirm_password" required minlength="6" placeholder="Confirm New Password" class="w-full px-4 py-3 rounded-xl border border-slate-200 text-base sm:text-sm" />
      <button type="submit" class="w-full py-3 rounded-xl bg-indigo-600 hover:bg-indigo-700 text-white font-bold shadow-lg">Save New Password</button>
    </form>
    <div class="mt-4 flex justify-between text-xs text-slate-500">
      {% if not forced %}<a href="{{ url_for('dashboard_redirect') }}" class="hover:underline">&larr; Dashboard</a>{% else %}<span></span>{% endif %}
      <a href="{{ url_for('logout') }}" class="text-rose-600 font-semibold hover:underline">Logout</a>
    </div>
  </div>
</div>
{% endblock %}""",

    "master_dashboard.html": r"""{% extends "base.html" %}
{% block title %}Master Admin Dashboard{% endblock %}
{% block body %}
<div class="min-h-[100dvh] bg-slate-100">
  <header class="bg-indigo-950 text-white px-4 sm:px-6 py-4 shadow">
    <div class="max-w-7xl mx-auto flex flex-wrap items-center justify-between gap-3">
      <div class="flex items-center gap-3">
        <div class="w-10 h-10 rounded-xl bg-indigo-600 flex items-center justify-center font-extrabold shrink-0">MA</div>
        <div>
          <h1 class="font-extrabold text-base sm:text-lg leading-tight">Master Admin Control Center</h1>
          <p class="text-[11px] sm:text-xs text-indigo-300">Manage Events, Program Admins & Overall Attendance</p>
        </div>
      </div>
      <div class="flex flex-wrap items-center gap-2 text-xs sm:text-sm">
        <a href="{{ url_for('index') }}" class="px-3 py-1.5 rounded-lg bg-white/10">Public Portal</a>
        <a href="{{ url_for('change_password') }}" class="px-3 py-1.5 rounded-lg bg-white/10">Password</a>
        <a href="{{ url_for('logout') }}" class="px-3 py-1.5 rounded-lg bg-rose-600 font-semibold">Logout</a>
      </div>
    </div>
  </header>

  <main class="max-w-7xl mx-auto p-4 sm:p-6 space-y-6">
    <div class="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-5 gap-3 sm:gap-4">
      <div class="bg-white rounded-2xl p-4 shadow-sm border border-slate-200"><div class="text-[11px] font-bold uppercase text-slate-400">Total Events</div><div class="text-2xl sm:text-3xl font-extrabold text-indigo-700 mt-1">{{ totals.events }}</div></div>
      <div class="bg-white rounded-2xl p-4 shadow-sm border border-slate-200"><div class="text-[11px] font-bold uppercase text-slate-400">Registered Users</div><div class="text-2xl sm:text-3xl font-extrabold text-slate-800 mt-1">{{ totals.participants }}</div></div>
      <div class="bg-emerald-50/40 rounded-2xl p-4 shadow-sm border border-emerald-200"><div class="text-[11px] font-bold uppercase text-emerald-700">Overall People Entered</div><div class="text-2xl sm:text-3xl font-extrabold text-emerald-600 mt-1">{{ totals.entered_people }}</div></div>
      <div class="bg-white rounded-2xl p-4 shadow-sm border border-slate-200"><div class="text-[11px] font-bold uppercase text-slate-400">Total Booth Scans</div><div class="text-2xl sm:text-3xl font-extrabold text-slate-800 mt-1">{{ totals.checkins }}</div></div>
      <div class="bg-white rounded-2xl p-4 shadow-sm border border-slate-200 col-span-2 sm:col-span-1"><div class="text-[11px] font-bold uppercase text-slate-400">Prizes Redeemed</div><div class="text-2xl sm:text-3xl font-extrabold text-pink-600 mt-1">{{ totals.redemptions }}</div></div>
    </div>

    <!-- Overall People Entered + Downloads -->
    <div class="bg-white rounded-2xl p-5 sm:p-6 shadow-sm border border-slate-200">
      <div class="flex flex-col lg:flex-row lg:items-center justify-between gap-4 mb-5">
        <div>
          <h2 class="text-lg font-extrabold text-slate-900">Overall People Entered to Events</h2>
          <p class="text-xs text-slate-500">All attendees scanned into any event booth.</p>
        </div>
        <div class="flex flex-wrap gap-2">
          <a href="{{ url_for('master_export_entered_csv', event_id=filter_event_id) }}" class="px-3.5 py-2 rounded-xl bg-emerald-600 hover:bg-emerald-700 text-white text-xs font-bold">⬇ Download People Entered (CSV)</a>
          <a href="{{ url_for('master_export_registered_csv', event_id=filter_event_id) }}" class="px-3.5 py-2 rounded-xl bg-indigo-600 hover:bg-indigo-700 text-white text-xs font-bold">⬇ All Registered (CSV)</a>
          <a href="{{ url_for('master_export_logs_csv', event_id=filter_event_id) }}" class="px-3.5 py-2 rounded-xl bg-slate-800 hover:bg-slate-900 text-white text-xs font-bold">⬇ Detailed Scan Logs (CSV)</a>
        </div>
      </div>

      <form method="GET" class="flex flex-col sm:flex-row gap-3 mb-4">
        <select name="event_id" class="px-4 py-2.5 rounded-xl border border-slate-200 text-sm bg-white">
          <option value="">All Events Combined</option>
          {% for ev in events %}
            <option value="{{ ev.id }}" {% if filter_event_id == (ev.id|string) %}selected{% endif %}>{{ ev.name }} ({{ ev.entered_unique_count }} entered)</option>
          {% endfor %}
        </select>
        <input type="text" name="q" value="{{ search_q }}" placeholder="Search name, ID, email, or event..." class="flex-1 px-4 py-2.5 rounded-xl border border-slate-200 text-sm" />
        <button type="submit" class="px-5 py-2.5 rounded-xl bg-indigo-600 text-white font-bold text-sm">Filter</button>
      </form>

      <div class="overflow-x-auto">
        <table class="w-full text-sm text-left min-w-[680px]">
          <thead>
            <tr class="border-b border-slate-200 text-xs uppercase text-slate-400">
              <th class="py-3 pr-3">Event</th>
              <th class="py-3 pr-3">Participant ID</th>
              <th class="py-3 pr-3">Attendee</th>
              <th class="py-3 pr-3">First Entry</th>
              <th class="py-3 pr-3">Booths Visited</th>
              <th class="py-3 text-right">Points</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-slate-100">
            {% for p in entered_people %}
              <tr>
                <td class="py-3 pr-3"><div class="font-bold text-slate-800">{{ p.event_name }}</div><div class="text-[11px] text-slate-400">{{ p.organizer }}</div></td>
                <td class="py-3 pr-3 font-mono font-bold text-indigo-700">{{ p.participant_code }}</td>
                <td class="py-3 pr-3"><div class="font-semibold text-slate-900">{{ p.full_name }}</div><div class="text-xs text-slate-500">{{ p.email }} {% if p.phone %}&bull; {{ p.phone }}{% endif %}</div></td>
                <td class="py-3 pr-3 text-xs text-slate-500">{{ p.first_entry_time }}</td>
                <td class="py-3 pr-3 text-xs"><span class="px-2 py-0.5 rounded-lg bg-indigo-50 text-indigo-700 font-bold">{{ p.unique_booths }} booth(s)</span> <span class="text-slate-400">({{ p.total_scans }} scans)</span></td>
                <td class="py-3 text-right font-extrabold text-amber-600">⭐ {{ p.total_points }}</td>
              </tr>
            {% else %}
              <tr><td colspan="6" class="py-8 text-center text-slate-400">No attendees have entered any event booth yet.</td></tr>
            {% endfor %}
          </tbody>
        </table>
      </div>
    </div>

    <div class="grid lg:grid-cols-12 gap-6">
      <div class="lg:col-span-4">
        <div class="bg-white rounded-2xl p-5 sm:p-6 shadow-sm border border-slate-200">
          <h2 class="text-lg font-extrabold text-slate-900">Create Program / Event Admin</h2>
          <p class="text-xs text-slate-500 mt-1 mb-5">Temporary password is emailed via SMTP. Event Admin must change it on first login.</p>
          <form method="POST" action="{{ url_for('master_create_event_admin') }}" class="space-y-4">
            <div><label class="block text-xs font-bold uppercase text-slate-500 mb-1">Nama Event / Program *</label><input type="text" name="event_name" required placeholder="e.g., Hari Belia Negara 2026" class="w-full px-4 py-2.5 rounded-xl border border-slate-200 text-sm" /></div>
            <div><label class="block text-xs font-bold uppercase text-slate-500 mb-1">Organizer By Who *</label><input type="text" name="organizer" required placeholder="e.g., Majlis Belia Malaysia (MBM)" class="w-full px-4 py-2.5 rounded-xl border border-slate-200 text-sm" /></div>
            <div><label class="block text-xs font-bold uppercase text-slate-500 mb-1">Event Admin Email *</label><input type="email" name="email" required placeholder="organizer@email.com" class="w-full px-4 py-2.5 rounded-xl border border-slate-200 text-sm" /></div>
            <div><label class="block text-xs font-bold uppercase text-slate-500 mb-1">Admin Full Name (Optional)</label><input type="text" name="admin_name" placeholder="e.g., Ahmad Faiz" class="w-full px-4 py-2.5 rounded-xl border border-slate-200 text-sm" /></div>
            <button type="submit" class="w-full py-3 rounded-xl bg-indigo-600 hover:bg-indigo-700 text-white font-bold shadow">+ Create & Email Credentials</button>
          </form>
        </div>
      </div>

      <div class="lg:col-span-8">
        <div class="bg-white rounded-2xl p-5 sm:p-6 shadow-sm border border-slate-200">
          <h2 class="text-lg font-extrabold text-slate-900 mb-4">Registered Events & Event Admins</h2>
          <div class="overflow-x-auto">
            <table class="w-full text-sm text-left min-w-[580px]">
              <thead>
                <tr class="border-b border-slate-200 text-xs uppercase text-slate-400">
                  <th class="py-3 pr-4">Event / Organizer</th>
                  <th class="py-3 pr-4">Admin Email</th>
                  <th class="py-3 pr-4">Attendance</th>
                  <th class="py-3 pr-4">Status</th>
                  <th class="py-3 text-right">Actions</th>
                </tr>
              </thead>
              <tbody class="divide-y divide-slate-100">
                {% for ev in events %}
                  <tr>
                    <td class="py-3.5 pr-4"><div class="font-bold text-slate-900">{{ ev.name }}</div><div class="text-xs text-slate-500">{{ ev.organizer }}</div><a href="{{ url_for('event_landing', slug=ev.slug) }}" target="_blank" class="text-xs text-indigo-600 hover:underline">/e/{{ ev.slug }}</a></td>
                    <td class="py-3.5 pr-4"><div class="font-medium">{{ ev.admin_email }}</div><div class="text-xs text-slate-400">{{ ev.admin_name }}</div></td>
                    <td class="py-3.5 pr-4 text-xs text-slate-600"><div class="font-bold text-emerald-700">{{ ev.entered_unique_count }} entered</div><div>{{ ev.participant_count }} reg &bull; {{ ev.checkin_count }} scans</div></td>
                    <td class="py-3.5 pr-4">{% if ev.must_change_password %}<span class="px-2.5 py-1 rounded-full bg-amber-100 text-amber-800 text-xs font-bold">Pending 1st Login</span>{% else %}<span class="px-2.5 py-1 rounded-full bg-emerald-100 text-emerald-700 text-xs font-bold">Active</span>{% endif %}</td>
                    <td class="py-3.5 text-right space-x-1 whitespace-nowrap">
                      <a href="{{ url_for('master_export_entered_csv', event_id=ev.id) }}" class="inline-block px-2.5 py-1.5 rounded-lg bg-emerald-50 text-emerald-700 text-xs font-semibold">CSV</a>
                      <form method="POST" action="{{ url_for('master_reset_admin_pw', user_id=ev.admin_user_id) }}" class="inline"><button class="px-2.5 py-1.5 rounded-lg bg-slate-100 text-xs font-semibold">Reset PW</button></form>
                      <form method="POST" action="{{ url_for('master_delete_event', event_id=ev.id) }}" class="inline" onsubmit="return confirm('Delete this event and all its data?');"><button class="px-2.5 py-1.5 rounded-lg bg-rose-50 text-rose-600 text-xs font-semibold">Delete</button></form>
                    </td>
                  </tr>
                {% endfor %}
              </tbody>
            </table>
          </div>
        </div>
      </div>
    </div>
  </main>
</div>
{% endblock %}""",

    "admin_layout.html": r"""{% extends "base.html" %}
{% block body %}
<div class="min-h-[100dvh] flex flex-col lg:flex-row bg-slate-100">
  <!-- Mobile Top Bar -->
  <div class="lg:hidden flex items-center justify-between px-4 py-3 text-white shadow sticky top-0 z-30" style="background: {{ event.primary_color }};">
    <div class="flex items-center gap-2.5 min-w-0">
      <button onclick="toggleSidebar()" class="p-2 rounded-xl bg-white/15 text-lg leading-none">☰</button>
      <div class="truncate">
        <div class="font-extrabold text-sm truncate">{{ event.name }}</div>
        <div class="text-[11px] opacity-80">Event Admin Portal</div>
      </div>
    </div>
    <a href="{{ url_for('admin_scanner') }}" class="px-3 py-1.5 rounded-xl bg-white text-slate-900 text-xs font-extrabold shrink-0">📷 Scan QR</a>
  </div>

  <div id="sidebar-backdrop" onclick="toggleSidebar()" class="hidden fixed inset-0 bg-black/50 z-30 lg:hidden"></div>

  <aside id="admin-sidebar"
         class="fixed lg:static inset-y-0 left-0 z-40 w-64 shrink-0 text-white flex flex-col justify-between shadow-xl transform -translate-x-full lg:translate-x-0 transition-transform duration-200"
         style="background: linear-gradient(180deg, {{ event.primary_color }} 0%, #24196B 100%);">
    <div>
      <div class="px-5 py-4 bg-white text-slate-900 flex items-center justify-between gap-2 border-b border-slate-100">
        <div class="flex items-center gap-3 min-w-0">
          {% if event.logo_url %}<img src="{{ event.logo_url }}" class="w-9 h-9 rounded-lg object-cover shrink-0" />
          {% else %}<div class="w-9 h-9 rounded-lg flex items-center justify-center text-white font-extrabold text-sm shrink-0" style="background: {{ event.primary_color }};">{{ event.name[:3].upper() }}</div>{% endif %}
          <div class="truncate"><div class="font-extrabold text-sm truncate">{{ event.name }}</div><div class="text-[11px] text-slate-500 truncate">{{ event.organizer }}</div></div>
        </div>
        <button onclick="toggleSidebar()" class="lg:hidden text-slate-400 text-xl font-bold">&times;</button>
      </div>

      <nav class="p-4 space-y-1.5 text-sm font-medium">
        <a href="{{ url_for('admin_dashboard') }}" class="flex items-center gap-3 px-4 py-2.5 rounded-xl {% if active_nav=='dashboard' %}bg-white/20 font-bold{% else %}hover:bg-white/10 text-white/80{% endif %}"><span>📊</span> Dashboard</a>
        <a href="{{ url_for('admin_booths') }}" class="flex items-center gap-3 px-4 py-2.5 rounded-xl {% if active_nav=='booths' %}bg-white/20 font-bold{% else %}hover:bg-white/10 text-white/80{% endif %}"><span>🏛️</span> Booths / Programs</a>
        <a href="{{ url_for('admin_scanner') }}" class="flex items-center gap-3 px-4 py-2.5 rounded-xl {% if active_nav=='scanner' %}bg-white/20 font-bold{% else %}hover:bg-white/10 text-white/80{% endif %}"><span>📷</span> Checkpoint Scanner</a>
        <a href="{{ url_for('admin_prizes') }}" class="flex items-center gap-3 px-4 py-2.5 rounded-xl {% if active_nav=='prizes' %}bg-white/20 font-bold{% else %}hover:bg-white/10 text-white/80{% endif %}"><span>🎁</span> Prize Collection</a>
        <a href="{{ url_for('admin_participants') }}" class="flex items-center gap-3 px-4 py-2.5 rounded-xl {% if active_nav=='participants' %}bg-white/20 font-bold{% else %}hover:bg-white/10 text-white/80{% endif %}"><span>👥</span> Participants & Data</a>
        <a href="{{ url_for('admin_push_email') }}" class="flex items-center gap-3 px-4 py-2.5 rounded-xl {% if active_nav=='push_email' %}bg-white/20 font-bold{% else %}hover:bg-white/10 text-white/80{% endif %}"><span>✉️</span> Push Email</a>
        <a href="{{ url_for('admin_settings') }}" class="flex items-center gap-3 px-4 py-2.5 rounded-xl {% if active_nav=='settings' %}bg-white/20 font-bold{% else %}hover:bg-white/10 text-white/80{% endif %}"><span>🎨</span> Customize Page</a>
      </nav>
    </div>

    <div class="p-4 border-t border-white/10 space-y-2 text-xs">
      <a href="{{ url_for('event_landing', slug=event.slug) }}" target="_blank" class="block text-center py-2 rounded-xl bg-white/15 font-semibold">View Public Event Page ↗</a>
      <div class="flex gap-2">
        <a href="{{ url_for('change_password') }}" class="flex-1 text-center py-2 rounded-xl bg-white/10">Password</a>
        <a href="{{ url_for('logout') }}" class="flex-1 text-center py-2 rounded-xl bg-rose-500/80 font-semibold">Logout</a>
      </div>
    </div>
  </aside>

  <div class="flex-1 flex flex-col min-w-0">
    <header class="hidden lg:flex bg-white border-b border-slate-200 px-8 py-4 items-center justify-between">
      <div><h1 class="text-xl font-extrabold text-slate-900">{{ event.name }}</h1><p class="text-xs text-slate-500">{{ event.event_dates }} &bull; {{ event.venue }}</p></div>
      <span class="px-3 py-1.5 rounded-full bg-slate-100 text-xs font-bold text-slate-700">{{ current_user.full_name }} (Event Admin)</span>
    </header>
    <main class="p-4 sm:p-6 lg:p-8 flex-1 overflow-y-auto">{% block admin_content %}{% endblock %}</main>
  </div>
</div>
<script>
function toggleSidebar() {
  document.getElementById('admin-sidebar').classList.toggle('-translate-x-full');
  document.getElementById('sidebar-backdrop').classList.toggle('hidden');
}
</script>
{% endblock %}""",

    "admin_dashboard.html": r"""{% extends "admin_layout.html" %}
{% block title %}Admin Dashboard - {{ event.name }}{% endblock %}
{% block admin_content %}
<div class="grid grid-cols-2 xl:grid-cols-4 gap-3 sm:gap-5 mb-6">
  <div class="bg-white rounded-2xl p-4 sm:p-5 shadow-sm border border-slate-100 flex items-center gap-3"><div class="w-10 h-10 sm:w-12 sm:h-12 rounded-2xl bg-indigo-50 flex items-center justify-center text-xl shrink-0">👥</div><div class="min-w-0"><div class="text-[11px] font-semibold text-slate-400 truncate">Total Participants</div><div class="text-xl sm:text-2xl font-extrabold text-slate-900">{{ stats.participants }}</div></div></div>
  <div class="bg-white rounded-2xl p-4 sm:p-5 shadow-sm border border-slate-100 flex items-center gap-3"><div class="w-10 h-10 sm:w-12 sm:h-12 rounded-2xl bg-emerald-50 flex items-center justify-center text-xl shrink-0">✅</div><div class="min-w-0"><div class="text-[11px] font-semibold text-slate-400 truncate">Check-In Count</div><div class="text-xl sm:text-2xl font-extrabold text-slate-900">{{ stats.checkins }}</div></div></div>
  <div class="bg-white rounded-2xl p-4 sm:p-5 shadow-sm border border-slate-100 flex items-center gap-3"><div class="w-10 h-10 sm:w-12 sm:h-12 rounded-2xl bg-amber-50 flex items-center justify-center text-xl shrink-0">⭐</div><div class="min-w-0"><div class="text-[11px] font-semibold text-slate-400 truncate">Points Awarded</div><div class="text-xl sm:text-2xl font-extrabold text-slate-900">{{ stats.points }}</div></div></div>
  <div class="bg-white rounded-2xl p-4 sm:p-5 shadow-sm border border-slate-100 flex items-center gap-3"><div class="w-10 h-10 sm:w-12 sm:h-12 rounded-2xl bg-pink-50 flex items-center justify-center text-xl shrink-0">🎁</div><div class="min-w-0"><div class="text-[11px] font-semibold text-slate-400 truncate">Prizes Redeemed</div><div class="text-xl sm:text-2xl font-extrabold text-slate-900">{{ stats.redeemed }}</div></div></div>
</div>

<div class="grid lg:grid-cols-12 gap-6 mb-6">
  <div class="lg:col-span-8 bg-white rounded-2xl p-5 sm:p-6 shadow-sm border border-slate-100">
    <div class="flex items-center justify-between mb-4">
      <h2 class="font-extrabold text-sm sm:text-base text-slate-800">Participant Activity (Check-In vs Check-Out)</h2>
      <a href="{{ url_for('admin_export_csv') }}" class="text-xs font-bold text-indigo-600 hover:underline">Export CSV &darr;</a>
    </div>
    <canvas id="activityChart" height="120"></canvas>
  </div>
  <div class="lg:col-span-4 bg-white rounded-2xl p-5 sm:p-6 shadow-sm border border-slate-100">
    <div class="flex items-center justify-between mb-4">
      <h2 class="font-extrabold text-sm sm:text-base text-slate-800">Top Booths</h2>
      <a href="{{ url_for('admin_booths') }}" class="text-xs font-bold text-indigo-600 hover:underline">Manage &rarr;</a>
    </div>
    <div class="space-y-3">
      {% for b in top_booths %}
        <div class="flex items-center justify-between p-3 rounded-xl bg-slate-50 border border-slate-100">
          <div class="flex items-center gap-3 min-w-0">
            <span class="text-2xl">{{ b.icon_emoji }}</span>
            <div class="truncate"><div class="font-bold text-sm text-slate-800 truncate">{{ b.name }}</div><div class="text-xs text-slate-500">{{ b.total_entries }} entries &bull; {{ b.unique_visitors }} unique</div></div>
          </div>
          <span class="text-xs font-extrabold px-2.5 py-1 rounded-lg bg-indigo-100 text-indigo-700 shrink-0">{{ b.points_awarded }} pts</span>
        </div>
      {% else %}
        <p class="text-sm text-slate-400">No booths configured yet.</p>
      {% endfor %}
    </div>
  </div>
</div>

<div class="bg-white rounded-2xl p-5 sm:p-6 shadow-sm border border-slate-100">
  <h2 class="font-extrabold text-slate-800 mb-4">Recent Live Booth Activity</h2>
  <div class="overflow-x-auto">
    <table class="w-full text-sm text-left min-w-[580px]">
      <thead><tr class="text-xs uppercase text-slate-400 border-b border-slate-100"><th class="py-2">Participant</th><th class="py-2">Booth</th><th class="py-2">Check-In</th><th class="py-2">Check-Out</th><th class="py-2">Status</th><th class="py-2 text-right">Points</th></tr></thead>
      <tbody class="divide-y divide-slate-100">
        {% for row in recent_logs %}
          <tr>
            <td class="py-3 font-semibold">{{ row.full_name }} <span class="text-xs text-slate-400">({{ row.participant_code }})</span></td>
            <td class="py-3">{{ row.booth_name }}</td>
            <td class="py-3 text-xs text-slate-500">{{ row.checkin_time }}</td>
            <td class="py-3 text-xs text-slate-500">{{ row.checkout_time or '—' }}</td>
            <td class="py-3">{% if row.status == 'checked_out' %}<span class="px-2 py-0.5 rounded-full bg-emerald-100 text-emerald-700 text-xs font-bold">Completed</span>{% else %}<span class="px-2 py-0.5 rounded-full bg-amber-100 text-amber-700 text-xs font-bold">Inside Booth</span>{% endif %}</td>
            <td class="py-3 text-right font-bold text-indigo-600">+{{ row.points_earned }}</td>
          </tr>
        {% else %}
          <tr><td colspan="6" class="py-6 text-center text-slate-400">No booth check-ins recorded yet.</td></tr>
        {% endfor %}
      </tbody>
    </table>
  </div>
</div>
<script>
const cData = {{ chart_data|tojson }};
new Chart(document.getElementById('activityChart'), {
  type: 'line',
  data: {
    labels: cData.labels,
    datasets: [
      { label: 'Check-In', data: cData.checkins, borderColor: {{ event.primary_color|tojson }}, backgroundColor: 'rgba(79,57,200,0.12)', fill: true, tension: 0.35 },
      { label: 'Check-Out', data: cData.checkouts, borderColor: '#38BDF8', backgroundColor: 'rgba(56,189,248,0.08)', fill: true, tension: 0.35 }
    ]
  },
  options: { responsive: true, scales: { y: { beginAtZero: true, ticks: { precision: 0 } } } }
});
</script>
{% endblock %}""",

    "admin_booths.html": r"""{% extends "admin_layout.html" %}
{% block title %}Manage Booths - {{ event.name }}{% endblock %}
{% block admin_content %}
<div class="grid lg:grid-cols-12 gap-6">
  <div class="lg:col-span-4">
    <div class="bg-white rounded-2xl p-5 sm:p-6 shadow-sm border border-slate-100 lg:sticky lg:top-6">
      <h2 id="form-title" class="text-lg font-extrabold text-slate-900 mb-1">Add New Booth / Program</h2>
      <p class="text-xs text-slate-500 mb-4">Customize program name, stay timer, points reward, location, and icon.</p>
      <form method="POST" enctype="multipart/form-data" class="space-y-3.5" id="booth-form">
        <input type="hidden" name="booth_id" id="f_booth_id" />
        <div><label class="block text-xs font-bold uppercase text-slate-500 mb-1">Program / Booth Name *</label><input type="text" name="name" id="f_name" required class="w-full px-3.5 py-2.5 rounded-xl border border-slate-200 text-sm" /></div>
        <div><label class="block text-xs font-bold uppercase text-slate-500 mb-1">Description</label><textarea name="description" id="f_desc" rows="2" class="w-full px-3.5 py-2.5 rounded-xl border border-slate-200 text-sm"></textarea></div>
        <div><label class="block text-xs font-bold uppercase text-slate-500 mb-1">Full Details (shown when participant opens the booth)</label><textarea name="details" id="f_details" rows="4" placeholder="Schedule, activities, speakers, what to expect..." class="w-full px-3.5 py-2.5 rounded-xl border border-slate-200 text-sm"></textarea></div>
        <div class="rounded-xl border border-slate-200 p-3 space-y-2.5 bg-slate-50/60">
          <div class="text-xs font-bold uppercase text-slate-500">Pictures</div>
          <div><label class="block text-[11px] font-semibold text-slate-500 mb-1">Profile picture (logo)</label><input type="file" name="profile_image" accept="image/*" class="w-full text-xs" /></div>
          <div><label class="block text-[11px] font-semibold text-slate-500 mb-1">Background / cover picture</label><input type="file" name="cover_image" accept="image/*" class="w-full text-xs" /></div>
          <div><label class="block text-[11px] font-semibold text-slate-500 mb-1">Gallery pictures (select many, max 12)</label><input type="file" name="gallery_images" accept="image/*" multiple class="w-full text-xs" /></div>
          <div id="existing-media" class="flex flex-wrap gap-2"></div>
        </div>
        <div class="grid grid-cols-2 gap-3">
          <div><label class="block text-xs font-bold uppercase text-slate-500 mb-1">Location</label><input type="text" name="location" id="f_loc" class="w-full px-3.5 py-2.5 rounded-xl border border-slate-200 text-sm" /></div>
          <div><label class="block text-xs font-bold uppercase text-slate-500 mb-1">Emoji Icon</label><input type="text" name="icon_emoji" id="f_icon" value="🏛️" class="w-full px-3.5 py-2.5 rounded-xl border border-slate-200 text-sm text-center" /></div>
        </div>
        <div class="grid grid-cols-2 gap-3">
          <div><label class="block text-xs font-bold uppercase text-slate-500 mb-1">Min Stay (Sec)</label><input type="number" name="min_stay_seconds" id="f_sec" value="60" min="5" class="w-full px-3.5 py-2.5 rounded-xl border border-slate-200 text-sm" /></div>
          <div><label class="block text-xs font-bold uppercase text-slate-500 mb-1">Points Reward</label><input type="number" name="points_reward" id="f_pts" value="1" min="1" class="w-full px-3.5 py-2.5 rounded-xl border border-slate-200 text-sm" /></div>
        </div>
        <label class="flex items-center gap-2 text-sm"><input type="checkbox" name="is_active" id="f_active" value="1" checked class="rounded" /><span>Active (Visible to participants)</span></label>
        <div class="flex gap-2">
          <button type="submit" class="flex-1 py-2.5 rounded-xl text-white font-bold text-sm" style="background: {{ event.primary_color }};">Save Booth</button>
          <button type="button" onclick="resetForm()" class="px-4 py-2.5 rounded-xl bg-slate-100 text-slate-600 font-semibold text-sm">Reset</button>
        </div>
      </form>
    </div>
  </div>
  <div class="lg:col-span-8 space-y-4">
    {% for b in booths %}
      <div class="bg-white rounded-2xl p-4 sm:p-5 shadow-sm border border-slate-100 flex flex-col md:flex-row justify-between gap-4">
        <div class="flex gap-3 sm:gap-4">
          <div class="w-12 h-12 sm:w-14 sm:h-14 rounded-2xl bg-indigo-50 flex items-center justify-center text-2xl shrink-0 overflow-hidden">{% if b.profile_image %}<img src="{{ b.profile_image }}" class="w-full h-full object-cover" />{% else %}{{ b.icon_emoji }}{% endif %}</div>
          <div>
            <div class="flex flex-wrap items-center gap-2"><h3 class="font-extrabold text-slate-900">{{ b.name }}</h3>{% if b.is_active %}<span class="px-2 py-0.5 rounded-full bg-emerald-100 text-emerald-700 text-[11px] font-bold">Active</span>{% else %}<span class="px-2 py-0.5 rounded-full bg-slate-200 text-slate-600 text-[11px] font-bold">Hidden</span>{% endif %}</div>
            <p class="text-xs text-slate-500 mt-0.5">{{ b.description }} &bull; {{ b.location }}</p>
            <div class="flex flex-wrap gap-2 mt-3 text-xs">
              <span class="px-2.5 py-1 rounded-lg bg-slate-100 font-semibold">⏱ {{ b.min_stay_seconds }}s</span>
              <span class="px-2.5 py-1 rounded-lg bg-amber-50 text-amber-700 font-bold">⭐ +{{ b.points_reward }} pt</span>
              <span class="px-2.5 py-1 rounded-lg bg-indigo-50 text-indigo-700 font-bold">📥 {{ b.total_entries }} Entries ({{ b.unique_visitors }} Unique)</span>
              <span class="px-2.5 py-1 rounded-lg bg-emerald-50 text-emerald-700 font-bold">✅ {{ b.completed_count or 0 }} Completed</span>
            </div>
          </div>
        </div>
        <div class="flex md:flex-col justify-end gap-2 shrink-0">
          <button type="button" data-booth="{{ b|dict|tojson }}" onclick="editBoothBtn(this)" class="px-3 py-1.5 rounded-lg bg-indigo-50 text-indigo-700 text-xs font-bold">Customize</button>
          <a href="{{ url_for('admin_participants', booth_id=b.id) }}" class="px-3 py-1.5 rounded-lg bg-slate-100 text-slate-700 text-xs font-bold text-center">Visitors</a>
          <form method="POST" action="{{ url_for('admin_delete_booth', booth_id=b.id) }}" onsubmit="return confirm('Delete this booth?');"><button class="w-full px-3 py-1.5 rounded-lg bg-rose-50 text-rose-600 text-xs font-bold">Delete</button></form>
        </div>
      </div>
    {% else %}
      <div class="bg-white rounded-2xl p-8 text-center text-slate-400">No booths created yet.</div>
    {% endfor %}
  </div>
</div>
<script>
function editBoothBtn(btn) {
  const b = JSON.parse(btn.dataset.booth);
  document.getElementById('form-title').innerText = 'Edit Booth: ' + b.name;
  document.getElementById('f_booth_id').value = b.id;
  document.getElementById('f_name').value = b.name;
  document.getElementById('f_desc').value = b.description || '';
  document.getElementById('f_loc').value = b.location || '';
  document.getElementById('f_icon').value = b.icon_emoji || '🏛️';
  document.getElementById('f_sec').value = b.min_stay_seconds;
  document.getElementById('f_pts').value = b.points_reward;
  document.getElementById('f_active').checked = b.is_active == 1;
  document.getElementById('f_details').value = b.details || '';
  showExisting(b);
  window.scrollTo({ top: 0, behavior: 'smooth' });
}
function showExisting(b) {
  const box = document.getElementById('existing-media');
  box.innerHTML = '';
  const item = (src, label, name, value) => box.insertAdjacentHTML('beforeend',
    `<label class="text-[10px] text-slate-500 flex flex-col items-center gap-1"><img src="${src}" class="w-14 h-14 rounded-lg object-cover border" /><span class="flex items-center gap-1"><input type="checkbox" name="${name}" value="${value}" />remove ${label}</span></label>`);
  if (b.profile_image) item(b.profile_image, 'profile', 'remove_profile', '1');
  if (b.cover_image) item(b.cover_image, 'cover', 'remove_cover', '1');
  let g = [];
  try { g = JSON.parse(b.gallery || '[]'); } catch (e) {}
  g.forEach(p => item(p, 'photo', 'remove_gallery', p));
}
function resetForm() {
  document.getElementById('existing-media').innerHTML = '';
  document.getElementById('form-title').innerText = 'Add New Booth / Program';
  document.getElementById('booth-form').reset();
  document.getElementById('f_booth_id').value = '';
}
</script>
{% endblock %}""",

    "admin_scanner.html": r"""{% extends "admin_layout.html" %}
{% block title %}Checkpoint QR Scanner - {{ event.name }}{% endblock %}
{% block admin_content %}
<div class="max-w-3xl mx-auto space-y-5">
  <div class="bg-indigo-950 text-white rounded-3xl overflow-hidden shadow-2xl">
    <div class="px-5 py-4 space-y-3 border-b border-white/10">
      <div>
        <h2 class="text-lg font-extrabold">Booth Checkpoint QR Scanner</h2>
        <p class="text-xs text-indigo-300">Scan Participant QR to <strong>Check In</strong> (starts timer) and scan again to <strong>Check Out</strong> (+points).</p>
      </div>
      <div class="grid sm:grid-cols-2 gap-2.5">
        <select id="booth-select" onchange="loadInside()" class="w-full bg-white/10 text-white text-sm rounded-xl px-3 py-2.5 border border-white/20">
          {% for b in booths %}
            <option value="{{ b.id }}" class="text-slate-900">{{ b.icon_emoji }} {{ b.name }} ({{ b.min_stay_seconds }}s / +{{ b.points_reward }} pt)</option>
          {% endfor %}
        </select>
        <select id="mode-select" class="w-full bg-white/10 text-white text-sm rounded-xl px-3 py-2.5 border border-white/20">
          <option value="auto" class="text-slate-900">Auto (1st Scan In / 2nd Scan Out)</option>
          <option value="checkin" class="text-slate-900">Check-In Only</option>
          <option value="checkout" class="text-slate-900">Check-Out Only</option>
        </select>
      </div>
      <label class="inline-flex items-center gap-2 text-xs text-indigo-200 cursor-pointer">
        <input type="checkbox" id="allow-early" class="rounded" />
        <span>Allow early check-out override (skip minimum stay timer)</span>
      </label>
    </div>

    <div class="p-4 sm:p-6 space-y-4">
      <div id="qr-reader" class="w-full rounded-2xl overflow-hidden bg-black/40 border-2 border-indigo-400/50 min-h-[220px]"></div>
      <div class="flex flex-wrap justify-center gap-2">
        <button id="btn-start-cam" onclick="startScanner()" class="px-5 py-2.5 rounded-xl bg-indigo-600 hover:bg-indigo-500 font-bold text-sm">📷 Start Camera Scanner</button>
        <button id="btn-stop-cam" onclick="stopScanner()" class="hidden px-5 py-2.5 rounded-xl bg-white/15 font-bold text-sm">⏹ Stop Camera</button>
      </div>
      <div id="scan-result" class="hidden rounded-2xl p-4 text-sm font-bold text-center"></div>
      <div class="bg-white/10 rounded-2xl p-4">
        <label class="block text-xs font-bold uppercase text-indigo-200 mb-2">Manual Participant ID Scan</label>
        <div class="flex flex-col sm:flex-row gap-2">
          <input type="text" id="manual-code" placeholder="e.g., HBN2026001234" onkeydown="if(event.key==='Enter'){submitScan(this.value);}" class="flex-1 px-4 py-2.5 rounded-xl bg-white text-slate-900 font-mono text-sm uppercase" />
          <button onclick="submitScan(document.getElementById('manual-code').value)" class="px-5 py-2.5 rounded-xl bg-emerald-500 hover:bg-emerald-400 text-white font-bold text-sm">Scan / Submit</button>
        </div>
      </div>
    </div>
  </div>

  <div class="bg-white rounded-2xl p-5 shadow-sm border border-slate-200">
    <div class="flex items-center justify-between mb-3">
      <h3 class="font-extrabold text-slate-900 text-sm sm:text-base">Currently Inside Selected Booth</h3>
      <span id="inside-count" class="px-2.5 py-0.5 rounded-full bg-indigo-100 text-indigo-700 text-xs font-bold">0 inside</span>
    </div>
    <div id="inside-list" class="space-y-2 text-sm text-slate-500">Loading...</div>
  </div>
</div>

<script>
let html5QrCode = null, lastScanCode = '', lastScanTime = 0;
function startScanner() {
  if (html5QrCode) return;
  html5QrCode = new Html5Qrcode("qr-reader");
  html5QrCode.start({ facingMode: "environment" }, { fps: 10, qrbox: { width: 230, height: 230 } }, (txt) => {
    const now = Date.now();
    if (txt === lastScanCode && now - lastScanTime < 3000) return;
    lastScanCode = txt; lastScanTime = now;
    submitScan(txt);
  }).then(() => {
    document.getElementById('btn-start-cam').classList.add('hidden');
    document.getElementById('btn-stop-cam').classList.remove('hidden');
  }).catch(err => {
    html5QrCode = null;
    showResult(false, 'Camera unavailable (' + err + '). Use manual ID entry below.');
  });
}
function stopScanner() {
  if (!html5QrCode) return;
  html5QrCode.stop().then(() => {
    html5QrCode.clear(); html5QrCode = null;
    document.getElementById('btn-start-cam').classList.remove('hidden');
    document.getElementById('btn-stop-cam').classList.add('hidden');
  });
}
function submitScan(code, forceMode) {
  if (!code || !code.trim()) return;
  fetch("{{ url_for('admin_api_scan_checkin') }}", {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      participant_code: code.trim(),
      booth_id: document.getElementById('booth-select').value,
      mode: forceMode || document.getElementById('mode-select').value,
      allow_early: document.getElementById('allow-early').checked
    })
  }).then(r => r.json()).then(data => {
    showResult(data.ok, data.message);
    if (data.ok) document.getElementById('manual-code').value = '';
    loadInside();
  }).catch(() => showResult(false, 'Network error while processing scan.'));
}
function showResult(ok, msg) {
  const el = document.getElementById('scan-result');
  el.classList.remove('hidden','bg-emerald-500/20','text-emerald-200','border-emerald-400/40','bg-rose-500/20','text-rose-200','border-rose-400/40');
  el.classList.add('border', ok ? 'bg-emerald-500/20' : 'bg-rose-500/20', ok ? 'text-emerald-200' : 'text-rose-200', ok ? 'border-emerald-400/40' : 'border-rose-400/40');
  el.innerText = msg;
}
function loadInside() {
  const bid = document.getElementById('booth-select').value;
  if (!bid) return;
  fetch("{{ url_for('admin_api_booth_inside') }}?booth_id=" + encodeURIComponent(bid))
    .then(r => r.json()).then(data => {
      const box = document.getElementById('inside-list');
      document.getElementById('inside-count').innerText = data.inside.length + ' inside';
      if (!data.inside.length) { box.innerHTML = '<p class="text-xs text-slate-400 py-3 text-center">No participants currently inside this booth.</p>'; return; }
      box.innerHTML = data.inside.map(i => `
        <div class="flex flex-wrap items-center justify-between gap-2 p-3 rounded-xl border ${i.ready ? 'bg-emerald-50 border-emerald-200' : 'bg-amber-50/70 border-amber-200'}">
          <div><div class="font-bold text-slate-900 text-sm">${i.full_name} <span class="font-mono text-xs text-slate-500">(${i.participant_code})</span></div>
          <div class="text-xs ${i.ready ? 'text-emerald-700 font-bold' : 'text-amber-700'}">${i.ready ? '✅ Ready for Check-Out!' : '⏱ Wait ' + i.remaining + 's more'}</div></div>
          <button onclick="submitScan('${i.participant_code}','checkout')" class="px-3 py-1.5 rounded-lg text-xs font-bold ${i.ready ? 'bg-emerald-600 text-white' : 'bg-white border border-slate-200 text-slate-600'}">Scan Out</button>
        </div>`).join('');
    });
}
loadInside();
setInterval(loadInside, 3000);
</script>
{% endblock %}""",

    "admin_prizes.html": r"""{% extends "admin_layout.html" %}
{% block title %}Prize Collection - {{ event.name }}{% endblock %}
{% block admin_content %}
<div class="grid lg:grid-cols-12 gap-6">
  <div class="lg:col-span-7 space-y-6">
    <div class="bg-white rounded-3xl shadow-sm border border-slate-200 overflow-hidden">
      <div class="px-5 py-4 text-white font-extrabold flex items-center justify-between" style="background: {{ event.primary_color }};">
        <span>Prize Collection — Counter Redemption</span><span class="text-xs font-normal opacity-80">Lookup ID</span>
      </div>
      <div class="p-5 sm:p-6 space-y-5">
        <div class="flex flex-col sm:flex-row gap-2">
          <input type="text" id="lookup-code" placeholder="Enter Participant ID (e.g., HBN2026001234)" onkeydown="if(event.key==='Enter'){lookupParticipant();}" class="flex-1 px-4 py-2.5 rounded-xl border border-slate-200 font-mono text-sm uppercase" />
          <button onclick="lookupParticipant()" class="px-5 py-2.5 rounded-xl text-white font-bold text-sm" style="background: {{ event.primary_color }};">Lookup</button>
        </div>
        <div id="lookup-error" class="hidden text-sm text-rose-600 font-semibold"></div>
        <div id="participant-card" class="hidden grid sm:grid-cols-2 gap-5 pt-3 border-t border-slate-100 items-center">
          <div class="text-center p-4 bg-slate-50 rounded-2xl border border-slate-100">
            <div id="redeem-qr" class="inline-block bg-white p-3 rounded-xl shadow-sm"></div>
            <div class="text-xs text-slate-400 mt-3">Participant ID</div>
            <div id="p-code" class="font-mono font-bold text-slate-800"></div>
          </div>
          <div class="space-y-3">
            <div><div class="text-xs text-slate-400">Participant Details</div><div id="p-name" class="text-xl font-extrabold text-slate-900"></div><div id="p-email" class="text-xs text-slate-500 break-all"></div></div>
            <div><div class="text-xs text-slate-400">Total Points</div><div id="p-points" class="text-2xl font-extrabold text-amber-500"></div></div>
            <div><div class="text-xs text-slate-400 mb-1.5">Eligible Prizes</div><div id="p-prizes" class="space-y-2"></div></div>
          </div>
        </div>
        <div id="redeem-feedback" class="hidden p-3 rounded-xl text-sm font-bold"></div>
      </div>
    </div>

    <div class="bg-white rounded-2xl p-5 sm:p-6 shadow-sm border border-slate-100">
      <h3 class="font-extrabold text-slate-800 mb-3">Recent Redemptions</h3>
      <div class="space-y-2 text-sm">
        {% for r in redemptions %}
          <div class="flex flex-wrap items-center justify-between gap-2 p-3 rounded-xl bg-slate-50">
            <div><span class="font-bold">{{ r.full_name }}</span> <span class="text-xs text-slate-400">({{ r.participant_code }})</span> &rarr; <span class="font-semibold text-indigo-700">{{ r.prize_name }}</span></div>
            <span class="text-xs text-slate-400">{{ r.redeemed_at }}</span>
          </div>
        {% else %}
          <p class="text-slate-400 text-sm">No prizes redeemed yet.</p>
        {% endfor %}
      </div>
    </div>
  </div>

  <div class="lg:col-span-5 space-y-5">
    <div class="bg-white rounded-2xl p-5 sm:p-6 shadow-sm border border-slate-100">
      <h3 class="font-extrabold text-slate-900 mb-3">Add / Customize Event Prizes</h3>
      <form method="POST" class="space-y-3">
        <input type="text" name="name" required placeholder="Prize Name (e.g., Merchandise Kit)" class="w-full px-3.5 py-2.5 rounded-xl border border-slate-200 text-sm" />
        <input type="text" name="description" placeholder="Short description" class="w-full px-3.5 py-2.5 rounded-xl border border-slate-200 text-sm" />
        <div class="grid grid-cols-3 gap-2">
          <div><label class="text-[11px] font-bold text-slate-400">Min Pts</label><input type="number" name="min_points" value="10" min="1" class="w-full px-3 py-2 rounded-xl border border-slate-200 text-sm" /></div>
          <div><label class="text-[11px] font-bold text-slate-400">Stock</label><input type="number" name="stock" value="100" min="0" class="w-full px-3 py-2 rounded-xl border border-slate-200 text-sm" /></div>
          <div><label class="text-[11px] font-bold text-slate-400">Icon</label><input type="text" name="icon_emoji" value="🎁" class="w-full px-3 py-2 rounded-xl border border-slate-200 text-sm text-center" /></div>
        </div>
        <button type="submit" class="w-full py-2.5 rounded-xl text-white font-bold text-sm" style="background: {{ event.primary_color }};">+ Add Prize</button>
      </form>
    </div>

    <div class="bg-white rounded-2xl p-5 sm:p-6 shadow-sm border border-slate-100 space-y-3">
      <h3 class="font-extrabold text-slate-900">Configured Prizes</h3>
      {% for p in prizes %}
        <div class="flex items-center justify-between p-3 rounded-xl bg-slate-50 border border-slate-100">
          <div><div class="font-bold text-sm">{{ p.icon_emoji }} {{ p.name }}</div><div class="text-xs text-slate-500">Min {{ p.min_points }} pts &bull; Stock: {{ p.stock }} &bull; Claimed: {{ p.redeemed_count }}</div></div>
          <form method="POST" action="{{ url_for('admin_delete_prize', prize_id=p.id) }}" onsubmit="return confirm('Delete prize?');"><button class="text-xs font-bold text-rose-600 hover:underline">Delete</button></form>
        </div>
      {% endfor %}
    </div>
  </div>
</div>
<script>
let currentCode = '';
function lookupParticipant() {
  const code = document.getElementById('lookup-code').value.trim();
  if (!code) return;
  fetch("{{ url_for('admin_api_participant_lookup') }}?code=" + encodeURIComponent(code))
    .then(r => r.json()).then(data => {
      const err = document.getElementById('lookup-error'), card = document.getElementById('participant-card');
      if (!data.ok) { err.innerText = data.message; err.classList.remove('hidden'); card.classList.add('hidden'); return; }
      err.classList.add('hidden'); card.classList.remove('hidden');
      currentCode = data.user.participant_code;
      document.getElementById('p-name').innerText = data.user.full_name;
      document.getElementById('p-email').innerText = data.user.email;
      document.getElementById('p-code').innerText = currentCode;
      document.getElementById('p-points').innerText = '⭐ ' + data.user.total_points + ' pts';
      renderSingleQR('redeem-qr', currentCode, 130);
      const pBox = document.getElementById('p-prizes'); pBox.innerHTML = '';
      data.prizes.forEach(p => {
        const div = document.createElement('div');
        div.className = 'flex items-center justify-between gap-2 p-2.5 rounded-xl border text-xs ' + (p.eligible ? 'bg-indigo-50 border-indigo-200' : 'bg-slate-50 border-slate-200 opacity-70');
        let btn = p.already_redeemed ? '<span class="px-2 py-1 rounded bg-emerald-100 text-emerald-700 font-bold shrink-0">Redeemed</span>'
          : (p.eligible ? `<button onclick="confirmRedeem(${p.id})" class="px-3 py-1.5 rounded-lg bg-indigo-600 text-white font-bold shrink-0">Confirm</button>` : `<span class="text-slate-400 shrink-0">Need ${p.min_points} pts</span>`);
        div.innerHTML = `<div><strong>${p.icon_emoji} ${p.name}</strong><div class="text-slate-500">Min ${p.min_points} pts (Stock: ${p.stock})</div></div>${btn}`;
        pBox.appendChild(div);
      });
    });
}
function confirmRedeem(prizeId) {
  fetch("{{ url_for('admin_api_redeem_prize') }}", {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ participant_code: currentCode, prize_id: prizeId })
  }).then(r => r.json()).then(data => {
    const fb = document.getElementById('redeem-feedback');
    fb.classList.remove('hidden','bg-emerald-50','text-emerald-700','bg-rose-50','text-rose-700');
    fb.classList.add(data.ok ? 'bg-emerald-50' : 'bg-rose-50', data.ok ? 'text-emerald-700' : 'text-rose-700');
    fb.innerText = data.message;
    if (data.ok) lookupParticipant();
  });
}
</script>
{% endblock %}""",

    "admin_participants.html": r"""{% extends "admin_layout.html" %}
{% block title %}Participants & Data - {{ event.name }}{% endblock %}
{% block admin_content %}
<div class="bg-white rounded-2xl p-5 sm:p-6 shadow-sm border border-slate-100">
  <div class="flex flex-wrap items-center justify-between gap-4 mb-5">
    <div><h2 class="text-lg font-extrabold text-slate-900">All Participants & Program Data</h2><p class="text-xs text-slate-500">Filter by booth or search participant details</p></div>
    <a href="{{ url_for('admin_export_csv') }}" class="px-4 py-2 rounded-xl bg-emerald-600 text-white text-xs font-bold">⬇ Export All Data (CSV)</a>
  </div>
  <form method="GET" class="flex flex-col sm:flex-row gap-3 mb-5">
    <input type="text" name="q" value="{{ q }}" placeholder="Search name, email, or Participant ID..." class="flex-1 px-4 py-2.5 rounded-xl border border-slate-200 text-sm" />
    <select name="booth_id" class="px-4 py-2.5 rounded-xl border border-slate-200 text-sm bg-white">
      <option value="">All Booths / Programs</option>
      {% for b in booths %}<option value="{{ b.id }}" {% if booth_filter == (b.id|string) %}selected{% endif %}>{{ b.name }}</option>{% endfor %}
    </select>
    <button type="submit" class="px-5 py-2.5 rounded-xl text-white font-bold text-sm" style="background: {{ event.primary_color }};">Filter</button>
  </form>
  <div class="overflow-x-auto">
    <table class="w-full text-sm text-left min-w-[580px]">
      <thead><tr class="text-xs uppercase text-slate-400 border-b border-slate-200"><th class="py-3">Participant ID</th><th class="py-3">Name & Contact</th><th class="py-3">Points</th><th class="py-3">Entries</th><th class="py-3">Prizes</th><th class="py-3">Joined At</th></tr></thead>
      <tbody class="divide-y divide-slate-100">
        {% for p in participants %}
          <tr>
            <td class="py-3 font-mono font-bold text-indigo-700">{{ p.participant_code }}</td>
            <td class="py-3"><div class="font-bold text-slate-900">{{ p.full_name }}</div><div class="text-xs text-slate-500">{{ p.email }} {% if p.phone %}&bull; {{ p.phone }}{% endif %}</div></td>
            <td class="py-3 font-extrabold text-amber-600">⭐ {{ p.total_points }}</td>
            <td class="py-3">{{ p.visits }}</td>
            <td class="py-3">{{ p.prizes_claimed }}</td>
            <td class="py-3 text-xs text-slate-400">{{ p.joined_at }}</td>
          </tr>
        {% else %}
          <tr><td colspan="6" class="py-8 text-center text-slate-400">No participants found.</td></tr>
        {% endfor %}
      </tbody>
    </table>
  </div>
</div>
{% endblock %}""",

    "admin_push_email.html": r"""{% extends "admin_layout.html" %}
{% block title %}Push Email - {{ event.name }}{% endblock %}
{% block admin_content %}
<div class="grid lg:grid-cols-12 gap-6">
  <div class="lg:col-span-7 bg-white rounded-2xl p-5 sm:p-6 shadow-sm border border-slate-100">
    <h2 class="text-lg font-extrabold text-slate-900">Push Custom Email Broadcast</h2>
    <p class="text-xs text-slate-500 mb-5">Send announcements via Gmail SMTP (<strong>mbm.event04@gmail.com</strong>).</p>
    <form method="POST" class="space-y-4">
      <div>
        <label class="block text-xs font-bold uppercase text-slate-500 mb-1">Target Audience</label>
        <select name="audience" id="aud-select" onchange="toggleAudience()" class="w-full px-4 py-2.5 rounded-xl border border-slate-200 text-sm bg-white">
          <option value="all">All Registered Participants</option>
          <option value="booth">Visitors of a Specific Booth</option>
          <option value="points">Participants With Minimum Points</option>
        </select>
      </div>
      <div id="aud-booth" class="hidden">
        <label class="block text-xs font-bold uppercase text-slate-500 mb-1">Select Booth</label>
        <select name="booth_id" class="w-full px-4 py-2.5 rounded-xl border border-slate-200 text-sm bg-white">{% for b in booths %}<option value="{{ b.id }}">{{ b.name }}</option>{% endfor %}</select>
      </div>
      <div id="aud-pts" class="hidden"><label class="block text-xs font-bold uppercase text-slate-500 mb-1">Minimum Points</label><input type="number" name="min_points" value="10" min="0" class="w-full px-4 py-2.5 rounded-xl border border-slate-200 text-sm" /></div>
      <div><label class="block text-xs font-bold uppercase text-slate-500 mb-1">Email Subject *</label><input type="text" name="subject" required class="w-full px-4 py-2.5 rounded-xl border border-slate-200 text-sm" /></div>
      <div><label class="block text-xs font-bold uppercase text-slate-500 mb-1">Message Content *</label><textarea name="message" required rows="6" class="w-full px-4 py-3 rounded-xl border border-slate-200 text-sm"></textarea></div>
      <button type="submit" class="w-full py-3 rounded-xl text-white font-bold shadow-lg" style="background: {{ event.primary_color }};">✉️ Push Email Now</button>
    </form>
  </div>
  <div class="lg:col-span-5 bg-white rounded-2xl p-5 sm:p-6 shadow-sm border border-slate-100">
    <h3 class="font-extrabold text-slate-900 mb-4">Sent Broadcast History</h3>
    <div class="space-y-3">
      {% for log in logs %}
        <div class="p-3.5 rounded-xl bg-slate-50 border border-slate-100">
          <div class="flex justify-between gap-2"><div class="font-bold text-sm text-slate-800">{{ log.subject }}</div><span class="px-2 py-0.5 rounded-full bg-indigo-100 text-indigo-700 text-[11px] font-bold shrink-0">{{ log.recipient_count }} sent</span></div>
          <div class="text-xs text-slate-500 mt-1">{{ log.audience }} &bull; {{ log.sent_at }}</div>
        </div>
      {% else %}
        <p class="text-sm text-slate-400">No push emails sent yet.</p>
      {% endfor %}
    </div>
  </div>
</div>
<script>
function toggleAudience() {
  const v = document.getElementById('aud-select').value;
  document.getElementById('aud-booth').classList.toggle('hidden', v !== 'booth');
  document.getElementById('aud-pts').classList.toggle('hidden', v !== 'points');
}
</script>
{% endblock %}""",

    "admin_settings.html": r"""{% extends "admin_layout.html" %}
{% block title %}Customize Page - {{ event.name }}{% endblock %}
{% block admin_content %}
<div class="max-w-4xl bg-white rounded-2xl p-5 sm:p-6 shadow-sm border border-slate-100">
  <div class="flex flex-wrap items-center justify-between gap-3 mb-4 pb-4 border-b border-slate-100">
    <div><h2 class="text-lg font-extrabold text-slate-900">Customize Event Page & Branding</h2><p class="text-xs text-slate-500">All participant mobile screens update live.</p></div>
    <div class="text-xs bg-indigo-50 text-indigo-700 px-3 py-2 rounded-xl font-mono break-all">Public Link: <a href="{{ public_url }}" target="_blank" class="underline font-bold">{{ public_url }}</a></div>
  </div>
  <form method="POST" enctype="multipart/form-data" class="space-y-4">
    <div class="grid md:grid-cols-2 gap-4">
      <div><label class="block text-xs font-bold uppercase text-slate-500 mb-1">Event Name</label><input type="text" name="name" value="{{ event.name }}" required class="w-full px-4 py-2.5 rounded-xl border border-slate-200 text-sm" /></div>
      <div><label class="block text-xs font-bold uppercase text-slate-500 mb-1">Organizer</label><input type="text" name="organizer" value="{{ event.organizer }}" required class="w-full px-4 py-2.5 rounded-xl border border-slate-200 text-sm" /></div>
    </div>
    <div><label class="block text-xs font-bold uppercase text-slate-500 mb-1">Tagline / Motto</label><input type="text" name="tagline" value="{{ event.tagline }}" class="w-full px-4 py-2.5 rounded-xl border border-slate-200 text-sm" /></div>
    <div class="grid md:grid-cols-2 gap-4">
      <div><label class="block text-xs font-bold uppercase text-slate-500 mb-1">Event Dates</label><input type="text" name="event_dates" value="{{ event.event_dates }}" class="w-full px-4 py-2.5 rounded-xl border border-slate-200 text-sm" /></div>
      <div><label class="block text-xs font-bold uppercase text-slate-500 mb-1">Venue</label><input type="text" name="venue" value="{{ event.venue }}" class="w-full px-4 py-2.5 rounded-xl border border-slate-200 text-sm" /></div>
    </div>
    <div><label class="block text-xs font-bold uppercase text-slate-500 mb-1">Description</label><textarea name="description" rows="2" class="w-full px-4 py-2.5 rounded-xl border border-slate-200 text-sm">{{ event.description }}</textarea></div>
    <div><label class="block text-xs font-bold uppercase text-slate-500 mb-1">Live Announcement Banner</label><input type="text" name="announcement" value="{{ event.announcement }}" class="w-full px-4 py-2.5 rounded-xl border border-slate-200 text-sm" /></div>
    <div class="grid grid-cols-2 gap-4">
      <div><label class="block text-xs font-bold uppercase text-slate-500 mb-1">Primary Color</label><input type="color" name="primary_color" value="{{ event.primary_color }}" class="h-10 w-20 rounded border border-slate-200" /></div>
      <div><label class="block text-xs font-bold uppercase text-slate-500 mb-1">Accent Color</label><input type="color" name="accent_color" value="{{ event.accent_color }}" class="h-10 w-20 rounded border border-slate-200" /></div>
    </div>
    <div class="grid md:grid-cols-2 gap-4">
      <div class="space-y-2">
        <label class="block text-xs font-bold uppercase text-slate-500">Event Profile Picture (Logo)</label>
        {% if event.logo_url %}<div class="flex items-center gap-3"><img src="{{ event.logo_url }}" class="w-14 h-14 rounded-xl object-cover border" /><label class="text-xs text-slate-500 flex items-center gap-1"><input type="checkbox" name="remove_logo" value="1" /> Remove</label></div>{% endif %}
        <input type="file" name="logo_file" accept="image/*" class="w-full text-xs" />
        <input type="text" name="logo_url" value="{{ event.logo_url }}" placeholder="...or paste an image link" class="w-full px-4 py-2 rounded-xl border border-slate-200 text-xs" />
      </div>
      <div class="space-y-2">
        <label class="block text-xs font-bold uppercase text-slate-500">Event Background / Banner Picture</label>
        {% if event.banner_url %}<div class="flex items-center gap-3"><img src="{{ event.banner_url }}" class="w-24 h-14 rounded-xl object-cover border" /><label class="text-xs text-slate-500 flex items-center gap-1"><input type="checkbox" name="remove_banner" value="1" /> Remove</label></div>{% endif %}
        <input type="file" name="banner_file" accept="image/*" class="w-full text-xs" />
        <input type="text" name="banner_url" value="{{ event.banner_url }}" placeholder="...or paste an image link" class="w-full px-4 py-2 rounded-xl border border-slate-200 text-xs" />
      </div>
    </div>
    <button type="submit" class="px-6 py-3 rounded-xl text-white font-bold shadow-lg" style="background: {{ event.primary_color }};">Save Page Customizations</button>
  </form>
</div>
{% endblock %}""",

    "p_layout.html": r"""{% extends "base.html" %}
{% block body %}
<div class="min-h-[100dvh] bg-white sm:bg-slate-200/70 flex justify-center sm:py-6 sm:px-4">
  <div class="w-full sm:max-w-[440px] bg-white sm:rounded-[34px] sm:shadow-2xl flex flex-col min-h-[100dvh] sm:min-h-[780px] sm:border border-slate-200 relative overflow-x-hidden">
    <header class="px-4 sm:px-5 py-3.5 flex items-center justify-between border-b border-slate-100 bg-white/95 backdrop-blur sticky top-0 z-20">
      <div class="flex items-center gap-2.5 min-w-0">
        {% if event.logo_url %}<img src="{{ event.logo_url }}" class="w-8 h-8 rounded-lg object-cover shrink-0" />
        {% else %}<div class="w-8 h-8 rounded-lg flex items-center justify-center text-white text-xs font-extrabold shrink-0" style="background: {{ event.primary_color }};">{{ event.name[:2].upper() }}</div>{% endif %}
        <span class="font-extrabold text-sm sm:text-base text-slate-900 truncate">{% block mobile_header %}{{ event.name }}{% endblock %}</span>
      </div>
      <a href="{{ url_for('participant_points', slug=event.slug) }}" id="header-pts-pill" class="px-3 py-1 rounded-full text-xs font-extrabold text-white shrink-0" style="background: {{ event.primary_color }};">⭐ {{ ep.total_points }} pts</a>
    </header>
    <main class="flex-1 p-4 sm:p-5 pb-24">{% block mobile_content %}{% endblock %}</main>
    <nav class="fixed sm:sticky bottom-0 left-0 right-0 w-full bg-white/95 backdrop-blur border-t border-slate-200 px-2 pt-2 safe-pb grid grid-cols-4 text-center text-[11px] font-semibold z-30">
      <a href="{{ url_for('participant_home', slug=event.slug) }}" class="flex flex-col items-center gap-0.5 py-1 {% if tab=='home' %}font-extrabold{% else %}text-slate-400{% endif %}" style="{% if tab=='home' %}color: {{ event.primary_color }};{% endif %}"><span class="text-xl leading-none">🏠</span><span>Home</span></a>
      <a href="{{ url_for('participant_points', slug=event.slug) }}" class="flex flex-col items-center gap-0.5 py-1 {% if tab=='points' %}font-extrabold{% else %}text-slate-400{% endif %}" style="{% if tab=='points' %}color: {{ event.primary_color }};{% endif %}"><span class="text-xl leading-none">⭐</span><span>My Points</span></a>
      <a href="{{ url_for('participant_prizes', slug=event.slug) }}" class="flex flex-col items-center gap-0.5 py-1 {% if tab=='prizes' %}font-extrabold{% else %}text-slate-400{% endif %}" style="{% if tab=='prizes' %}color: {{ event.primary_color }};{% endif %}"><span class="text-xl leading-none">🎁</span><span>Prizes</span></a>
      <a href="{{ url_for('participant_profile', slug=event.slug) }}" class="flex flex-col items-center gap-0.5 py-1 {% if tab=='profile' %}font-extrabold{% else %}text-slate-400{% endif %}" style="{% if tab=='profile' %}color: {{ event.primary_color }};{% endif %}"><span class="text-xl leading-none">👤</span><span>Profile</span></a>
    </nav>
  </div>
</div>
{% endblock %}""",

    "p_home.html": r"""{% extends "p_layout.html" %}
{% block title %}{{ event.name }}{% endblock %}
{% block mobile_header %}{{ event.name }}{% endblock %}
{% block mobile_content %}
{% if event.announcement %}
  <div class="mb-4 px-3.5 py-2.5 rounded-2xl text-xs font-medium bg-indigo-50 text-indigo-800 border border-indigo-100">📢 {{ event.announcement }}</div>
{% endif %}

{% if active_ci %}
  <a href="{{ url_for('participant_booth', slug=event.slug, booth_id=active_ci.booth_id) }}"
     class="mb-4 p-3.5 rounded-2xl bg-amber-50 border border-amber-200 flex items-center justify-between gap-2">
    <div class="min-w-0">
      <div class="text-xs font-extrabold text-amber-800">⏱ Checked In at Booth</div>
      <div class="text-xs text-amber-700 truncate">{{ active_ci.booth_name }} — Tap to view live timer</div>
    </div>
    <span class="text-xs font-bold text-amber-900 shrink-0">Open &rarr;</span>
  </a>
{% endif %}

<div class="bg-white rounded-3xl shadow-md border border-slate-100 overflow-hidden">
  {% if event.banner_url %}<img src="{{ event.banner_url }}" class="w-full h-28 object-cover" />{% endif %}
  <div class="p-5 text-center">
    <h2 class="text-lg font-extrabold text-slate-900">{{ current_user.full_name }}</h2>
    <p class="text-xs text-slate-500 mt-0.5">Participant ID: <span class="font-mono font-bold text-slate-700">{{ current_user.participant_code }}</span></p>
    <button onclick="openIdentityQR()" class="mt-4 w-full py-3 rounded-full text-white font-bold shadow-lg" style="background: {{ event.primary_color }};">📱 Show My QR Code</button>
    <p class="text-[11px] text-slate-400 mt-2">Tap a booth below to see its details</p>
  </div>
</div>

<div id="home-qr-modal" class="hidden fixed inset-0 bg-black/60 z-50 flex items-center justify-center p-4">
  <div class="bg-white rounded-3xl p-6 max-w-xs w-full text-center shadow-2xl">
    <h3 class="font-extrabold text-slate-900">{{ current_user.full_name }}</h3>
    <p class="text-xs font-mono text-slate-500 mb-4">{{ current_user.participant_code }}</p>
    <div id="identity-qr" class="inline-block p-3 border rounded-2xl"></div>
    <p class="text-xs text-slate-500 mt-3">Show to booth staff to Check In / Check Out</p>
    <button onclick="document.getElementById('home-qr-modal').classList.add('hidden')" class="mt-4 w-full py-2.5 rounded-xl bg-slate-100 font-bold text-sm text-slate-700">Close</button>
  </div>
</div>

<a href="{{ url_for('participant_points', slug=event.slug) }}" class="mt-4 rounded-2xl p-4 bg-gradient-to-r from-indigo-50 to-purple-50 border border-indigo-100 flex items-center justify-between">
  <div><div class="text-xs font-semibold text-slate-500">Current Points</div><div id="home-pts" class="text-2xl font-extrabold" style="color: {{ event.primary_color }};">⭐ {{ ep.total_points }} pts</div></div>
  <div class="text-4xl">🏆</div>
</a>

<div class="mt-6">
  <div class="flex items-center justify-between mb-2.5"><h3 class="text-sm font-extrabold text-slate-800">Event Booths / Programs</h3><span class="text-[11px] text-slate-400">Staff scan required</span></div>
  <div class="space-y-2.5">
    {% for b in booths %}
      <a href="{{ url_for('participant_booth', slug=event.slug, booth_id=b.id) }}" class="p-3.5 rounded-2xl border border-slate-100 bg-slate-50 hover:bg-indigo-50/50 transition flex items-center justify-between gap-3">
        <div class="flex items-center gap-3 min-w-0">
          <span class="w-11 h-11 rounded-xl overflow-hidden flex items-center justify-center text-2xl shrink-0 bg-white border border-slate-100">{% if b.profile_image %}<img src="{{ b.profile_image }}" class="w-full h-full object-cover" />{% else %}{{ b.icon_emoji }}{% endif %}</span>
          <div class="min-w-0"><div class="font-bold text-sm text-slate-900 truncate">{{ b.name }}</div><div class="text-xs text-slate-500 truncate">{{ b.location or event.venue }} &bull; Stay {{ b.min_stay_seconds }}s</div></div>
        </div>
        <span class="px-2.5 py-1 rounded-xl text-xs font-extrabold text-white shrink-0" style="background: {{ event.primary_color }};">+{{ b.points_reward }} pt</span>
      </a>
    {% endfor %}
  </div>
</div>

<script>
function openIdentityQR() {
  renderSingleQR("identity-qr", {{ current_user.participant_code|tojson }}, Math.min(190, Math.max(145, window.innerWidth - 150)));
  document.getElementById('home-qr-modal').classList.remove('hidden');
}
let initialActiveId = {{ active_ci.id if active_ci else 'null' }};
setInterval(() => {
  fetch("{{ url_for('participant_api_status', slug=event.slug) }}").then(r => r.json()).then(data => {
    if (!data.ok) return;
    document.getElementById('home-pts').innerText = '⭐ ' + data.total_points + ' pts';
    document.getElementById('header-pts-pill').innerText = '⭐ ' + data.total_points + ' pts';
    if (data.active_checkin && data.active_checkin.id !== initialActiveId) {
      window.location.href = "/app/{{ event.slug }}/booth/" + data.active_checkin.booth_id;
    }
  }).catch(() => {});
}, 3000);
</script>
{% endblock %}""",

    "p_booth.html": r"""{% extends "p_layout.html" %}
{% block title %}Booth Status - {{ booth.name }}{% endblock %}
{% block mobile_header %}Booth Check-In{% endblock %}
{% block mobile_content %}
{% set gallery = booth.gallery|fromjson %}
<div class="-mx-4 -mt-4 sm:-mx-5 sm:-mt-5 h-40 sm:h-44 overflow-hidden relative" style="background: linear-gradient(135deg, {{ event.primary_color }}, {{ event.accent_color }});">
  {% if booth.cover_image %}<img src="{{ booth.cover_image }}" class="w-full h-full object-cover" />{% endif %}
  <div class="absolute inset-0 bg-gradient-to-t from-black/30 to-transparent"></div>
</div>
<div class="text-center -mt-11 relative space-y-4">
  <div class="w-[88px] h-[88px] mx-auto rounded-3xl bg-white border-4 border-white shadow-lg overflow-hidden flex items-center justify-center text-4xl">
    {% if booth.profile_image %}<img src="{{ booth.profile_image }}" class="w-full h-full object-cover" />{% else %}{{ booth.icon_emoji }}{% endif %}
  </div>
  <div>
    <h2 class="text-xl font-extrabold text-slate-900">{{ booth.name }}</h2>
    {% if booth.location %}<p class="text-xs text-slate-500 mt-1">📍 {{ booth.location }}</p>{% endif %}
    {% if booth.description %}<p class="text-sm text-slate-600 mt-2 px-2">{{ booth.description }}</p>{% endif %}
    <p class="text-xs font-semibold mt-2" style="color: {{ event.primary_color }};">Stay for at least {{ booth.min_stay_seconds }} second(s) to earn {{ booth.points_reward }} point(s)!</p>
  </div>

  {% if booth.details %}
    <div class="text-left bg-slate-50 rounded-2xl border border-slate-100 p-4">
      <div class="text-xs font-extrabold uppercase tracking-wide text-slate-500 mb-1.5">About this booth</div>
      <p class="text-sm text-slate-700 whitespace-pre-line">{{ booth.details }}</p>
    </div>
  {% endif %}

  {% if gallery %}
    <div class="text-left">
      <div class="text-xs font-extrabold uppercase tracking-wide text-slate-500 mb-2">Gallery</div>
      <div class="grid grid-cols-3 gap-2">
        {% for img in gallery %}
          <button type="button" onclick="openLightbox('{{ img }}')" class="aspect-square rounded-xl overflow-hidden bg-slate-100"><img src="{{ img }}" class="w-full h-full object-cover" loading="lazy" /></button>
        {% endfor %}
      </div>
    </div>
  {% endif %}

  {% if open_ci %}
    <div class="py-3">
      <div id="timer-ring" class="w-40 h-40 sm:w-44 sm:h-44 mx-auto rounded-full border-[10px] flex flex-col items-center justify-center shadow-lg transition-colors" style="border-color: {{ event.primary_color }};">
        <div id="timer-display" class="text-3xl font-extrabold text-slate-900 font-mono">--:--</div>
        <div id="timer-sub" class="text-xs text-slate-500 mt-1">Remaining Time</div>
      </div>
    </div>
    <div id="staff-checkout-box" class="p-4 rounded-2xl bg-indigo-50 border border-indigo-100 text-xs text-indigo-800 space-y-1.5">
      <div id="staff-checkout-title" class="font-extrabold text-sm">Waiting for Stay Timer...</div>
      <p id="staff-checkout-desc">Once the timer reaches 00:00, show your QR code to booth staff to scan you out and collect your points.</p>
    </div>
    <button onclick="document.getElementById('booth-qr-modal').classList.remove('hidden')" class="w-full py-3.5 rounded-full text-white font-bold shadow-lg" style="background: {{ event.primary_color }};">Show My QR Code to Booth Staff</button>

    <script>
    const activeCiId = {{ open_ci.id }};
    let rem = {{ remaining_seconds }};
    function renderTimer() {
      const m = String(Math.floor(rem / 60)).padStart(2,'0'), s = String(rem % 60).padStart(2,'0');
      document.getElementById('timer-display').innerText = m + ':' + s;
      if (rem <= 0) {
        document.getElementById('timer-sub').innerText = 'Ready for Staff Scan!';
        document.getElementById('timer-ring').style.borderColor = '#10B981';
        const box = document.getElementById('staff-checkout-box');
        box.classList.remove('bg-indigo-50','border-indigo-100','text-indigo-800');
        box.classList.add('bg-emerald-50','border-emerald-200','text-emerald-800');
        document.getElementById('staff-checkout-title').innerText = '✅ Time Complete! Scan Out Now';
        document.getElementById('staff-checkout-desc').innerText = 'Show your QR code to booth staff now to check out and receive +{{ booth.points_reward }} point(s).';
      }
    }
    renderTimer();
    setInterval(() => { if (rem > 0) { rem -= 1; renderTimer(); } }, 1000);
    setInterval(() => {
      fetch("{{ url_for('participant_api_status', slug=event.slug) }}").then(r => r.json()).then(data => {
        if (!data.ok) return;
        if (data.latest_checkout && data.latest_checkout.id === activeCiId) {
          window.location.href = "/app/{{ event.slug }}/checkout-success/" + activeCiId;
        } else if (data.active_checkin && data.active_checkin.id === activeCiId) {
          rem = data.active_checkin.remaining_seconds; renderTimer();
        }
      }).catch(() => {});
    }, 3000);
    </script>
  {% else %}
    <div class="bg-slate-50 rounded-3xl p-5 border border-slate-200 space-y-3">
      <div class="text-xs font-extrabold uppercase tracking-wide" style="color: {{ event.primary_color }};">Staff QR Scan Required</div>
      <p class="text-xs text-slate-600">Participants cannot check in themselves. When you are at <strong>{{ booth.name }}</strong>, show your QR code to the staff to Check In.</p>
      <button onclick="document.getElementById('booth-qr-modal').classList.remove('hidden')" class="w-full py-3.5 rounded-full text-white font-bold shadow-lg" style="background: {{ event.primary_color }};">Show My QR Code to Booth Staff</button>
    </div>
    <script>
    setInterval(() => {
      fetch("{{ url_for('participant_api_status', slug=event.slug) }}").then(r => r.json()).then(data => {
        if (data.ok && data.active_checkin && data.active_checkin.booth_id === {{ booth.id }}) window.location.reload();
      }).catch(() => {});
    }, 3000);
    </script>
  {% endif %}
  <a href="{{ url_for('participant_home', slug=event.slug) }}" class="inline-block text-xs font-semibold text-slate-400 hover:text-slate-600 pt-2">&larr; Back to Home</a>
</div>

<div id="lightbox" class="hidden fixed inset-0 bg-black/90 z-50 flex items-center justify-center p-4" onclick="this.classList.add('hidden')">
  <img id="lightbox-img" class="max-w-full max-h-full rounded-xl" />
</div>
<script>
function openLightbox(src) {
  document.getElementById('lightbox-img').src = src;
  document.getElementById('lightbox').classList.remove('hidden');
}
</script>

<div id="booth-qr-modal" class="hidden fixed inset-0 bg-black/60 z-50 flex items-center justify-center p-4">
  <div class="bg-white rounded-3xl p-6 max-w-xs w-full text-center shadow-2xl">
    <h3 class="font-extrabold text-slate-900">{{ current_user.full_name }}</h3>
    <p class="text-xs font-mono text-slate-500 mb-4">{{ current_user.participant_code }}</p>
    <div id="modal-booth-qr" class="inline-block p-3 border rounded-2xl"></div>
    <p class="text-xs text-slate-500 mt-3">Show to booth staff to scan Check-Out</p>
    <button onclick="document.getElementById('booth-qr-modal').classList.add('hidden')" class="mt-4 w-full py-2.5 rounded-xl bg-slate-100 font-bold text-sm text-slate-700">Close</button>
  </div>
</div>
<script>renderSingleQR("modal-booth-qr", {{ current_user.participant_code|tojson }}, 170);</script>
{% endblock %}""",

    "p_checkout_success.html": r"""{% extends "p_layout.html" %}
{% block title %}Check-Out Successful!{% endblock %}
{% block mobile_header %}Check-Out{% endblock %}
{% block mobile_content %}
<div class="text-center py-6 space-y-5">
  <div class="w-20 h-20 mx-auto rounded-full bg-emerald-500 text-white flex items-center justify-center text-4xl shadow-lg">✓</div>
  <h2 class="text-2xl font-extrabold text-slate-900">Check-Out Successful!</h2>
  <div class="bg-indigo-50 rounded-2xl p-5 border border-indigo-100"><div class="text-sm font-bold text-indigo-800">You've earned +{{ ci.points_earned }} point(s)!</div><div class="text-xs text-slate-500 mt-1">{{ ci.booth_name }}</div></div>
  <div class="bg-slate-50 rounded-2xl p-5 border border-slate-100 flex items-center justify-center gap-4"><span class="text-4xl">⭐</span><div class="text-left"><div class="text-xs text-slate-500">Total Points</div><div class="text-3xl font-extrabold text-slate-900">{{ ep.total_points }} pts</div></div></div>
  <a href="{{ url_for('participant_home', slug=event.slug) }}" class="block w-full py-3.5 rounded-full text-white font-bold shadow-lg" style="background: {{ event.primary_color }};">Back to Home</a>
</div>
{% endblock %}""",

    "p_points.html": r"""{% extends "p_layout.html" %}
{% block title %}My Points - {{ event.name }}{% endblock %}
{% block mobile_header %}My Points{% endblock %}
{% block mobile_content %}
<div class="rounded-3xl p-5 sm:p-6 text-white shadow-lg flex items-center justify-between" style="background: linear-gradient(135deg, {{ event.primary_color }}, {{ event.accent_color }});">
  <div><div class="text-xs opacity-80">Total Points</div><div class="text-3xl font-extrabold mt-1">⭐ {{ ep.total_points }} pts</div></div>
  <div class="text-5xl">🏆</div>
</div>
<div class="mt-6">
  <div class="flex items-center justify-between mb-2.5"><h3 class="text-sm font-extrabold text-slate-800">Prize Eligibility</h3><a href="{{ url_for('participant_prizes', slug=event.slug) }}" class="text-xs font-bold" style="color: {{ event.primary_color }};">Collect Prize &rarr;</a></div>
  <div class="space-y-2.5">
    {% for p in prizes %}
      {% set ok = ep.total_points >= p.min_points %}
      <div class="p-3.5 rounded-2xl border flex items-center justify-between gap-2 {% if ok %}bg-emerald-50/60 border-emerald-200{% else %}bg-slate-50 border-slate-100 opacity-75{% endif %}">
        <div class="flex items-center gap-3 min-w-0"><span class="text-2xl shrink-0">{{ p.icon_emoji }}</span><div class="min-w-0"><div class="font-bold text-sm text-slate-900 truncate">{{ p.name }}</div><div class="text-xs text-slate-500">Min. {{ p.min_points }} pts</div></div></div>
        {% if ok %}<span class="px-2.5 py-1 rounded-full bg-emerald-100 text-emerald-700 text-[11px] font-bold shrink-0">Eligible</span>{% else %}<span class="text-xs text-slate-400 font-semibold shrink-0">{{ p.min_points - ep.total_points }} more</span>{% endif %}
      </div>
    {% endfor %}
  </div>
</div>
<div class="mt-6">
  <h3 class="text-sm font-extrabold text-slate-800 mb-2.5">My Activity History</h3>
  <div class="space-y-2">
    {% for h in history %}
      <div class="p-3 rounded-2xl bg-slate-50 border border-slate-100 flex items-center justify-between gap-2">
        <div class="flex items-center gap-3 min-w-0"><span class="text-xl shrink-0">{{ h.icon_emoji }}</span><div class="min-w-0"><div class="font-bold text-xs text-slate-800 truncate">{{ h.booth_name }}</div><div class="text-[11px] text-slate-400">{{ h.checkout_time }}</div></div></div>
        <span class="text-xs font-extrabold text-indigo-700 shrink-0">+{{ h.points_earned }} pt</span>
      </div>
    {% else %}
      <p class="text-xs text-slate-400 text-center py-4">No completed booth check-ins yet.</p>
    {% endfor %}
  </div>
</div>
{% endblock %}""",

    "p_prizes.html": r"""{% extends "p_layout.html" %}
{% block title %}Prize Collection - {{ event.name }}{% endblock %}
{% block mobile_header %}Prize Collection{% endblock %}
{% block mobile_content %}
<div class="text-center pt-2"><div class="text-6xl mb-3">🎁</div><h2 class="text-2xl font-extrabold text-slate-900">Collect Your Prize!</h2><p class="text-xs text-slate-500 mt-1">Show your QR code at the prize collection counter.</p></div>
<div class="mt-6 space-y-3">
  <h3 class="text-xs font-bold uppercase text-slate-400 text-center">Available Prizes</h3>
  {% for p in prizes %}
    {% set redeemed = p.id in redeemed_ids %}
    {% set eligible = ep.total_points >= p.min_points and p.stock > 0 and not redeemed %}
    <div class="p-4 rounded-2xl border flex items-center justify-between gap-2 {% if redeemed %}bg-slate-50 border-slate-200{% elif eligible %}bg-indigo-50 border-indigo-200{% else %}bg-white border-slate-100 opacity-75{% endif %}">
      <div class="flex items-center gap-3 min-w-0"><span class="text-3xl shrink-0">{{ p.icon_emoji }}</span><div class="min-w-0"><div class="font-extrabold text-sm text-slate-900 truncate">{{ p.name }}</div><div class="text-xs text-slate-500">{{ p.min_points }} pts &bull; Stock: {{ p.stock }}</div></div></div>
      {% if redeemed %}<span class="px-2.5 py-1 rounded-full bg-emerald-100 text-emerald-700 text-[11px] font-bold shrink-0">Collected ✓</span>{% elif eligible %}<span class="px-2.5 py-1 rounded-full bg-indigo-600 text-white text-[11px] font-bold shrink-0">Ready!</span>{% else %}<span class="text-xs text-slate-400 shrink-0">Locked</span>{% endif %}
    </div>
  {% endfor %}
</div>
<div class="mt-6"><button onclick="document.getElementById('qr-modal').classList.remove('hidden')" class="w-full py-3.5 rounded-full text-white font-bold shadow-lg" style="background: {{ event.primary_color }};">Show QR Code</button></div>
<div id="qr-modal" class="hidden fixed inset-0 bg-black/60 z-50 flex items-center justify-center p-4">
  <div class="bg-white rounded-3xl p-6 max-w-xs w-full text-center shadow-2xl">
    <h3 class="font-extrabold text-slate-900">{{ current_user.full_name }}</h3>
    <p class="text-xs font-mono text-slate-500 mb-4">{{ current_user.participant_code }}</p>
    <div id="prize-qr" class="inline-block p-3 border rounded-2xl"></div>
    <p class="text-xs text-slate-400 mt-3">Present this to the counter admin</p>
    <button onclick="document.getElementById('qr-modal').classList.add('hidden')" class="mt-4 w-full py-2.5 rounded-xl bg-slate-100 font-bold text-sm text-slate-700">Close</button>
  </div>
</div>
<script>renderSingleQR("prize-qr", {{ current_user.participant_code|tojson }}, 170);</script>
{% endblock %}""",

    "p_profile.html": r"""{% extends "p_layout.html" %}
{% block title %}Profile - {{ event.name }}{% endblock %}
{% block mobile_header %}My Profile{% endblock %}
{% block mobile_content %}
<div class="bg-slate-50 rounded-3xl p-5 border border-slate-100 text-center">
  <div class="w-16 h-16 mx-auto rounded-full text-white flex items-center justify-center text-2xl font-extrabold" style="background: {{ event.primary_color }};">{{ current_user.full_name[:1].upper() }}</div>
  <h2 class="font-extrabold text-lg text-slate-900 mt-3">{{ current_user.full_name }}</h2>
  <p class="text-xs text-slate-500 break-all">{{ current_user.email }}</p>
  <p class="text-xs font-mono font-bold text-indigo-700 mt-1">ID: {{ current_user.participant_code }}</p>
</div>
<div class="mt-5 space-y-2.5">
  <a href="{{ url_for('change_password') }}" class="block p-3.5 rounded-2xl bg-slate-50 hover:bg-slate-100 text-sm font-bold text-slate-700">🔐 Change Password</a>
  <a href="{{ url_for('logout') }}" class="block p-3.5 rounded-2xl bg-rose-50 hover:bg-rose-100 text-sm font-bold text-rose-600">🚪 Log Out</a>
</div>
<div class="mt-6">
  <h3 class="text-xs font-bold uppercase text-slate-400 mb-2">Switch Event</h3>
  <div class="space-y-2">
    {% for ev in all_events %}
      <a href="{{ url_for('participant_home', slug=ev.slug) }}" class="block p-3 rounded-xl border text-xs font-bold {% if ev.id == event.id %}border-indigo-300 bg-indigo-50 text-indigo-800{% else %}border-slate-100 bg-white text-slate-700{% endif %}">
        {{ ev.name }} <span class="font-normal text-slate-400">({{ ev.organizer }})</span>
      </a>
    {% endfor %}
  </div>
</div>
{% endblock %}""",
}

# Bind in-memory template loader BEFORE registering filters or handling requests
_loader = DictLoader(TEMPLATES)
app.jinja_loader = _loader
app.jinja_env.loader = _loader
app.jinja_env.filters["dict"] = lambda row: dict(row)
app.jinja_env.filters["fromjson"] = parse_gallery

# Initialize SQLite database automatically on WSGI import
init_db()

# WSGI alias
application = app

if __name__ == "__main__":
    print("=" * 60)
    print("MBM Event Management System running at http://127.0.0.1:5000")
    print("Master Admin : master@mbm.my / Master@123")
    print("Event Admin  : admin@mbm.my  / Admin@123")
    print("Participant  : dewi@example.com / User@123")
    print("=" * 60)
    app.run(debug=True, host="0.0.0.0", port=5000)