import unittest

from app import PostgreSQLConnection


class FakeConnection:
    def __init__(self):
        self.last_query = None
        self.last_parameters = None

    def execute(self, query, parameters):
        self.last_query = query
        self.last_parameters = parameters
        return "cursor"


class PostgreSQLQueryAdapterTests(unittest.TestCase):
    def setUp(self):
        self.connection = FakeConnection()
        self.database = PostgreSQLConnection(self.connection)

    def test_translates_positional_placeholders(self):
        result = self.database.execute(
            "SELECT id FROM tasks WHERE user_id = ? AND id = ?", (4, 9)
        )

        self.assertEqual(result, "cursor")
        self.assertEqual(
            self.connection.last_query,
            "SELECT id FROM tasks WHERE user_id = %s AND id = %s",
        )
        self.assertEqual(self.connection.last_parameters, (4, 9))

    def test_translates_named_placeholders(self):
        result = self.database.execute(
            "INSERT INTO tasks (title, user_id) VALUES (:title, :user_id)",
            {"title": "Plan trip", "user_id": 4},
        )

        self.assertEqual(result, "cursor")
        self.assertEqual(
            self.connection.last_query,
            "INSERT INTO tasks (title, user_id) VALUES (%(title)s, %(user_id)s)",
        )
        self.assertEqual(
            self.connection.last_parameters,
            {"title": "Plan trip", "user_id": 4},
        )

    def test_preserves_case_insensitive_search(self):
        self.database.execute(
            "SELECT id FROM tasks WHERE title LIKE ?", ("%plan%",)
        )

        self.assertEqual(
            self.connection.last_query,
            "SELECT id FROM tasks WHERE title ILIKE %s",
        )


if __name__ == "__main__":
    unittest.main()
