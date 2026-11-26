# TaskFlow

A Flask and SQLite task manager with a responsive dashboard, task editing,
priorities, categories, due dates, search, filters, JSON export, and secure
user accounts.

Tasks are stored in `instance/todos.sqlite3` and persist between runs. On
startup, the app creates the database and adds any missing task columns to an
existing database without removing saved tasks. The first account registered
claims existing tasks that do not yet have an owner. New accounts can register
freely, and each account only sees its own tasks.

## Run on Windows

Open PowerShell in the project folder:

```powershell
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python app.py
```

If you do not have a virtual environment yet, create one first:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python app.py
```

Open <http://127.0.0.1:5000> in your browser.

The app hashes passwords with Werkzeug and stores only password hashes. If
`SECRET_KEY` is not set, a random key is created in the ignored `instance`
folder and reused across restarts. For deployment, set `SECRET_KEY` to a
private, stable random value and enable secure cookies over HTTPS by setting
`SESSION_COOKIE_SECURE=1`.

## Password reset email

Configure SMTP environment variables to deliver reset links:

```powershell
$env:MAIL_SERVER = "smtp.example.com"
$env:MAIL_PORT = "587"
$env:MAIL_USE_TLS = "1"
$env:MAIL_USERNAME = "your-smtp-user"
$env:MAIL_PASSWORD = "your-smtp-password"
$env:MAIL_DEFAULT_SENDER = "TaskFlow <no-reply@example.com>"
$env:PUBLIC_BASE_URL = "https://your-taskflow-domain.example"
```

Never commit SMTP credentials. In local Flask debug mode without SMTP settings,
reset links are written to the development server log instead of being shown
in the browser. Reset links expire after one hour and can only be used once.

## Features

- Open registration, login, logout, remember-me sessions, and password reset
- Profile name/email updates and initials generated from the account name
- Dashboard summary with total, completed, pending, overdue, and completion %
- Create, edit, complete/reopen, and confirm before deleting tasks
- Task descriptions, due date/time, High/Medium/Low priority, and categories
- Search titles, filter by status and priority, and sort by due date
- Upcoming deadlines and overdue indicators
- Download all task data as JSON

Run the built-in tests with:

```powershell
python -m unittest discover -s tests
```

For deployment, set `SECRET_KEY` to a secure random value and run Flask behind a
production-ready WSGI server. The built-in debug server is intended for local
development only.
