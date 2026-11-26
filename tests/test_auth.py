import re
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlparse

from app import app, init_db
from werkzeug.security import check_password_hash


class AuthenticationTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.original_config = {
            key: app.config[key]
            for key in (
                "DATABASE",
                "DATABASE_URL",
                "DATABASE_BACKEND",
                "TESTING",
                "DEBUG",
                "IS_PRODUCTION",
                "WTF_CSRF_ENABLED",
                "MAIL_SERVER",
                "MAIL_DEFAULT_SENDER",
                "PUBLIC_BASE_URL",
            )
        }
        app.config["DATABASE"] = Path(self.temp_dir.name) / "auth-test.sqlite3"
        app.config["DATABASE_URL"] = None
        app.config["DATABASE_BACKEND"] = "sqlite"
        app.config["TESTING"] = True
        app.config["DEBUG"] = False
        app.config["IS_PRODUCTION"] = False
        app.config["WTF_CSRF_ENABLED"] = True
        app.config["MAIL_SERVER"] = "smtp.example.com"
        app.config["MAIL_DEFAULT_SENDER"] = "TaskFlow <no-reply@example.com>"
        app.config["PUBLIC_BASE_URL"] = "https://taskflow.example"
        with app.app_context():
            init_db()
        self.client = app.test_client()

    def tearDown(self):
        for key, value in self.original_config.items():
            app.config[key] = value
        self.temp_dir.cleanup()

    def csrf_token(self, client, page_url):
        response = client.get(page_url)
        self.assertEqual(response.status_code, 200)
        match = re.search(
            r'name="csrf_token"[^>]*value="([^"]+)"',
            response.get_data(as_text=True),
        )
        self.assertIsNotNone(match, f"No CSRF token found on {page_url}")
        return match.group(1)

    def post_form(self, client, endpoint, data, form_url=None, **kwargs):
        payload = dict(data)
        payload["csrf_token"] = self.csrf_token(client, form_url or endpoint)
        return client.post(endpoint, data=payload, **kwargs)

    def register(self, client, email="abhinav@example.com", full_name="Abhinav Sunil"):
        return self.post_form(
            client,
            "/register",
            {
                "full_name": full_name,
                "email": email,
                "password": "secure-pass-123",
                "confirm_password": "secure-pass-123",
            },
        )

    def get_user(self, email):
        connection = sqlite3.connect(app.config["DATABASE"])
        try:
            return connection.execute(
                "SELECT id, full_name, email, password_hash FROM users WHERE email = ?",
                (email.lower(),),
            ).fetchone()
        finally:
            connection.close()

    def test_registration_login_remember_me_and_profile(self):
        self.assertEqual(self.client.get("/").status_code, 302)
        response = self.register(self.client, "Abhinav@Example.com")
        self.assertEqual(response.status_code, 302)

        user = self.get_user("abhinav@example.com")
        self.assertEqual(user[1:3], ("Abhinav Sunil", "abhinav@example.com"))
        self.assertNotEqual(user[3], "secure-pass-123")
        self.assertTrue(check_password_hash(user[3], "secure-pass-123"))
        with self.client.session_transaction() as session:
            self.assertEqual(session["user_id"], user[0])
            self.assertFalse(session.get("_permanent", False))

        duplicate_client = app.test_client()
        duplicate = self.post_form(
            duplicate_client,
            "/register",
            {
                "full_name": "Another Person",
                "email": "ABHINAV@example.com",
                "password": "secure-pass-123",
                "confirm_password": "secure-pass-123",
            },
        )
        self.assertEqual(duplicate.status_code, 200)
        self.assertIn(b"already exists", duplicate.data)

        logout = self.post_form(self.client, "/logout", {}, form_url="/")
        self.assertEqual(logout.status_code, 302)
        self.assertEqual(self.client.get("/").status_code, 302)

        invalid_login = self.post_form(
            self.client,
            "/login",
            {"email": "abhinav@example.com", "password": "incorrect"},
        )
        self.assertEqual(invalid_login.status_code, 200)
        self.assertIn(b"Email or password is incorrect", invalid_login.data)

        login = self.post_form(
            self.client,
            "/login",
            {
                "email": "ABHINAV@example.com",
                "password": "secure-pass-123",
                "remember": "1",
            },
        )
        self.assertEqual(login.status_code, 302)
        with self.client.session_transaction() as session:
            self.assertTrue(session["_permanent"])

        profile = self.client.get("/profile")
        self.assertIn(b"abhinav@example.com", profile.data)
        self.assertIn(b">AS<", profile.data)
        updated = self.post_form(
            self.client,
            "/profile",
            {"full_name": "Abhinav S.", "email": "abhinav.s@example.com"},
        )
        self.assertEqual(updated.status_code, 302)
        self.assertIn(b"Abhinav S.", self.client.get("/profile").data)
        self.assertIsNotNone(self.get_user("abhinav.s@example.com"))

    def test_legacy_task_claim_requires_operator_and_user_isolation(self):
        connection = sqlite3.connect(app.config["DATABASE"])
        try:
            connection.execute(
                "INSERT INTO tasks (title) VALUES ('Existing personal task')"
            )
            connection.commit()
        finally:
            connection.close()

        alice = app.test_client()
        self.assertEqual(self.register(alice).status_code, 302)
        self.assertNotIn(b"Existing personal task", alice.get("/").data)
        connection = sqlite3.connect(app.config["DATABASE"])
        try:
            unowned = connection.execute(
                "SELECT user_id FROM tasks WHERE title = 'Existing personal task'"
            ).fetchone()
        finally:
            connection.close()
        self.assertIsNone(unowned[0])

        claim = app.test_cli_runner().invoke(
            args=["claim-legacy-tasks", "abhinav@example.com"]
        )
        self.assertIsNone(claim.exception)
        self.assertIn("Assigned 1 legacy tasks", claim.output)
        self.assertIn(b"Existing personal task", alice.get("/").data)

        alice_add = self.post_form(
            alice,
            "/",
            {
                "title": "Alice private task",
                "description": "",
                "due_at": "",
                "priority": "Medium",
                "category": "Personal",
            },
        )
        self.assertEqual(alice_add.status_code, 302)
        alice_task = self.get_task_id("Alice private task")

        bob = app.test_client()
        self.assertEqual(
            self.register(bob, "bob@example.com", "Bob Example").status_code, 302
        )
        bob_page = bob.get("/")
        self.assertNotIn(b"Existing personal task", bob_page.data)
        self.assertNotIn(b"Alice private task", bob_page.data)
        self.assertEqual(bob.get(f"/tasks/{alice_task}/edit").status_code, 404)

        self.post_form(
            bob,
            f"/tasks/{alice_task}/delete",
            {},
            form_url="/",
        )
        self.post_form(
            bob,
            f"/tasks/{alice_task}/toggle",
            {},
            form_url="/",
        )
        connection = sqlite3.connect(app.config["DATABASE"])
        try:
            task = connection.execute(
                "SELECT completed, user_id FROM tasks WHERE id = ?", (alice_task,)
            ).fetchone()
        finally:
            connection.close()
        self.assertEqual(task[0], 0)
        self.assertEqual(task[1], self.get_user("abhinav@example.com")[0])

        export = bob.get("/tasks/export")
        self.assertEqual(export.get_json(), [])

    def test_password_reset_is_expiring_and_one_time(self):
        self.assertEqual(self.register(self.client).status_code, 302)
        with patch("app.send_password_reset_email") as send_email:
            response = self.post_form(
                self.client,
                "/forgot-password",
                {"email": "abhinav@example.com"},
                follow_redirects=True,
            )
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"If an account exists", response.data)
        send_email.assert_called_once()

        reset_url = send_email.call_args.args[1]
        reset_path = urlparse(reset_url).path
        connection = sqlite3.connect(app.config["DATABASE"])
        try:
            connection.execute(
                "UPDATE password_reset_tokens SET expires_at = 0"
            )
            connection.commit()
        finally:
            connection.close()
        self.assertEqual(self.client.get(reset_path).status_code, 302)

        with patch("app.send_password_reset_email") as send_email:
            self.post_form(
                self.client,
                "/forgot-password",
                {"email": "abhinav@example.com"},
            )
        reset_path = urlparse(send_email.call_args.args[1]).path
        reset = self.post_form(
            self.client,
            reset_path,
            {
                "password": "new-secure-pass-456",
                "confirm_password": "new-secure-pass-456",
            },
            form_url=reset_path,
        )
        self.assertEqual(reset.status_code, 302)
        self.assertTrue(check_password_hash(
            self.get_user("abhinav@example.com")[3], "new-secure-pass-456"
        ))
        self.assertEqual(self.client.get(reset_path).status_code, 302)

    def test_password_reset_uses_configured_origin_not_request_host(self):
        self.assertEqual(self.register(self.client).status_code, 302)
        app.config["WTF_CSRF_ENABLED"] = False
        with patch("app.send_password_reset_email") as send_email:
            response = self.client.post(
                "/forgot-password",
                data={"email": "abhinav@example.com"},
                headers={"Host": "attacker.example"},
            )
        self.assertEqual(response.status_code, 302)
        reset_url = send_email.call_args.args[1]
        self.assertEqual(urlparse(reset_url).netloc, "taskflow.example")

    def test_production_password_reset_requires_configured_origin(self):
        self.assertEqual(self.register(self.client).status_code, 302)
        app.config["IS_PRODUCTION"] = True
        app.config["PUBLIC_BASE_URL"] = ""
        app.config["WTF_CSRF_ENABLED"] = False
        with patch("app.send_password_reset_email") as send_email:
            response = self.client.post(
                "/forgot-password",
                data={"email": "abhinav@example.com"},
                headers={"Host": "attacker.example"},
            )
        self.assertEqual(response.status_code, 200)
        send_email.assert_not_called()
        connection = sqlite3.connect(app.config["DATABASE"])
        try:
            token_count = connection.execute(
                "SELECT COUNT(*) FROM password_reset_tokens"
            ).fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(token_count, 0)

    def test_csrf_protection_and_invalid_registration(self):
        anonymous = app.test_client()
        response = anonymous.post(
            "/login", data={"email": "user@example.com", "password": "anything"}
        )
        self.assertEqual(response.status_code, 400)

        mismatch = self.post_form(
            self.client,
            "/register",
            {
                "full_name": "Example User",
                "email": "new@example.com",
                "password": "secure-pass-123",
                "confirm_password": "different-pass-123",
            },
        )
        self.assertEqual(mismatch.status_code, 200)
        self.assertIn(b"passwords do not match", mismatch.data)

    def get_task_id(self, title):
        connection = sqlite3.connect(app.config["DATABASE"])
        try:
            return connection.execute(
                "SELECT id FROM tasks WHERE title = ?", (title,)
            ).fetchone()[0]
        finally:
            connection.close()


if __name__ == "__main__":
    unittest.main()
