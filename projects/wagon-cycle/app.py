"""Local Flask web chat with persistent sessions and tool logs."""
from contextlib import closing
from datetime import datetime, timezone
from getpass import getpass
from pathlib import Path
import argparse
import json
import os
import secrets
import sqlite3

from flask import Flask, render_template, request, session

from agent import KEY_FILE, ProxyError, dispatch, proxy_call, respond
from forecast import ARTIFACT, ROOT, Forecast

RUNTIME = ROOT / "runtime"
DEMO_MESSAGE = "Рассчитать оборот по учебному примеру"
MAX_MESSAGE = 1600
CONTEXT_TURNS = 4


def private_file(path, value=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | (os.O_EXCL if value is None else os.O_TRUNC)
    try:
        with os.fdopen(os.open(path, flags, 0o600), "w", encoding="utf-8") as file:
            os.fchmod(file.fileno(), 0o600)
            file.write(value if value is not None else secrets.token_hex(32))
    except FileExistsError:
        pass
    return path.read_text(encoding="utf-8").strip()


def create_app(forecast=None, llm=proxy_call, database=None, secret=None):
    app = Flask(__name__)
    app.config.update(MAX_CONTENT_LENGTH=8192, SESSION_COOKIE_SAMESITE="Strict")
    app.secret_key = secret or private_file(RUNTIME / "session.key")
    database = Path(database or RUNTIME / "chat.sqlite3")
    database.parent.mkdir(parents=True, exist_ok=True)
    forecast = forecast if forecast is not None else Forecast()

    def connection():
        db = sqlite3.connect(database)
        db.row_factory = sqlite3.Row
        return closing(db)

    with connection() as db, db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("""
            CREATE TABLE IF NOT EXISTS turns (
                id INTEGER PRIMARY KEY, sid TEXT NOT NULL, at TEXT NOT NULL,
                question TEXT NOT NULL, answer TEXT NOT NULL, tool TEXT,
                arguments TEXT NOT NULL, result TEXT NOT NULL, state TEXT NOT NULL
            )
        """)
        db.execute("CREATE INDEX IF NOT EXISTS turns_session ON turns(sid, id)")

    @app.get("/")
    def index():
        session.setdefault("sid", secrets.token_hex(16))
        return render_template("index.html", metrics=forecast.data["metrics"], example=forecast.data["example"])

    @app.get("/api/history")
    def history():
        sid = session.setdefault("sid", secrets.token_hex(16))
        with connection() as db:
            rows = db.execute("""SELECT question, answer FROM turns WHERE sid = ?
                                 ORDER BY id DESC LIMIT 100""", (sid,)).fetchall()
        return {"turns": [dict(row) for row in reversed(rows)]}

    @app.post("/api/reset")
    def reset():
        session["sid"] = secrets.token_hex(16)
        return {"ok": True}

    @app.post("/api/chat")
    @app.post("/api/demo")
    def chat():
        demo = request.path == "/api/demo"
        body = request.get_json(silent=True)
        message = DEMO_MESSAGE if demo else (body.get("message") if isinstance(body, dict) else None)
        if not isinstance(message, str) or not 0 < len(message.strip()) <= MAX_MESSAGE:
            return {"error": f"Введите сообщение длиной от 1 до {MAX_MESSAGE} символов."}, 400
        message = message.strip()
        sid = session.setdefault("sid", secrets.token_hex(16))
        with connection() as db:
            rows = db.execute("""SELECT id, question, answer, tool, state FROM turns WHERE sid = ?
                                 ORDER BY id DESC LIMIT ?""", (sid, CONTEXT_TURNS)).fetchall()
        state = json.loads(rows[0]["state"]) if rows else {}
        previous_id = rows[0]["id"] if rows else None
        context = [entry for row in reversed(rows) if row["tool"] for entry in (
            {"role": "user", "content": row["question"]},
            {"role": "assistant", "content": row["answer"][:1000]},
        )]
        name, args, result = None, None, None
        try:
            name, args = ("forecast_cycle", forecast.data["example"]) if demo else llm(message, context, state)
            state, result = dispatch(forecast, name, args)
            answer = respond(result)
        except ProxyError as error:
            answer = str(error)
        except ValueError:
            answer = "Инструмент получил некорректные параметры. Уточните данные погрузки."
        with connection() as db, db:
            db.execute("BEGIN IMMEDIATE")
            latest = db.execute("SELECT MAX(id) FROM turns WHERE sid = ?", (sid,)).fetchone()[0]
            if previous_id != latest:
                return {"error": "В диалоге появился другой ответ. Повторите сообщение."}, 409
            db.execute("INSERT INTO turns VALUES (NULL, ?, ?, ?, ?, ?, ?, ?, ?)", (
                sid, datetime.now(timezone.utc).isoformat(), message, answer, name,
                json.dumps(args, ensure_ascii=False), json.dumps(result, ensure_ascii=False),
                json.dumps(state, ensure_ascii=False),
            ))
        return {"question": message, "answer": answer, "result": result}

    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Запуск веб-чата прогноза оборота")
    parser.add_argument("--set-key", action="store_true", help="Сохранить ключ курса локально")
    parser.add_argument("--port", type=int, default=8002)
    args = parser.parse_args()
    if args.set_key:
        key = getpass("Ключ курса: ").strip()
        if not key:
            parser.error("Ключ пуст.")
        private_file(KEY_FILE, key)
        print("Ключ сохранён.")
    else:
        if not ARTIFACT.is_file():
            parser.error("Сначала выполните python forecast.py.")
        create_app().run(host="127.0.0.1", port=args.port)
