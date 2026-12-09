import asyncio
import json
import re
from itertools import count

import httpx


MCP_URL = "https://weather.chukai.io/mcp"
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
GEOCODE = "geocode_location"
FORECAST = "get_weather_forecast"


class ServiceError(Exception):
    pass


class SessionExpired(Exception):
    pass


class WeatherMCP:
    def __init__(self, http):
        self.http = http
        self.session = None
        self.version = None
        self.ids = count(1)
        self.catalog = {}
        self.lock = asyncio.Lock()

    async def _rpc(self, method, params=None, *, notification=False):
        headers = {"Accept": "application/json, text/event-stream"}
        if self.session:
            headers["Mcp-Session-Id"] = self.session
        if self.version:
            headers["MCP-Protocol-Version"] = self.version
        body = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            body["params"] = params
        if not notification:
            body["id"] = next(self.ids)
        try:
            async with asyncio.timeout(12):
                async with self.http.stream("POST", MCP_URL, headers=headers, json=body) as response:
                    if response.status_code == 404 and self.session:
                        raise SessionExpired
                    response.raise_for_status()
                    if method == "initialize":
                        self.session = response.headers.get("Mcp-Session-Id")
                    if notification:
                        return None
                    if "text/event-stream" in response.headers.get("content-type", ""):
                        message = await self._sse_reply(response, body["id"])
                    else:
                        message = json.loads(await response.aread())
        except (httpx.TimeoutException, TimeoutError) as exc:
            raise ServiceError("MCP не ответил вовремя.") from exc
        except httpx.HTTPStatusError as exc:
            raise ServiceError(f"MCP вернул HTTP {exc.response.status_code}.") from exc
        except httpx.RequestError as exc:
            raise ServiceError("Не удалось подключиться к серверу погоды MCP.") from exc
        except (ValueError, UnicodeError) as exc:
            raise ServiceError("MCP вернул нечитаемый ответ.") from exc
        if not isinstance(message, dict) or message.get("id") != body["id"]:
            raise ServiceError("MCP не вернул ответ для текущего запроса.")
        if "error" in message or not isinstance(message.get("result"), dict):
            raise ServiceError("MCP отклонил запрос или вернул пустой результат.")
        return message["result"]

    @staticmethod
    async def _sse_reply(response, request_id):
        data = []
        async for line in response.aiter_lines():
            if line.startswith("data:"):
                data.append(line[5:].lstrip(" "))
            elif not line and data:
                message = json.loads("\n".join(data))
                if isinstance(message, dict) and message.get("id") == request_id:
                    return message
                data.clear()
        return None

    async def _ensure_session(self):
        if self.version:
            return
        self.session = None
        result = await self._rpc("initialize", {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "weather-mcp-chat", "version": "1.0.0"},
        })
        version = result.get("protocolVersion")
        if version not in {"2025-03-26", "2025-06-18", "2025-11-25"}:
            raise ServiceError("Сервер погоды использует неподдерживаемую версию MCP.")
        self.version = version
        try:
            await self._rpc("notifications/initialized", notification=True)
        except (ServiceError, SessionExpired):
            self.session = self.version = None
            raise

    async def _request(self, method, params=None):
        async with self.lock:
            for attempt in range(2):
                try:
                    await self._ensure_session()
                    return await self._rpc(method, params)
                except SessionExpired:
                    self.session = self.version = None
                    if attempt:
                        raise ServiceError("Сессия MCP завершилась.")

    async def tools(self):
        if self.catalog:
            return self.catalog
        catalog = {}
        cursor = None
        for _ in range(5):
            result = await self._request("tools/list", {"cursor": cursor} if cursor else None)
            for tool in result.get("tools") or []:
                if isinstance(tool, dict) and tool.get("name") in {GEOCODE, FORECAST}:
                    catalog[tool["name"]] = tool
            cursor = result.get("nextCursor")
            if not cursor or len(catalog) == 2:
                break
        if not all(
            isinstance(catalog.get(name, {}).get("inputSchema", {}).get("properties"), dict)
            for name in (GEOCODE, FORECAST)
        ):
            raise ServiceError("MCP не предоставил схемы поиска городов и прогноза.")
        self.catalog = catalog
        return catalog

    async def call(self, name, arguments):
        return await self._request("tools/call", {"name": name, "arguments": arguments})


def unpack_result(result):
    if result.get("isError"):
        raise ServiceError("Погодный инструмент MCP вернул ошибку.")
    data = result.get("structuredContent")
    if data is None:
        for part in result.get("content") or []:
            if isinstance(part, dict) and part.get("type") == "text":
                try:
                    data = json.loads(part.get("text", ""))
                except ValueError:
                    continue
                if isinstance(data, dict):
                    break
    if isinstance(data, dict) and set(data) == {"result"}:
        data = data["result"]
    if not isinstance(data, dict) or not data or data.get("error"):
        raise ServiceError("Погодный инструмент MCP не вернул пригодных данных.")
    return data


class OpenRouter:
    def __init__(self, http, api_key, model):
        self.http = http
        self.api_key = api_key.strip()
        self.model = model.strip()

    def check_config(self):
        if self.model != "openrouter/free" and not re.fullmatch(
            r"[a-zA-Z0-9._-]+/[a-zA-Z0-9._-]+:free", self.model
        ):
            raise ServiceError("Настройка OPENROUTER_MODEL отклонена. Используйте openrouter/free или модель :free.")
        if not self.api_key:
            raise ServiceError("Добавьте OPENROUTER_API_KEY в локальный .env и перезапустите приложение.")

    async def choose(self, messages, tools):
        choice, model = await self._chat(messages, tools=tools, tool_choice="required")
        calls = choice.get("tool_calls")
        if not isinstance(calls, list) or not calls:
            raise ServiceError("OpenRouter не вернул корректный выбор погодного инструмента.")
        return calls, model

    async def write_answer(self, messages):
        choice, _ = await self._chat(messages, timeout=16, max_tokens=850)
        content = choice.get("content")
        if not isinstance(content, str) or not content.strip():
            raise ServiceError("OpenRouter не вернул текст ответа.")
        return content.strip()

    async def _chat(self, messages, *, timeout=35, **options):
        self.check_config()
        try:
            async with asyncio.timeout(timeout):
                response = await self.http.post(
                    OPENROUTER_URL,
                    headers={"Authorization": f"Bearer {self.api_key}"},
                    json={
                        "model": self.model,
                        "messages": messages,
                        **options,
                        "provider": {
                            "require_parameters": True,
                            "max_price": {"prompt": 0, "completion": 0},
                        },
                    },
                )
                response.raise_for_status()
                body = response.json()
                choice = body["choices"][0]["message"]
                if not isinstance(choice, dict):
                    raise ValueError
                return choice, body.get("model")
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            detail = {
                401: "OpenRouter отклонил API-ключ.",
                402: "Бесплатный запрос к OpenRouter не удалось выполнить.",
                429: "Достигнут лимит бесплатных запросов OpenRouter. Попробуйте позже.",
            }.get(status, f"Бесплатная модель OpenRouter недоступна (HTTP {status}).")
            raise ServiceError(detail) from exc
        except (httpx.HTTPError, TimeoutError) as exc:
            raise ServiceError("OpenRouter недоступен или не ответил вовремя.") from exc
        except (ValueError, TypeError, IndexError, KeyError) as exc:
            raise ServiceError("OpenRouter вернул некорректный ответ.") from exc


class Groq(OpenRouter):
    async def choose(self, messages, tools):
        choice, model = await self._chat(messages, tools=tools, tool_choice="required")
        calls = choice.get("tool_calls")
        if not isinstance(calls, list) or not calls:
            raise ServiceError("Groq не вернул корректный выбор погодного инструмента.")
        return calls, model

    async def write_answer(self, messages):
        choice, _ = await self._chat(messages, timeout=16, max_tokens=850)
        content = choice.get("content")
        if not isinstance(content, str) or not content.strip():
            raise ServiceError("Groq не вернул текст ответа.")
        return content.strip()

    def check_config(self):
        if self.model != "openai/gpt-oss-20b":
            raise ServiceError("Для Groq настройте GROQ_MODEL=openai/gpt-oss-20b.")
        if not self.api_key:
            raise ServiceError("Добавьте GROQ_API_KEY в локальный .env.")

    async def _chat(self, messages, *, timeout=35, **options):
        self.check_config()
        try:
            async with asyncio.timeout(timeout):
                response = await self.http.post(
                    GROQ_URL,
                    headers={"Authorization": f"Bearer {self.api_key}"},
                    json={"model": self.model, "messages": messages, **options},
                )
                response.raise_for_status()
                body = response.json()
                choice = body["choices"][0]["message"]
                if not isinstance(choice, dict):
                    raise ValueError
                return choice, body.get("model")
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            detail = {
                401: "Groq отклонил API-ключ.",
                429: "Достигнут лимит Groq. Попробуйте позже.",
            }.get(status, f"Модель Groq недоступна (HTTP {status}).")
            raise ServiceError(detail) from exc
        except (httpx.HTTPError, TimeoutError) as exc:
            raise ServiceError("Groq недоступен или не ответил вовремя.") from exc
        except (ValueError, TypeError, IndexError, KeyError) as exc:
            raise ServiceError("Groq вернул некорректный ответ.") from exc
