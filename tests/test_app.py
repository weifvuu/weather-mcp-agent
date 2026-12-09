import json
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from agent import WeatherAgent
from app import create_app
from services import FORECAST, GEOCODE, OpenRouter, WeatherMCP
from weather import local_date


LOCATIONS = {
    "Москва": (55.75, 37.62, "Europe/Moscow"),
    "Сочи": (43.59699, 39.72477, "Europe/Moscow"),
    "Екатеринбург": (56.85, 60.61, "Asia/Yekaterinburg"),
    "Казань": (55.79, 49.12, "Europe/Moscow"),
    "Воронеж": (51.66, 39.20, "Europe/Moscow"),
}
TODAY = date(2026, 12, 8)


def plan(cities=(), kind="keep", value="", **flags):
    return {
        "cities": [{"name": city} for city in cities],
        "period": {"kind": kind, "value": value},
        **flags,
    }


class FixtureTransport:
    def __init__(self):
        self.llm = []
        self.offered_tools = []
        self.prose = []
        self.prose_requests = []
        self.remote = []
        self.weather_fault = None
        self.forecast_start = {}
        self.expire = False

    def response(self, request):
        data = json.loads(request.content)
        if request.url.host == "openrouter.ai":
            assert data["model"] == "openrouter/free"
            assert data["provider"]["max_price"]["completion"] == 0
            if "tools" not in data:
                self.prose_requests.append(json.loads(data["messages"][-1]["content"]))
                result = self.prose.pop(0) if self.prose else 503
                if isinstance(result, int):
                    return httpx.Response(result, json={})
                return httpx.Response(200, json={"choices": [{"message": {"content": result}}]})
            result = self.llm.pop(0)
            if isinstance(result, int):
                return httpx.Response(result, json={})
            names = [tool["function"]["name"] for tool in data["tools"]]
            self.offered_tools.append(names)
            assert names[0] == FORECAST or names == [GEOCODE]
            tool = result.pop("_tool", FORECAST)
            return httpx.Response(200, json={"model": "fixture/agent:free", "choices": [{"message": {
                "tool_calls": [{"type": "function", "function": {
                    "name": tool, "arguments": json.dumps(result, ensure_ascii=False),
                }}],
            }}]})
        assert request.url.host == "weather.chukai.io"
        method = data["method"]
        self.remote.append(data)
        if method == "initialize":
            return self.rpc(data, {"protocolVersion": "2025-03-26"}, session="test-session")
        assert request.headers["Mcp-Session-Id"] == "test-session"
        assert request.headers["MCP-Protocol-Version"] == "2025-03-26"
        if method == "notifications/initialized":
            assert "id" not in data
            return httpx.Response(202)
        if method == "tools/list":
            return self.rpc(data, {"tools": [
                self.schema(GEOCODE, ["name"], "count language format"),
                self.schema(FORECAST, ["latitude", "longitude"],
                            "current_weather daily forecast_days timezone temperature_unit wind_speed_unit"),
            ]})
        assert method == "tools/call"
        if self.expire:
            self.expire = False
            return httpx.Response(404)
        name, args = data["params"]["name"], data["params"]["arguments"]
        if name == GEOCODE:
            loc = LOCATIONS.get(args["name"])
            results = []
            if loc:
                results.append({
                    "name": args["name"], "latitude": loc[0], "longitude": loc[1],
                    "timezone": loc[2], "population": 1_000_000,
                })
            result = {"results": results or None}
        elif self.weather_fault == "timeout":
            raise httpx.ReadTimeout("test timeout")
        elif self.weather_fault == "empty":
            result = {}
        elif args["current_weather"]:
            result = {"current_weather": {"temperature": -5.9, "windspeed": 1.86, "weathercode": 3}}
        else:
            count = args["forecast_days"]
            if self.weather_fault == "short":
                count -= 1
            zone = args["timezone"]
            start = self.forecast_start.get(zone, TODAY)
            result = {"timezone": "UTC" if self.weather_fault == "wrong_zone" else zone, "daily": {
                "time": [(start + timedelta(days=index)).isoformat() for index in range(count)],
                "temperature_2m_min": [-5] * count, "temperature_2m_max": [-2] * count,
                "wind_speed_10m_max": [4] * count, "weather_code": [71] * count,
                "rain_sum": [0] * count, "showers_sum": [0] * count, "snowfall_sum": [1] * count,
            }}
        return self.rpc(data, {"content": [{"type": "text", "text": json.dumps(result)}]}, sse=True)

    @staticmethod
    def schema(name, required, extra):
        return {"name": name, "inputSchema": {
            "type": "object", "required": required,
            "properties": dict.fromkeys(required + extra.split(), {}),
        }}

    @staticmethod
    def rpc(data, result, session=None, sse=False):
        message = {"jsonrpc": "2.0", "id": data["id"], "result": result}
        if sse:
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                                  text="event: message\r\ndata: " + json.dumps(message) + "\r\n\r\n")
        return httpx.Response(200, json=message, headers={"Mcp-Session-Id": session} if session else {})


class AppTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "history.json"
        self.fixture = FixtureTransport()
        self.http = httpx.AsyncClient(transport=httpx.MockTransport(self.fixture.response))
        self.agent = WeatherAgent(WeatherMCP(self.http), OpenRouter(self.http, "test-key", "openrouter/free"))
        self.client = TestClient(create_app(self.path, self.agent))
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def dialog(self):
        response = self.client.post("/api/dialogs")
        self.assertEqual(response.status_code, 201)
        return response.json()["id"]

    def ask(self, dialog, text, choice=None):
        if choice is not None:
            self.fixture.llm.append(choice)
        result = self.client.post(f"/api/dialogs/{dialog}/messages", json={"content": text})
        self.assertEqual(result.status_code, 200, result.text)
        return result.json()["messages"][-1]

    def test_followups_and_persistence(self):
        first = self.dialog()
        initial = self.ask(first, "Какая сейчас погода в Екатеринбурге?", plan(["Екатеринбург"], "now"))
        reply = self.ask(first, "А в Казани?", plan(["Казань"]))
        self.assertIn("Екатеринбург", initial["content"])
        self.assertIn("Казань", reply["content"])
        self.assertIn("-5,9 °C", reply["content"])
        self.assertEqual([call["tool"] for call in reply["diagnostics"]["calls"]], [GEOCODE, FORECAST])
        self.assertEqual(reply["diagnostics"]["calls"][1]["arguments"]["longitude"], 49.12)
        with patch("agent.local_date", return_value=TODAY):
            for question, kind, value, expected in (
                ("А завтра?", "offset", "1", "9 декабря"),
                ("А в среду?", "weekday", "3", "9 декабря"),
                ("А через неделю?", "offset", "7", "15 декабря"),
            ):
                choice = None if question == "А завтра?" else plan(kind=kind, value=value)
                reply = self.ask(first, question, choice)
                self.assertIn(expected, reply["content"])
                self.assertIn("Казань", reply["content"])
        self.assertEqual(sum(call["method"] == "tools/list" for call in self.fixture.remote), 1)

        second = self.dialog()
        reply = self.ask(second, "Какая сейчас погода?", plan(kind="now"))
        self.assertIn("Для какого города", reply["content"])
        self.assertFalse(reply["diagnostics"]["calls"])
        self.assertEqual(self.client.delete(f"/api/dialogs/{second}").status_code, 204)
        with TestClient(create_app(self.path)) as restarted:
            self.assertEqual(restarted.get(f"/api/dialogs/{second}").status_code, 404)
            stored = restarted.get(f"/api/dialogs/{first}").json()
            self.assertEqual(len(stored["messages"]), 10)
            self.assertTrue(stored["messages"][-1]["diagnostics"]["calls"])

    def test_city_followup_continues_to_forecast_when_model_only_selects_geocoding(self):
        dialog = self.dialog()
        with patch("agent.local_date", return_value=TODAY):
            self.ask(dialog, "Какая завтра погода в Москве?", plan(["Москва"], "offset", "1"))
            reply = self.ask(dialog, "а в сочи?", {"_tool": GEOCODE, "name": "Сочи"})
            calls = reply["diagnostics"]["calls"]
            self.assertIn("Сочи · 9 декабря", reply["content"])
            self.assertEqual([call["tool"] for call in calls], [GEOCODE, FORECAST])
            self.assertEqual(calls[-1]["arguments"]["forecast_days"], 2)
            self.assertEqual(calls[-1]["arguments"]["latitude"], 43.59699)
            self.assertEqual(reply["diagnostics"]["tool_selection"]["source"], "corrected")
            today = self.ask(dialog, "А в Сочи сегодня?", plan(["Сочи"], "offset", "0"))
            self.assertIn("Сочи · 8 декабря", today["content"])

    def test_city_mention_recovers_from_incorrect_clarification(self):
        dialog = self.dialog()
        with patch("agent.local_date", return_value=TODAY):
            self.ask(dialog, "Какая погода в Екатеринбурге 12 декабря?",
                     plan(["Екатеринбург"], "date", "2026-12-12"))
            self.fixture.llm.extend([
                {"_tool": "clarify", "reason": "city"},
                {"_tool": GEOCODE, "name": "Москва"},
            ])
            reply = self.ask(dialog, "а в москве?")
            self.assertIn("Москва · 12 декабря 2026", reply["content"])
            trace = reply["diagnostics"]
            self.assertEqual(trace["tool_selection"]["source"], "corrected")
            self.assertEqual([row["tool"] for row in trace["tool_selection"]["proposed"]], ["clarify", GEOCODE])
            self.assertEqual([call["tool"] for call in trace["calls"]], [GEOCODE, FORECAST])
            self.assertEqual(trace["calls"][-1]["arguments"]["forecast_days"], 5)

            missing = self.ask(self.dialog(), "Какая погода?", {"_tool": "clarify", "reason": "city"})
            self.assertEqual(missing["diagnostics"]["llm_count"], 1)
            self.assertFalse(missing["diagnostics"]["calls"])

    def test_calendar_followup_keeps_city_without_model_tool_selection(self):
        dialog = self.dialog()
        self.ask(dialog, "Какая сейчас погода в Екатеринбурге?", plan(["Екатеринбург"], "now"))
        with patch("agent.local_date", return_value=TODAY):
            cases = [
                ("а 12 числа?", "12 декабря", 5),
                ("а 13 декабря?", "13 декабря", 6),
                ("а завтра?", "9 декабря", 2),
            ]
            for question, day, forecast_days in cases:
                with self.subTest(question=question):
                    reply = self.ask(dialog, question)
                    self.assertIn(f"Екатеринбург · {day} 2026", reply["content"])
                    trace = reply["diagnostics"]
                    self.assertEqual(trace["tool_selection"]["source"], "context")
                    self.assertEqual(trace["llm_count"], 1)
                    self.assertEqual([call["tool"] for call in trace["calls"]], [GEOCODE, FORECAST])
                    self.assertEqual(trace["calls"][-1]["arguments"]["forecast_days"], forecast_days)

    def test_multi_city_forecast_recovers_inflected_name_and_remembers_it(self):
        dialog = self.dialog()
        self.fixture.llm.extend([
            plan(["Казань", "Воронеже"], "now"),
            {"_tool": GEOCODE, "name": "Воронеж"},
        ])
        answer = self.ask(dialog, "в Казани какая погода и в Воронеже")
        trace = answer["diagnostics"]
        self.assertEqual(trace["status"], "ok")
        self.assertIn("Казань", answer["content"])
        self.assertIn("Воронеж", answer["content"])
        self.assertCountEqual(
            [call["city"] for call in trace["calls"] if call["tool"] == FORECAST],
            ["Казань", "Воронеж"],
        )
        self.assertIn(("Воронеж", "ok", "corrected"), [
            (call["city"], call["status"], call["source"]) for call in trace["calls"] if call["tool"] == GEOCODE
        ])
        followup = self.ask(dialog, "А сколько там градусов?")
        self.assertCountEqual(
            [call["arguments"]["name"] for call in followup["diagnostics"]["calls"] if call["tool"] == GEOCODE],
            ["Казань", "Воронеж"],
        )

    def test_city_change_omits_previous_city_in_model_tool_arguments(self):
        dialog = self.dialog()
        with patch("agent.local_date", return_value=TODAY):
            self.ask(dialog, "В Казани завтра дождь или снег?",
                     plan(["Казань"], "offset", "1", precipitation=True))
            result = self.ask(dialog, "а в москве?",
                              plan(["Казань", "Москва"], "offset", "1", precipitation=True))
            self.assertIn("Москва · 9 декабря 2026", result["content"])
            self.assertNotIn("Казань", result["content"])
            calls = result["diagnostics"]["calls"]
            self.assertEqual([x["tool"] for x in calls], [GEOCODE, FORECAST])
            self.assertEqual(calls[0]["arguments"]["name"], "Москва")
            self.assertEqual(calls[1]["arguments"]["forecast_days"], 2)
            self.assertEqual(result["diagnostics"]["tool_selection"]["source"], "corrected")
            self.assertEqual([city["name"] for city in
                              self.client.get(f"/api/dialogs/{dialog}").json()["context"]["cities"]], ["Москва"])

    def test_followup_accepts_period_encoded_as_json_string(self):
        dialog = self.dialog()
        self.ask(dialog, "Какая сейчас погода в Москве?", plan(["Москва"], "now"))
        with patch("agent.local_date", return_value=TODAY):
            reply = self.ask(dialog, "Какая погода в Москве завтра?", {
                "cities": [{"name": "Москва", "region": ""}],
                "period": json.dumps({"kind": "offset", "value": "1"}, ensure_ascii=False),
            })
        calls = reply["diagnostics"]["calls"]
        self.assertIn("Москва · 9 декабря", reply["content"])
        self.assertEqual([call["tool"] for call in calls], [GEOCODE, FORECAST])
        self.assertEqual(calls[-1]["arguments"]["forecast_days"], 2)

    def test_calendar_date_survives_city_change_across_midnight_and_missing_data(self):
        instant = datetime(2026, 12, 8, 20, 45, tzinfo=timezone.utc)
        self.fixture.forecast_start["Asia/Yekaterinburg"] = date(2026, 12, 9)
        dialog = self.dialog()
        self.ask(dialog, "Какая сейчас погода в Екатеринбурге?", plan(["Екатеринбург"], "now"))
        with patch("agent.local_date", side_effect=lambda location: local_date(location, instant)):
            initial = self.ask(dialog, "А завтра?")
            self.assertIn("Екатеринбург · 10 декабря 2026", initial["content"])
            self.fixture.prose.append("Ожидается слабый снег.")
            moscow = self.ask(dialog, "А в Москве?", {"_tool": GEOCODE, "name": "Москва"})
            self.assertEqual(moscow["content"], "Москва · 10 декабря 2026\n\nОжидается слабый снег.")
            calls = moscow["diagnostics"]["calls"]
            self.assertEqual(moscow["diagnostics"]["tool_selection"]["source"], "corrected")
            self.assertEqual([call["tool"] for call in calls], [GEOCODE, FORECAST])
            self.assertEqual(calls[-1]["arguments"]["forecast_days"], 3)
            self.assertEqual(calls[-1]["arguments"]["timezone"], "Europe/Moscow")

            for fault, error in (("short", "нет прогноза"), ("wrong_zone", "часовой пояс")):
                self.fixture.weather_fault = fault
                failure = self.ask(dialog, "А температура?")
                self.assertIn("10 декабря 2026", failure["content"])
                self.assertIn(error, failure["content"])
                self.assertNotIn("°C", failure["content"])
                self.assertEqual(failure["diagnostics"]["status"], "error")

    def test_current_weather_when_model_selects_geocoding(self):
        dialog = self.dialog()
        self.fixture.llm.extend([{
            "_tool": GEOCODE, "name": "Екатеринбург", "count": "1",
        }, plan(["Екатеринбург"], "now")])
        reply = self.ask(dialog, "Какая сейчас погода в Екатеринбурге?")
        self.assertIn("Екатеринбург", reply["content"])
        self.assertIn("-5,9 °C", reply["content"])
        self.assertEqual([call["tool"] for call in reply["diagnostics"]["calls"]], [GEOCODE, FORECAST])
        self.assertEqual(reply["diagnostics"]["calls"][0]["arguments"]["count"], 10)
        self.assertEqual(reply["diagnostics"]["tool_selection"]["source"], "corrected")

    def test_explicit_weather_question_retries_geocode_only_plan_for_both_cities(self):
        self.fixture.llm.extend([
            {"_tool": GEOCODE, "name": "Казань"},
            plan(["Казань", "Воронеж"], "now"),
        ])
        reply = self.ask(self.dialog(), "в Казани какая погода и в Воронеже")
        self.assertEqual(self.fixture.offered_tools, [[FORECAST, "clarify"], [FORECAST]])
        self.assertIn("Казань", reply["content"])
        self.assertIn("Воронеж", reply["content"])
        trace = reply["diagnostics"]
        self.assertEqual(trace["tool_selection"]["source"], "corrected")
        forecast_calls = [row for row in trace["calls"] if row["tool"] == FORECAST]
        self.assertCountEqual([row["city"] for row in forecast_calls], ["Казань", "Воронеж"])

    def test_two_day_followup_uses_saved_city_and_one_forecast(self):
        dialog = self.dialog()
        self.ask(dialog, "Найди Екатеринбург", {"_tool": GEOCODE, "name": "Екатеринбург"})
        with patch("agent.local_date", return_value=TODAY):
            reply = self.ask(dialog, "на завтра и на сегодня")
        self.assertIn("Екатеринбург · 8 декабря", reply["content"])
        self.assertIn("Екатеринбург · 9 декабря", reply["content"])
        calls = reply["diagnostics"]["calls"]
        self.assertEqual([call["tool"] for call in calls], [GEOCODE, FORECAST])
        self.assertEqual(calls[-1]["arguments"]["forecast_days"], 2)

    def test_clothing_followup_omits_weather_summary(self):
        dialog = self.dialog()
        weather = self.ask(dialog, "Какая погода в Воронеже?", plan(["Воронеж"], "now"))
        self.assertIn("Температура —", weather["content"])

        outfit = self.ask(dialog, "Какую одежду надеть?", plan(clothes=True))
        self.assertIn("Воронеж", outfit["content"])
        self.assertIn("Что надеть —", outfit["content"])
        for heading in ("Температура —", "Условия —", "Ветер —"):
            self.assertNotIn(heading, outfit["content"])

        both = self.ask(dialog, "Какая погода и что надеть?", plan(clothes=True, weather_summary=True))
        self.assertIn("Температура —", both["content"])
        self.assertIn("Что надеть —", both["content"])

    def test_model_writes_answer_to_specific_clothing_question_with_mcp_data(self):
        dialog = self.dialog()
        self.fixture.prose.append("В Екатеринбурге −5,9 °C, пасмурно, ветер 1,86 м/с.")
        weather = self.ask(dialog, "Какая сейчас погода в Екатеринбурге?", plan(["Екатеринбург"], "now"))
        self.assertEqual(weather["content"], "В Екатеринбурге −5,9 °C, пасмурно, ветер 1,86 м/с.")
        self.assertEqual(weather["diagnostics"]["llm_count"], 2)

        question = "Если без шарфа пойду или без шапки?"
        expected = "Без шарфа можно, если воротник закрывает шею. А шапку я бы надела."
        self.fixture.prose.append(expected)
        outfit = self.ask(dialog, question, plan(clothes=True))
        self.assertEqual(outfit["content"], expected)
        payload = self.fixture.prose_requests[-1]
        self.assertEqual(payload["вопрос"], question)
        self.assertIn("Температура — -5,9 °C", payload["данные MCP"])
        self.assertIn("Ветер — 1,86 м/с", payload["данные MCP"])

    def test_clothing_advice_uses_plain_russian(self):
        dialog = self.dialog()
        self.fixture.prose.extend([
            "Надень водоproof куртку и waterproof ботинки.",
            "Надень лёгкую куртку и ветрoproof обувь.",
            "Надень jacket и тёплый свитер.",
        ])
        request = plan(["Казань"], "now", clothes=True)
        reply = self.ask(dialog, "Что лучше надеть?", request)
        self.assertEqual(reply["content"], "Надень непромокаемую куртку и непромокаемые ботинки.")
        fallback = self.ask(dialog, "А что тогда надеть?", plan(clothes=True))
        self.assertIn("тёплая куртка", fallback["content"])
        self.assertNotIn("proof", fallback["content"])
        fallback = self.ask(dialog, "А что тогда надеть?", plan(clothes=True))
        self.assertIn("тёплая куртка", fallback["content"])
        self.assertNotIn("jacket", fallback["content"])

    def test_temperature_followup_inherits_city_and_day_without_planning_call(self):
        dialog = self.dialog()
        with patch("agent.local_date", return_value=TODAY):
            self.ask(dialog, "В Казани завтра дождь или снег?",
                     plan(["Казань"], "offset", "1", precipitation=True))
            self.fixture.prose.append("Завтра в Казани от −5 до −2 °C.")
            answer = self.ask(dialog, "а температура какая там")
            self.assertEqual(answer["content"], "Казань · 9 декабря 2026\n\nЗавтра в Казани от −5 до −2 °C.")
            self.assertEqual(answer["diagnostics"]["llm_count"], 1)
            calls = answer["diagnostics"]["calls"]
            self.assertEqual(calls[0]["arguments"]["name"], "Казань")
            self.assertEqual(calls[-1]["arguments"]["forecast_days"], 2)
            prompt = self.fixture.prose_requests[-1]
            self.assertIn("Казань · 9 декабря", prompt["данные MCP"])
            self.assertIn("В Казани завтра дождь или снег?", [item["content"] for item in prompt["предыдущие реплики"]])

            fallback = self.ask(dialog, "А сколько там градусов?")
            self.assertIn("-5 °C / -2 °C", fallback["content"])
            self.assertNotIn("Ветер", fallback["content"])
            self.assertNotIn("Дождь", fallback["content"])

            changed = self.ask(dialog, "А какая температура сегодня в Воронеже?",
                               plan(["Воронеж"], "offset", "0", metric="temperature"))
        self.assertIn("Воронеж · 8 декабря", changed["content"])
        self.assertEqual(changed["diagnostics"]["calls"][-1]["arguments"]["forecast_days"], 1)

    def test_unverified_number_in_model_answer_uses_mcp_fallback(self):
        self.fixture.prose.append("В Казани +5,9 °C.")
        reply = self.ask(self.dialog(), "Погода в Казани?", plan(["Казань"], "now"))
        self.assertIn("-5,9 °C", reply["content"])
        self.assertNotIn("+5,9 °C", reply["content"])

    def test_weather_wording_restores_wind_unit_and_softens_dry_forecast(self):
        self.fixture.prose.append("В Казани ветер до 1,86 м.")
        reply = self.ask(self.dialog(), "Погода в Казани?", plan(["Казань"], "now"))
        self.assertEqual(reply["content"], "В Казани ветер до 1,86 м/с.")
        from agent import check_weather_wording
        facts = "Казань · 9 декабря 2026\nПо прогнозу осадков не ожидается."
        self.assertEqual(
            check_weather_wording("Ни дождя, ни снега не будет.", facts),
            "По прогнозу осадков не ожидается.",
        )
        self.assertEqual(
            check_weather_wording("Осадков не ожидается. Ни дождя, ни снега не будет.", facts),
            "Осадков не ожидается.",
        )

    def test_trace_distinguishes_model_tool_from_server_dependencies(self):
        dialog = self.dialog()
        weather = self.ask(dialog, "Погода в Казани?", plan(["Казань"], "now"))
        trace = weather["diagnostics"]
        self.assertEqual(trace["tool_selection"]["model"], "fixture/agent:free")
        self.assertEqual(trace["tool_selection"]["proposed"][0]["tool"], FORECAST)
        self.assertEqual([call["source"] for call in trace["calls"]], ["dependency", "model"])

        city = self.ask(dialog, "Найди Воронеж", {"_tool": GEOCODE, "name": "Воронеж"})
        self.assertEqual(city["diagnostics"]["tool_selection"]["proposed"][0]["tool"], GEOCODE)
        self.assertEqual([call["source"] for call in city["diagnostics"]["calls"]], ["model"])

        followup = self.ask(dialog, "А сколько там градусов?")
        self.assertEqual(followup["diagnostics"]["tool_selection"], {"source": "context", "proposed": []})
        self.assertEqual([call["source"] for call in followup["diagnostics"]["calls"]], ["dependency", "context"])

    def test_multi_city_facts_are_not_mixed_by_language_model(self):
        self.fixture.prose.append("В Казани +99 °C, в Воронеже −5 °C.")
        reply = self.ask(self.dialog(), "Погода в Казани и Воронеже?",
                         plan(["Казань", "Воронеж"], "now"))
        self.assertIn("Казань", reply["content"])
        self.assertIn("Воронеж", reply["content"])
        self.assertNotIn("+99", reply["content"])
        self.assertEqual(len(self.fixture.prose), 1)

    def test_missing_precipitation_is_not_reported_as_dry(self):
        from weather import describe
        data = {"daily": {"time": ["2026-12-09"], "temperature_2m_max": [4],
                          "rain_sum": [0], "showers_sum": [None], "snowfall_sum": [None]}}
        answer, _ = describe(data, "Город", date(2026, 12, 9), clothes=False,
                             precipitation=True, weather_summary=False)
        self.assertNotIn("осадков не ожидается", answer)
        self.assertIn("нет данных", answer)

    def test_multi_city_and_partial_failure(self):
        dialog = self.dialog()
        with patch("agent.local_date", return_value=TODAY):
            reply = self.ask(dialog, "Дождь или снег завтра в Казани и Воронеже? Как одеться?",
                             plan(["Казань", "Воронеж"], "offset", "1", clothes=True, precipitation=True))
            self.assertEqual(reply["content"].count("Снег — есть в прогнозе"), 2)
            self.assertEqual(reply["content"].count("непромокаемая обувь"), 2)
            self.fixture.llm.extend([
                plan(["Казань", "Неизвестный"]),
                {"_tool": GEOCODE, "name": "Москва"},
            ])
            reply = self.ask(dialog, "А в Казани и Неизвестном?")
        self.assertIn("Казань", reply["content"])
        self.assertIn("город не найден", reply["content"])
        self.assertEqual(reply["diagnostics"]["status"], "partial")

    def test_failure_messages_and_catalog_session_recovery(self):
        dialog = self.dialog()
        self.fixture.expire = True
        self.fixture.weather_fault = "timeout"
        reply = self.ask(dialog, "Какая погода в Казани?", plan(["Казань"]))
        self.assertIn("не ответил вовремя", reply["content"])
        self.assertNotIn("°C", reply["content"])
        self.assertEqual(reply["diagnostics"]["calls"][-1]["status"], "error")
        self.assertEqual(sum(call["method"] == "initialize" for call in self.fixture.remote), 2)
        self.fixture.weather_fault = "empty"
        reply = self.ask(dialog, "А сейчас?", plan(kind="now"))
        self.assertIn("не вернул пригодных данных", reply["content"])
        reply = self.ask(dialog, "А сейчас?", 429)
        self.assertIn("лимит бесплатных", reply["content"])
        self.assertFalse(reply["diagnostics"]["calls"])

    def test_paid_configuration_rejected_before_network(self):
        self.agent.llm.model = "openai/gpt-4o"
        reply = self.ask(self.dialog(), "Погода в Казани?", {})
        self.assertIn("отклонена", reply["content"])
        self.assertEqual(reply["diagnostics"]["llm_count"], 0)
        self.assertFalse(self.fixture.remote)
        self.assertEqual(len(self.fixture.llm), 1)

    def test_startup_creates_history_and_serves_assets(self):
        self.assertEqual(self.path.read_text(encoding="utf-8"), "{}")
        page = self.client.get("/")
        self.assertIn("Диагностика", page.text)
        for asset in ("app.js", "style.css"):
            self.assertEqual(self.client.get("/static/" + asset).status_code, 200)

    def test_date_is_local_to_city(self):
        instant = datetime(2026, 12, 7, 21, 30, tzinfo=timezone.utc)
        self.assertEqual(local_date({"timezone": "Europe/Moscow"}, instant), TODAY)
        self.assertEqual(local_date({"timezone": "America/New_York"}, instant), TODAY - timedelta(days=1))


if __name__ == "__main__":
    unittest.main()
