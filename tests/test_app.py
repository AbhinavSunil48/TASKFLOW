import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from app import app, init_db
from werkzeug.security import generate_password_hash


class TaskManagerTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.original_database_config = {
            key: app.config[key]
            for key in ("DATABASE", "DATABASE_URL", "DATABASE_BACKEND")
        }
        self.original_csrf = app.config["WTF_CSRF_ENABLED"]
        app.config["DATABASE"] = Path(self.temp_dir.name) / "test.sqlite3"
        app.config["DATABASE_URL"] = None
        app.config["DATABASE_BACKEND"] = "sqlite"
        app.config["WTF_CSRF_ENABLED"] = False
        with app.app_context():
            init_db()
        connection = sqlite3.connect(app.config["DATABASE"])
        try:
            cursor = connection.execute(
                """
                INSERT INTO users (full_name, email, password_hash)
                VALUES (?, ?, ?)
                """,
                ("Test User", "test@example.com", generate_password_hash("test-pass")),
            )
            user_id = cursor.lastrowid
            connection.commit()
        finally:
            connection.close()
        self.client = app.test_client()
        with self.client.session_transaction() as session:
            session["user_id"] = user_id

    def tearDown(self):
        for key, value in self.original_database_config.items():
            app.config[key] = value
        app.config["WTF_CSRF_ENABLED"] = self.original_csrf
        self.temp_dir.cleanup()

    def add_task(self, title, due_at, priority="Medium", category="General"):
        response = self.client.post(
            "/",
            data={
                "title": title,
                "description": f"Details for {title}",
                "due_at": due_at,
                "priority": priority,
                "category": category,
            },
        )
        self.assertEqual(response.status_code, 302)
        connection = sqlite3.connect(app.config["DATABASE"])
        try:
            row = connection.execute(
                "SELECT id FROM tasks WHERE title = ?", (title,)
            ).fetchone()
        finally:
            connection.close()
        return row[0]

    def test_dashboard_search_filters_and_task_actions(self):
        now = datetime.now().replace(second=0, microsecond=0)
        overdue_at = (now - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M")
        upcoming_at = (now + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M")
        overdue_id = self.add_task("Review report", overdue_at, "High", "Work")
        upcoming_id = self.add_task("Plan garden", upcoming_at, "Low", "Personal")

        dashboard = self.client.get("/")
        self.assertIn(b"Total tasks", dashboard.data)
        self.assertIn(b"Overdue", dashboard.data)
        self.assertIn(b"Review report", dashboard.data)
        self.assertIn(b"Plan garden", dashboard.data)
        self.assertIn(b"Coming up", dashboard.data)

        filtered = self.client.get("/?q=Review&status=pending&priority=High")
        self.assertIn(b"Review report", filtered.data)
        self.assertNotIn(b"<h3>Plan garden</h3>", filtered.data)

        self.client.post(f"/tasks/{overdue_id}/toggle")
        completed_filter = self.client.get("/?status=completed")
        self.assertIn(b"Review report", completed_filter.data)
        self.assertNotIn(b'class="alert-banner"', completed_filter.data)

        self.client.post(
            f"/tasks/{upcoming_id}/edit",
            data={
                "title": "Plan a garden",
                "description": "Choose spring plants",
                "due_at": upcoming_at,
                "priority": "High",
                "category": "Home",
            },
        )
        connection = sqlite3.connect(app.config["DATABASE"])
        try:
            updated = connection.execute(
                "SELECT title, description, priority, category FROM tasks WHERE id = ?",
                (upcoming_id,),
            ).fetchone()
        finally:
            connection.close()
        self.assertEqual(
            updated, ("Plan a garden", "Choose spring plants", "High", "Home")
        )

        export = self.client.get("/tasks/export")
        self.assertEqual(export.status_code, 200)
        exported = json.loads(export.data)
        self.assertEqual(len(exported), 2)
        self.assertIn("description", exported[0])

        self.client.post(f"/tasks/{upcoming_id}/delete")
        connection = sqlite3.connect(app.config["DATABASE"])
        try:
            remaining = connection.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(remaining, 1)

    def test_existing_database_is_migrated_without_losing_tasks(self):
        connection = sqlite3.connect(app.config["DATABASE"])
        try:
            connection.execute("DROP TABLE tasks")
            connection.execute(
                """
                CREATE TABLE tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    completed INTEGER NOT NULL DEFAULT 0,
                    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            connection.execute("INSERT INTO tasks (title) VALUES ('Keep this task')")
            connection.commit()
        finally:
            connection.close()

        with app.app_context():
            init_db()

        connection = sqlite3.connect(app.config["DATABASE"])
        try:
            columns = {
                row[1] for row in connection.execute("PRAGMA table_info(tasks)")
            }
            task = connection.execute(
                "SELECT title, description, priority, category FROM tasks"
            ).fetchone()
        finally:
            connection.close()
        self.assertTrue({"due_at", "description", "priority", "category"} <= columns)
        self.assertEqual(task, ("Keep this task", "", "Medium", "General"))


if __name__ == "__main__":
    unittest.main()
