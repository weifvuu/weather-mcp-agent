import json
import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Annotated
from uuid import uuid4

import httpx
from dotenv import dotenv_values
from fastapi import FastAPI, HTTPException, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, StringConstraints
from starlette.middleware.trustedhost import TrustedHostMiddleware

from agent import WeatherAgent
from services import Groq, OpenRouter, WeatherMCP


ROOT = Path(__file__).resolve().parent


def new_message(role, content, diagnostics=None):
    message = {
        "id": uuid4().hex,
        "role": role,
        "content": content,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    if diagnostics is not None:
        message["diagnostics"] = diagnostics
    return message


class History:
    def __init__(self, path):
        self.path = path
        if not path.exists():
            self.save({})

    def read(self):
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError
            return data
        except (OSError, ValueError) as exc:
            raise HTTPException(500, "Не удалось прочитать history.json.") from exc

    def save(self, data):
        path = None
        try:
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent,
                                    prefix=".history-", suffix=".tmp", delete=False) as file:
                path = Path(file.name)
                json.dump(data, file, ensure_ascii=False, indent=2, allow_nan=False)
            path.replace(self.path)
        except (OSError, ValueError) as exc:
            raise HTTPException(500, "Не удалось сохранить историю.") from exc
        finally:
            if path is not None and path.exists():
                path.unlink(missing_ok=True)


class Question(BaseModel):
    content: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


def get_dialog(dialogs, dialog_id):
    if dialog_id not in dialogs:
        raise HTTPException(404, "Диалог не найден.")
    return dialogs[dialog_id]


def create_app(history_path=ROOT / "history.json", agent=None):
    @asynccontextmanager
    async def lifespan(app):
        app.state.history = History(history_path)
        app.state.busy = set()
        env = {**dotenv_values(ROOT / ".env"), **os.environ}
        async with httpx.AsyncClient(timeout=10) as mcp_http, httpx.AsyncClient(timeout=30) as llm_http:
            provider = env.get("LLM_PROVIDER", "openrouter")
            if provider == "groq":
                llm = Groq(llm_http, env.get("GROQ_API_KEY") or "",
                           env.get("GROQ_MODEL") or "openai/gpt-oss-20b")
            elif provider == "openrouter":
                llm = OpenRouter(llm_http, env.get("OPENROUTER_API_KEY") or "",
                                 env.get("OPENROUTER_MODEL") or "openrouter/free")
            else:
                raise RuntimeError("LLM_PROVIDER должен быть groq или openrouter.")
            app.state.agent = agent or WeatherAgent(WeatherMCP(mcp_http), llm)
            yield

    app = FastAPI(title="Метеодиалог", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1", "testserver"])
    app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")

    @app.get("/")
    async def index():
        return FileResponse(ROOT / "static" / "index.html")

    @app.get("/api/dialogs")
    async def list_dialogs():
        rows = app.state.history.read().values()
        return [
            {"id": item["id"], "title": item["title"]}
            for item in sorted(rows, key=lambda row: row["updated_at"], reverse=True)
        ]

    @app.post("/api/dialogs", status_code=201)
    async def create_dialog():
        history = app.state.history
        dialogs = history.read()
        dialog_id = uuid4().hex
        dialog = {
            "id": dialog_id, "title": "Новый диалог",
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "messages": [], "context": {},
        }
        dialogs[dialog_id] = dialog
        history.save(dialogs)
        return dialog

    @app.get("/api/dialogs/{dialog_id}")
    async def read_dialog(dialog_id: str):
        return get_dialog(app.state.history.read(), dialog_id)

    @app.delete("/api/dialogs/{dialog_id}", status_code=204)
    async def delete_dialog(dialog_id: str):
        history = app.state.history
        dialogs = history.read()
        get_dialog(dialogs, dialog_id)
        del dialogs[dialog_id]
        history.save(dialogs)
        return Response(status_code=204)

    @app.post("/api/dialogs/{dialog_id}/messages")
    async def send_message(dialog_id: str, question: Question):
        history = app.state.history
        dialogs = history.read()
        dialog = get_dialog(dialogs, dialog_id)
        busy = app.state.busy
        if dialog_id in busy:
            raise HTTPException(409, "Предыдущий запрос ещё выполняется.")
        busy.add(dialog_id)
        try:
            message = new_message("user", question.content)
            if not dialog["messages"]:
                title = " ".join(question.content.split())
                dialog["title"] = title if len(title) <= 48 else title[:47].rstrip() + "…"
            dialog["messages"].append(message)
            dialog["updated_at"] = message["created_at"]
            history.save(dialogs)
            answer, context, diagnostics = await app.state.agent.reply(dialog["messages"], dialog["context"])
            dialogs = history.read()
            dialog = get_dialog(dialogs, dialog_id)
            reply = new_message("assistant", answer, diagnostics)
            dialog["messages"].append(reply)
            dialog["context"] = context
            dialog["updated_at"] = reply["created_at"]
            history.save(dialogs)
            return dialog
        finally:
            busy.discard(dialog_id)

    return app


app = create_app()
