import hashlib
import json
import os
import re
import secrets
import smtplib
import sqlite3
import ssl
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from functools import wraps
from pathlib import Path
from urllib.parse import urlsplit

import click
import psycopg
from psycopg.rows import dict_row
from flask import (
    Flask,
    Response,
    abort,
    flash,
    g,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from flask_wtf.csrf import CSRFProtect
from itsdangerous import BadData, URLSafeTimedSerializer
from werkzeug.security import check_password_hash, generate_password_hash


PRIORITIES = ("High", "Medium", "Low")
DEFAULT_CATEGORY = "General"

app = Flask(__name__)

IS_PRODUCTION = (
    os.environ.get("RENDER", "").lower() in {"1", "true", "yes"}
    or os.environ.get("APP_ENV", "").lower() == "production"
    or os.environ.get("FLASK_ENV", "").lower() == "production"
)


def load_secret_key():
    configured_key = os.environ.get("SECRET_KEY")
    if configured_key:
        return configured_key

    if IS_PRODUCTION:
        raise RuntimeError("SECRET_KEY must be configured in production.")

    secret_file = Path(app.instance_path) / "taskflow.secret"
    secret_file.parent.mkdir(parents=True, exist_ok=True)
    try:
        with secret_file.open("x", encoding="utf-8") as file:
            file.write(secrets.token_urlsafe(48))
    except FileExistsError:
        pass

    secret_key = secret_file.read_text(encoding="utf-8").strip()
    if not secret_key:
        raise RuntimeError("The Flask secret key file is empty.")
    return secret_key


app.config["SECRET_KEY"] = load_secret_key()
app.config["IS_PRODUCTION"] = IS_PRODUCTION
app.config["DATABASE_URL"] = os.environ.get("DATABASE_URL")
app.config["DATABASE_BACKEND"] = (
    "postgresql" if app.config["DATABASE_URL"] else "sqlite"
)
if IS_PRODUCTION and app.config["DATABASE_BACKEND"] != "postgresql":
    raise RuntimeError("DATABASE_URL must be configured for production.")
database_path = os.environ.get("DATABASE_PATH")
app.config["DATABASE"] = (
    Path(database_path) if database_path else Path(app.instance_path) / "todos.sqlite3"
)
app.config["DEBUG"] = (
    not IS_PRODUCTION and os.environ.get("FLASK_DEBUG", "").lower() in {"1", "true"}
)
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = (
    True
    if IS_PRODUCTION
    else os.environ.get("SESSION_COOKIE_SECURE", "0").lower()
    in {"1", "true", "yes"}
)
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=30)
app.config["MAIL_SERVER"] = os.environ.get("MAIL_SERVER")
app.config["MAIL_PORT"] = int(os.environ.get("MAIL_PORT", "587"))
app.config["MAIL_USERNAME"] = os.environ.get("MAIL_USERNAME")
app.config["MAIL_PASSWORD"] = os.environ.get("MAIL_PASSWORD")
app.config["MAIL_DEFAULT_SENDER"] = os.environ.get("MAIL_DEFAULT_SENDER")
app.config["PUBLIC_BASE_URL"] = os.environ.get("PUBLIC_BASE_URL")
if app.config["PUBLIC_BASE_URL"]:
    app.config["PUBLIC_BASE_URL"] = app.config["PUBLIC_BASE_URL"].rstrip("/")
    public_url_parts = urlsplit(app.config["PUBLIC_BASE_URL"])
    if (
        not public_url_parts.hostname
        or public_url_parts.username
        or public_url_parts.password
        or public_url_parts.query
        or public_url_parts.fragment
        or public_url_parts.scheme not in {"http", "https"}
        or (IS_PRODUCTION and public_url_parts.scheme != "https")
    ):
        raise RuntimeError("PUBLIC_BASE_URL must be a valid canonical HTTPS URL.")
elif IS_PRODUCTION:
    raise RuntimeError("PUBLIC_BASE_URL must be configured in production.")
app.config["MAIL_USE_TLS"] = os.environ.get("MAIL_USE_TLS", "1").lower() in {
    "1",
    "true",
    "yes",
}

csrf = CSRFProtect(app)


def prepare_postgres_query(query, parameters):
    if isinstance(parameters, dict):
        query = re.sub(r":([A-Za-z_][A-Za-z0-9_]*)", r"%(\1)s", query)
    else:
        query = query.replace("?", "%s")
    return re.sub(r"\bLIKE\b", "ILIKE", query, flags=re.IGNORECASE)


class PostgreSQLConnection:
    def __init__(self, connection):
        self.connection = connection

    def execute(self, query, parameters=()):
        query = prepare_postgres_query(query, parameters)
        return self.connection.execute(query, parameters)

    def __getattr__(self, name):
        return getattr(self.connection, name)


def get_db():
    if "db" not in g:
        if app.config["DATABASE_BACKEND"] == "postgresql":
            connection = psycopg.connect(
                app.config["DATABASE_URL"],
                row_factory=dict_row,
                connect_timeout=10,
            )
            g.db = PostgreSQLConnection(connection)
        else:
            app.config["DATABASE"].parent.mkdir(parents=True, exist_ok=True)
            g.db = sqlite3.connect(app.config["DATABASE"])
            g.db.row_factory = sqlite3.Row
            g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


@app.teardown_appcontext
def close_db(_error=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def begin_write_transaction(db):
    statement = (
        "BEGIN IMMEDIATE"
        if app.config["DATABASE_BACKEND"] == "sqlite"
        else "BEGIN"
    )
    db.execute(statement)


def init_db():
    db = get_db()
    if app.config["DATABASE_BACKEND"] == "postgresql":
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id BIGSERIAL PRIMARY KEY,
                full_name TEXT NOT NULL,
                email TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS tasks (
                id BIGSERIAL PRIMARY KEY,
                title TEXT NOT NULL,
                completed INTEGER NOT NULL DEFAULT 0,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                due_at TEXT,
                description TEXT NOT NULL DEFAULT '',
                priority TEXT NOT NULL DEFAULT 'Medium',
                category TEXT NOT NULL DEFAULT 'General',
                user_id BIGINT REFERENCES users(id) ON DELETE CASCADE
            )
            """
        )
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS password_reset_tokens (
                token_hash TEXT PRIMARY KEY,
                user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                expires_at BIGINT NOT NULL,
                used_at BIGINT
            )
            """
        )
        columns = {
            row["column_name"]
            for row in db.execute(
                """
                SELECT column_name
                FROM information_schema.columns
                WHERE table_schema = current_schema() AND table_name = 'tasks'
                """
            ).fetchall()
        }
        migrations = {
            "due_at": "TEXT",
            "description": "TEXT NOT NULL DEFAULT ''",
            "priority": "TEXT NOT NULL DEFAULT 'Medium'",
            "category": "TEXT NOT NULL DEFAULT 'General'",
            "user_id": "BIGINT REFERENCES users(id) ON DELETE CASCADE",
        }
        db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email_lower "
            "ON users (LOWER(email))"
        )
    else:
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                full_name TEXT NOT NULL,
                email TEXT NOT NULL COLLATE NOCASE UNIQUE,
                password_hash TEXT NOT NULL,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                completed INTEGER NOT NULL DEFAULT 0,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                due_at TEXT,
                description TEXT NOT NULL DEFAULT '',
                priority TEXT NOT NULL DEFAULT 'Medium',
                category TEXT NOT NULL DEFAULT 'General',
                user_id INTEGER REFERENCES users(id) ON DELETE CASCADE
            )
            """
        )
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS password_reset_tokens (
                token_hash TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                expires_at INTEGER NOT NULL,
                used_at INTEGER
            )
            """
        )
        columns = {row["name"] for row in db.execute("PRAGMA table_info(tasks)")}
        migrations = {
            "due_at": "TEXT",
            "description": "TEXT NOT NULL DEFAULT ''",
            "priority": "TEXT NOT NULL DEFAULT 'Medium'",
            "category": "TEXT NOT NULL DEFAULT 'General'",
            "user_id": "INTEGER REFERENCES users(id) ON DELETE CASCADE",
        }
    for column, definition in migrations.items():
        if column not in columns:
            db.execute(f"ALTER TABLE tasks ADD COLUMN {column} {definition}")
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_tasks_user_due ON tasks(user_id, due_at)"
    )
    db.commit()


@app.before_request
def load_logged_in_user():
    user_id = session.get("user_id")
    g.user = None
    if user_id is not None:
        g.user = get_db().execute(
            "SELECT id, full_name, email FROM users WHERE id = ?", (user_id,)
        ).fetchone()
        if g.user is None:
            session.clear()


@app.context_processor
def inject_user_profile():
    user = getattr(g, "user", None)
    initials = ""
    if user:
        name_parts = user["full_name"].split()
        if name_parts:
            initials = name_parts[0][0]
            if len(name_parts) > 1:
                initials += name_parts[-1][0]
        else:
            initials = "?"
    return {"current_user": user, "user_initials": initials.upper()}


def login_required(view):
    @wraps(view)
    def wrapped_view(*args, **kwargs):
        if g.user is None:
            return redirect(url_for("login"))
        return view(*args, **kwargs)

    return wrapped_view


def normalize_email(value):
    return value.strip().lower()


def is_valid_email(value):
    return (
        len(value) <= 254
        and re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", value) is not None
    )


def validate_password(password, confirmation):
    if len(password) < 8:
        return "Use a password with at least 8 characters."
    if len(password) > 128:
        return "Passwords must be 128 characters or fewer."
    if password != confirmation:
        return "The passwords do not match."
    return None


def reset_serializer():
    return URLSafeTimedSerializer(
        app.config["SECRET_KEY"], salt="taskflow-password-reset"
    )


def password_reset_base_url():
    if app.config["PUBLIC_BASE_URL"]:
        return app.config["PUBLIC_BASE_URL"]
    if app.config.get("IS_PRODUCTION"):
        return None
    return request.url_root.rstrip("/")


def send_password_reset_email(email, reset_url):
    mail_server = app.config["MAIL_SERVER"]
    if not mail_server:
        if app.debug:
            app.logger.warning("Password reset link (local development): %s", reset_url)
            return
        raise RuntimeError("MAIL_SERVER is not configured.")

    sender = app.config["MAIL_DEFAULT_SENDER"] or app.config["MAIL_USERNAME"]
    if not sender:
        raise RuntimeError("MAIL_DEFAULT_SENDER or MAIL_USERNAME must be configured.")

    message = EmailMessage()
    message["Subject"] = "Reset your TaskFlow password"
    message["From"] = sender
    message["To"] = email
    message.set_content(
        "Use this one-time link to reset your TaskFlow password. "
        "It expires in one hour:\n\n"
        f"{reset_url}\n"
    )

    with smtplib.SMTP(mail_server, app.config["MAIL_PORT"], timeout=10) as smtp:
        if app.config["MAIL_USE_TLS"]:
            smtp.starttls(context=ssl.create_default_context())
        if app.config["MAIL_USERNAME"]:
            smtp.login(app.config["MAIL_USERNAME"], app.config["MAIL_PASSWORD"] or "")
        smtp.send_message(message)


def parse_task_form(form):
    title = form.get("title", "").strip()
    description = form.get("description", "").strip()
    due_at = form.get("due_at", "").strip()
    priority = form.get("priority", "Medium").strip()
    category = form.get("category", "").strip() or DEFAULT_CATEGORY

    if not title:
        return None, "Please enter a task title."
    if len(title) > 200:
        return None, "Task titles must be 200 characters or fewer."
    if len(description) > 2000:
        return None, "Descriptions must be 2,000 characters or fewer."
    if len(category) > 60:
        return None, "Categories must be 60 characters or fewer."
    if priority not in PRIORITIES:
        return None, "Choose High, Medium, or Low priority."
    if due_at:
        try:
            datetime.strptime(due_at, "%Y-%m-%dT%H:%M")
        except ValueError:
            return None, "Please enter a valid due date and time."

    return {
        "title": title,
        "description": description,
        "due_at": due_at or None,
        "priority": priority,
        "category": category,
    }, None


def get_task(task_id):
    task = get_db().execute(
        """
        SELECT id, title, description, due_at, priority, category, completed, created_at
        FROM tasks
        WHERE id = ? AND user_id = ?
        """,
        (task_id, g.user["id"]),
    ).fetchone()
    if task is None:
        abort(404)
    return task


@app.cli.command("claim-legacy-tasks")
@click.argument("email")
def claim_legacy_tasks(email):
    """Assign unowned legacy tasks to an existing account (operator-only)."""
    email = normalize_email(email)
    if not is_valid_email(email):
        raise click.ClickException("Provide a valid email address.")

    db = get_db()
    begin_write_transaction(db)
    user = db.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone()
    if user is None:
        db.rollback()
        raise click.ClickException("No account exists for that email address.")

    result = db.execute(
        "UPDATE tasks SET user_id = ? WHERE user_id IS NULL", (user["id"],)
    )
    db.commit()
    click.echo(f"Assigned {result.rowcount} legacy tasks to {email}.")


@app.route("/", methods=["GET", "POST"])
@login_required
def index():
    db = get_db()
    if request.method == "POST":
        task, error = parse_task_form(request.form)
        if error:
            flash(error, "error")
        else:
            db.execute(
                """
                INSERT INTO tasks
                    (title, description, due_at, priority, category, user_id)
                VALUES
                    (:title, :description, :due_at, :priority, :category, :user_id)
                """,
                {**task, "user_id": g.user["id"]},
            )
            db.commit()
            flash("Task added.", "success")
        return redirect(url_for("index"))

    now = datetime.now().strftime("%Y-%m-%dT%H:%M")
    upcoming_limit = (datetime.now() + timedelta(days=7)).strftime("%Y-%m-%dT%H:%M")
    stats = db.execute(
        """
        SELECT
            COUNT(*) AS total,
            COALESCE(SUM(CASE WHEN completed = 1 THEN 1 ELSE 0 END), 0) AS completed,
            COALESCE(SUM(CASE WHEN completed = 0 THEN 1 ELSE 0 END), 0) AS pending,
            COALESCE(SUM(CASE
                WHEN completed = 0 AND due_at IS NOT NULL AND due_at <= ? THEN 1
                ELSE 0
            END), 0)
                AS overdue
        FROM tasks
        WHERE user_id = ?
        """,
        (now, g.user["id"]),
    ).fetchone()
    completion = round(stats["completed"] / stats["total"] * 100) if stats["total"] else 0

    search = request.args.get("q", "").strip()
    status = request.args.get("status", "all")
    priority_filter = request.args.get("priority", "all")
    sort = request.args.get("sort", "due_asc")

    where = ["user_id = ?"]
    parameters = [g.user["id"]]
    if search:
        where.append("title LIKE ?")
        parameters.append(f"%{search}%")
    if status == "pending":
        where.append("completed = 0")
    elif status == "completed":
        where.append("completed = 1")
    else:
        status = "all"
    if priority_filter in PRIORITIES:
        where.append("priority = ?")
        parameters.append(priority_filter)
    else:
        priority_filter = "all"

    sort_options = {
        "due_asc": "due_at IS NULL, due_at ASC, id DESC",
        "due_desc": "due_at IS NULL, due_at DESC, id DESC",
    }
    if sort not in sort_options:
        sort = "due_asc"
    query = """
        SELECT id, title, description, due_at, priority, category, completed, created_at
        FROM tasks
    """
    if where:
        query += " WHERE " + " AND ".join(where)
    query += " ORDER BY completed, " + sort_options[sort]
    tasks = db.execute(query, parameters).fetchall()
    overdue_ids = {
        task["id"]
        for task in tasks
        if not task["completed"] and task["due_at"] and task["due_at"] <= now
    }
    upcoming = db.execute(
        """
        SELECT id, title, due_at, priority
        FROM tasks
        WHERE user_id = ? AND completed = 0 AND due_at > ? AND due_at <= ?
        ORDER BY due_at ASC
        LIMIT 5
        """,
        (g.user["id"], now, upcoming_limit),
    ).fetchall()

    return render_template(
        "index.html",
        tasks=tasks,
        stats=stats,
        completion=completion,
        overdue_ids=overdue_ids,
        upcoming=upcoming,
        search=search,
        status=status,
        priority_filter=priority_filter,
        sort=sort,
        priorities=PRIORITIES,
    )


@app.get("/tasks/export")
@login_required
def export_tasks():
    tasks = get_db().execute(
        """
        SELECT id, title, description, due_at, priority, category, completed, created_at
        FROM tasks
        WHERE user_id = ?
        ORDER BY id
        """,
        (g.user["id"],),
    ).fetchall()
    response = Response(
        json.dumps([dict(task) for task in tasks], indent=2, default=str),
        mimetype="application/json",
    )
    response.headers["Content-Disposition"] = 'attachment; filename="tasks.json"'
    return response


@app.post("/tasks/<int:task_id>/toggle")
@login_required
def toggle_task(task_id):
    db = get_db()
    result = db.execute(
        "UPDATE tasks SET completed = 1 - completed WHERE id = ? AND user_id = ?",
        (task_id, g.user["id"]),
    )
    db.commit()
    if result.rowcount == 0:
        flash("That task could not be found.", "error")
    return redirect(url_for("index"))


@app.route("/tasks/<int:task_id>/edit", methods=["GET", "POST"])
@login_required
def edit_task(task_id):
    task = get_task(task_id)
    if request.method == "POST":
        updates, error = parse_task_form(request.form)
        if error:
            flash(error, "error")
        else:
            db = get_db()
            db.execute(
                """
                UPDATE tasks
                SET title = :title, description = :description, due_at = :due_at,
                    priority = :priority, category = :category
                WHERE id = :id AND user_id = :user_id
                """,
                {**updates, "id": task_id, "user_id": g.user["id"]},
            )
            db.commit()
            flash("Task updated.", "success")
            return redirect(url_for("index"))
        task = {**dict(task), **request.form}
    return render_template(
        "edit_task.html",
        task=task,
        priorities=PRIORITIES,
        active_nav="edit",
    )


@app.post("/tasks/<int:task_id>/delete")
@login_required
def delete_task(task_id):
    db = get_db()
    result = db.execute(
        "DELETE FROM tasks WHERE id = ? AND user_id = ?",
        (task_id, g.user["id"]),
    )
    db.commit()
    if result.rowcount == 0:
        flash("That task could not be found.", "error")
    else:
        flash("Task deleted.", "success")
    return redirect(url_for("index"))


@app.route("/register", methods=["GET", "POST"])
def register():
    if g.user is not None:
        return redirect(url_for("index"))

    full_name = ""
    email = ""
    if request.method == "POST":
        full_name = request.form.get("full_name", "").strip()
        email = normalize_email(request.form.get("email", ""))
        password = request.form.get("password", "")
        confirmation = request.form.get("confirm_password", "")

        error = None
        if not full_name or len(full_name) > 120:
            error = "Enter your full name (up to 120 characters)."
        elif not is_valid_email(email):
            error = "Enter a valid email address."
        else:
            error = validate_password(password, confirmation)

        if error:
            flash(error, "error")
        else:
            db = get_db()
            try:
                begin_write_transaction(db)
                insert_user = """
                    INSERT INTO users (full_name, email, password_hash)
                    VALUES (?, ?, ?)
                """
                if app.config["DATABASE_BACKEND"] == "postgresql":
                    cursor = db.execute(
                        insert_user + " RETURNING id",
                        (full_name, email, generate_password_hash(password)),
                    )
                    user_id = cursor.fetchone()["id"]
                else:
                    cursor = db.execute(
                        insert_user,
                        (full_name, email, generate_password_hash(password)),
                    )
                    user_id = cursor.lastrowid
                db.commit()
            except (sqlite3.IntegrityError, psycopg.IntegrityError):
                db.rollback()
                flash("An account with that email already exists.", "error")
                return render_template(
                    "register.html", full_name=full_name, email=email
                )

            session.clear()
            session["user_id"] = user_id
            session.permanent = False
            flash("Your TaskFlow account is ready.", "success")
            return redirect(url_for("index"))

    return render_template("register.html", full_name=full_name, email=email)


@app.route("/login", methods=["GET", "POST"])
def login():
    if g.user is not None:
        return redirect(url_for("index"))

    email = ""
    if request.method == "POST":
        email = normalize_email(request.form.get("email", ""))
        password = request.form.get("password", "")
        user = None
        if is_valid_email(email) and 0 < len(password) <= 128:
            user = get_db().execute(
                "SELECT id, password_hash FROM users WHERE email = ?", (email,)
            ).fetchone()

        if user is None or not check_password_hash(user["password_hash"], password):
            flash("Email or password is incorrect.", "error")
        else:
            session.clear()
            session["user_id"] = user["id"]
            session.permanent = request.form.get("remember") == "1"
            return redirect(url_for("index"))

    return render_template("login.html", email=email)


@app.post("/logout")
@login_required
def logout():
    session.clear()
    flash("You have been signed out.", "success")
    return redirect(url_for("login"))


@app.route("/profile", methods=["GET", "POST"])
@login_required
def profile():
    full_name = g.user["full_name"]
    email = g.user["email"]
    if request.method == "POST":
        full_name = request.form.get("full_name", "").strip()
        email = normalize_email(request.form.get("email", ""))
        error = None
        if not full_name or len(full_name) > 120:
            error = "Enter your full name (up to 120 characters)."
        elif not is_valid_email(email):
            error = "Enter a valid email address."

        if error:
            flash(error, "error")
        else:
            db = get_db()
            try:
                db.execute(
                    "UPDATE users SET full_name = ?, email = ? WHERE id = ?",
                    (full_name, email, g.user["id"]),
                )
                db.commit()
            except (sqlite3.IntegrityError, psycopg.IntegrityError):
                db.rollback()
                flash("That email address is already in use.", "error")
            else:
                flash("Your profile has been updated.", "success")
                return redirect(url_for("profile"))

    return render_template("profile.html", full_name=full_name, email=email)


@app.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    if request.method == "POST":
        email = normalize_email(request.form.get("email", ""))
        if not is_valid_email(email):
            flash("Enter a valid email address.", "error")
            return render_template("forgot_password.html", email=email)

        public_base_url = password_reset_base_url()
        if public_base_url is None:
            app.logger.error(
                "Password reset is unavailable; configure PUBLIC_BASE_URL."
            )
            flash(
                "Password reset email is not configured. Please contact the administrator.",
                "error",
            )
            return render_template("forgot_password.html", email=email)

        sender = app.config["MAIL_DEFAULT_SENDER"] or app.config["MAIL_USERNAME"]
        if not app.debug and (not app.config["MAIL_SERVER"] or not sender):
            app.logger.error(
                "Password reset delivery is unavailable; configure the SMTP settings."
            )
            flash(
                "Password reset email is not configured. Please contact the administrator.",
                "error",
            )
            return render_template("forgot_password.html", email=email)

        db = get_db()
        user = db.execute(
            "SELECT id FROM users WHERE email = ?", (email,)
        ).fetchone()
        if user is not None:
            now = int(datetime.now(timezone.utc).timestamp())
            token = reset_serializer().dumps(
                {"user_id": user["id"], "nonce": secrets.token_urlsafe(16)}
            )
            token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
            db.execute(
                """
                UPDATE password_reset_tokens
                SET used_at = ?
                WHERE user_id = ? AND used_at IS NULL
                """,
                (now, user["id"]),
            )
            db.execute(
                """
                INSERT INTO password_reset_tokens (token_hash, user_id, expires_at)
                VALUES (?, ?, ?)
                """,
                (token_hash, user["id"], now + 3600),
            )
            db.commit()
            reset_url = (
                f"{public_base_url}{url_for('reset_password', token=token)}"
            )
            try:
                send_password_reset_email(email, reset_url)
            except (OSError, RuntimeError, smtplib.SMTPException):
                app.logger.exception("Unable to deliver a TaskFlow password reset email.")
                db.execute(
                    "UPDATE password_reset_tokens SET used_at = ? WHERE token_hash = ?",
                    (now, token_hash),
                )
                db.commit()

        flash(
            "If an account exists for that email, a password reset link will be sent.",
            "success",
        )
        return redirect(url_for("login"))

    return render_template("forgot_password.html", email="")


@app.route("/reset-password/<token>", methods=["GET", "POST"])
def reset_password(token):
    try:
        payload = reset_serializer().loads(token, max_age=3600)
    except BadData:
        flash("That password reset link is invalid or has expired.", "error")
        return redirect(url_for("forgot_password"))

    if not isinstance(payload, dict) or type(payload.get("user_id")) is not int:
        flash("That password reset link is invalid or has expired.", "error")
        return redirect(url_for("forgot_password"))

    user_id = payload["user_id"]
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    now = int(datetime.now(timezone.utc).timestamp())
    db = get_db()
    reset_record = db.execute(
        """
        SELECT token_hash
        FROM password_reset_tokens
        WHERE token_hash = ? AND user_id = ? AND used_at IS NULL AND expires_at > ?
        """,
        (token_hash, user_id, now),
    ).fetchone()
    if reset_record is None:
        flash("That password reset link is invalid or has expired.", "error")
        return redirect(url_for("forgot_password"))

    if request.method == "POST":
        password = request.form.get("password", "")
        confirmation = request.form.get("confirm_password", "")
        error = validate_password(password, confirmation)
        if error:
            flash(error, "error")
            return render_template("reset_password.html", token=token)

        consumed = db.execute(
            """
            UPDATE password_reset_tokens
            SET used_at = ?
            WHERE token_hash = ? AND user_id = ? AND used_at IS NULL AND expires_at > ?
            """,
            (now, token_hash, user_id, now),
        )
        if consumed.rowcount == 0:
            db.rollback()
            flash("That password reset link has already been used.", "error")
            return redirect(url_for("forgot_password"))

        db.execute(
            "UPDATE users SET password_hash = ? WHERE id = ?",
            (generate_password_hash(password), user_id),
        )
        db.execute(
            """
            UPDATE password_reset_tokens
            SET used_at = ?
            WHERE user_id = ? AND used_at IS NULL
            """,
            (now, user_id),
        )
        db.commit()
        flash("Your password has been reset. You can now sign in.", "success")
        return redirect(url_for("login"))

    return render_template("reset_password.html", token=token)


with app.app_context():
    init_db()


if __name__ == "__main__":
    app.run(debug=app.config["DEBUG"])
