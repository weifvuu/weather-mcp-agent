import asyncio
import json
import re
from datetime import date, datetime, timezone
from time import perf_counter
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, model_validator

from services import FORECAST, GEOCODE, ServiceError, unpack_result
from weather import (
    DAILY_FIELDS, MONTHS, LocationNotFound, choose_location, date_label, describe,
    local_date, location_label, normalized, requested_date,
)


class Parameters(BaseModel):
    model_config = ConfigDict(extra="forbid")


class City(Parameters):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
    region: Annotated[str, StringConstraints(strip_whitespace=True, max_length=100)] = ""


class Period(Parameters):
    kind: Literal["keep", "now", "offset", "weekday", "date", "calendar_day"]
    value: str = Field(default="", max_length=10)

    @model_validator(mode="after")
    def valid_value(self):
        if self.kind in {"keep", "now"}:
            if self.value:
                raise ValueError("This period takes no value")
        elif self.kind == "date":
            if len(self.value) != 10 or date.fromisoformat(self.value).isoformat() != self.value:
                raise ValueError("Expected YYYY-MM-DD")
        elif self.kind == "calendar_day":
            if not re.fullmatch(r"(?:(?:0[1-9]|1[0-2])-)?(?:0[1-9]|[12][0-9]|3[01])", self.value):
                raise ValueError("Expected DD or MM-DD")
        elif self.kind == "weekday" and self.value not in "1 2 3 4 5 6 7".split():
            raise ValueError("Expected an ISO weekday")
        elif self.kind == "offset" and (not self.value.isascii() or not self.value.isdigit()):
            raise ValueError("Expected a non-negative day offset")
        return self


class ForecastInput(Parameters):
    cities: list[City] = Field(max_length=5)
    period: Period = Field(default_factory=lambda: Period(kind="keep"))
    periods: list[Period] = Field(default_factory=list, max_length=5)
    clothes: bool = False
    precipitation: bool = False
    metric: Literal["temperature", "wind"] | None = None
    weather_summary: bool | None = Field(
        default=None, description="Включи, если спрашивают общий прогноз вместе с одеждой или осадками."
    )


class ClarifyInput(Parameters):
    reason: Literal["city", "period", "scope", "too_many_cities"]


CLARIFICATIONS = {
    "city": "Для какого города посмотреть погоду?",
    "period": "На какую дату нужен прогноз?",
    "scope": "Я могу посмотреть текущую погоду или прогноз. Укажите город и, если нужно, дату.",
    "too_many_cities": "Могу проверить до пяти городов за раз. Какие города посмотреть сначала?",
}

RELATIVE_DAYS = {"сегодня": "0", "завтра": "1", "послезавтра": "2"}
DAY_WORD = r"(?:сегодня|завтра|послезавтра)"
DAY_FOLLOWUP = re.compile(rf"(?:а\s+)?(?:на\s+)?{DAY_WORD}(?:(?:\s*,\s*|\s+и\s+)(?:на\s+)?{DAY_WORD})*[?.!]*", re.I)
CALENDAR_FOLLOWUP = re.compile(
    rf"(?:а\s+)?(?:на\s+)?(?P<day>0?[1-9]|[12][0-9]|3[01])(?:-го)?\s+"
    rf"(?P<month>числа|{'|'.join(MONTHS)})(?:\s+(?P<year>[0-9]{{4}})(?:\s+года)?)?\s*[?.!]*", re.I
)
WEATHER_QUERY = re.compile(r"\bпогод\w*\b", re.I)
NOW = re.compile(r"\bсейчас\b", re.I)
CITY_FOLLOWUP = re.compile(
    r"а\s+(?:в|во|на)\s+(?P<city>[^\W\d_]+(?:[- ][^\W\d_]+){0,2})\s*[?!.]*", re.I
)
DATE_WORD = re.compile(
    r"\b(?:и|сегодня|завтра|послезавтра|вчера|сейчас|утром|вечером|дн[её]м|ночью|"
    r"понедельник|вторник|среду|четверг|пятницу|субботу|воскресенье|через)\b", re.I
)
NUMBER_TOKEN = re.compile(r"(?:[+−-][ \u00a0]*)?\d+(?:[.,]\d+)?")
SPEED_UNIT = r"(?:м\s*/\s*с|км\s*/\s*ч|mph|kn|м|m)(?![\w/])"
WIND_VALUE = re.compile(
    rf"(?P<prefix>\bветер\s*(?:до\s+|около\s+|скоростью\s+|[—–:]\s*)?)"
    rf"(?P<value>{NUMBER_TOKEN.pattern})(?:[^\S\n]*(?P<unit>{SPEED_UNIT}))?", re.I
)
WIND_FACT = re.compile(rf"^(?:Ветер|Максимальная скорость ветра) — ({NUMBER_TOKEN.pattern}) ({SPEED_UNIT})$", re.M)
ABSOLUTE_DRY = re.compile(
    r"(?:(?:ни\s+)?дождя\s*[,]?\s*(?:ни|и)\s+снега|осадков|дождя|снега)\s+не будет\b", re.I
)
WATERPROOF_CLOTHING = re.compile(
    r"\b(?:water[-\s]?proof|водо[-\s]?(?:proof|пруф))\s+"
    r"(куртк[ауеи]|обувь|ботинки|плащ)\b", re.I
)
WATERPROOF_ADJECTIVES = {
    "куртка": "непромокаемая", "куртку": "непромокаемую",
    "куртке": "непромокаемой", "куртки": "непромокаемые",
    "обувь": "непромокаемую", "ботинки": "непромокаемые", "плащ": "непромокаемый",
}
MIXED_SCRIPT_WORD = re.compile(r"\b(?=[A-Za-zА-Яа-яЁё]*[A-Za-z])(?=[A-Za-zА-Яа-яЁё]*[А-Яа-яЁё])[A-Za-zА-Яа-яЁё]+\b")
FOREIGN_CLOTHING = re.compile(
    r"\b(?:water[-\s]?proof|wind[-\s]?proof|водопруф|ветропруф|jacket|raincoat|hoodie|sweater|boots|gloves|scarf|beanie)\b",
    re.I,
)
FOLLOWUP_WORDS = set(
    "а и ну там здесь какая какой какие сколько будет ли "
    "ожидается градус градуса градусов температура температуре температуру "
    "ветер ветра скорость дует дождь дождя снег снега осадки осадков или "
    "сильный сильная холодно тепло вообще скажи пожалуйста тогда".split()
)

ANSWER_SYSTEM = """Ты отвечаешь по-русски на конкретный вопрос о погоде. Ответь
естественно и коротко, обычно в 1–3 предложениях. Без приветствий, заголовков,
таблиц и списка полей. Не повторяй «сейчас» и полное название региона, когда
из разговора и так понятно о чём речь. Приложение укажет город и даты перед
прогнозом. Если дней несколько, укажи, к какому дню относится каждый показатель.
Для общего вопроса о погоде укажи температуру, условия и ветер, если они известны.
Для вопроса об одном показателе ответь по нему. Предыдущие реплики используй
для понимания вопроса, а погодные факты бери только из новых данных MCP.
Если спрашивают только об одежде, сразу дай совет. Если спрашивают про конкретные
вещи (например, можно ли без шарфа или без шапки), ответь про каждую из них,
учитывая фактическую погоду. Не пересказывай весь прогноз в ответ на такой вопрос.
Называй одежду обычными русскими словами: «непромокаемая куртка»,
«куртка с защитой от ветра», «тёплый свитер». Избегай английских слов,
транслита и слов из смеси русского и английского.
Погодные факты бери только из предоставленных данных MCP. Сохраняй числа,
знак и единицы измерения. Не придумывай ощущаемую температуру, длительность
прогулки, осадки или точность, которой нет в данных. Если нужных данных нет,
скажи об этом. Скорость ветра всегда указывай с полной единицей, например м/с.
Если прогноз сухой, скажи «По прогнозу осадков не ожидается» один раз.
О прогнозе и совете говори без категоричных обещаний."""

SYSTEM = """Ты определяешь параметры погодного запроса. Всегда выбери инструмент.
Для погоды и продолжений разговора выбирай get_weather_forecast. geocode_location
используй, если пользователь спрашивает именно о поиске населённого пункта.
Имена городов передавай в именительном падеже, желательно на русском. Регион
указывай только если его уточнил пользователь, в именительном падеже. Не угадывай
город. Для наследования городов из контекста передавай cities=[]. Если город
ещё неизвестен, допустим пустой список — приложение само попросит уточнение.
Если в вопросе несколько городов, передай их все в cities, даже если один
город упомянут до слова «погода», а другой после него.
В «А в Казани?» и ответе на уточнение города используй period.kind=keep,
если пользователь не задал новый период. «А завтра?» сохраняет город.
Период now для «сейчас» и текущей погоды. Для «сегодня» offset со строкой "0",
для «завтра» "1", для «послезавтра» "2", для «через неделю» "7".
Для нескольких дат передавай массив periods. Пример «на сегодня и завтра»:
periods=[{"kind":"offset","value":"0"},{"kind":"offset","value":"1"}].
Для «Какая сейчас погода в Екатеринбурге?» выбирай get_weather_forecast
с cities=[{"name":"Екатеринбург"}] и period={"kind":"now"}.
Для дня недели weekday со строкой "1" (понедельник) ... "7" (воскресенье).
Для точной даты date и YYYY-MM-DD. Для наследования периода — keep, это также
вариант по умолчанию, если период опущен. Передавай clothes/precipitation, если
просят одежду/осадки. Для «Какую одежду надеть?» передай clothes=true и
weather_summary=false, даже если в предыдущем ответе был прогноз. Для
«Какая погода и что надеть?» передай clothes=true и weather_summary=true.
Если пользователь уточняет город после вопроса, сохрани
прежний запрос об одежде и осадках из истории. Позавчера и другие исторические
запросы вне возможностей чата. При вопросах вне темы или существенной
неоднозначности выбери clarify. Для >5 городов выбери clarify too_many_cities.
Никогда не сообщай погодные данные самостоятельно."""


def metric_followup(text, context):
    if not context.get("cities"):
        return None
    words = set(re.findall(r"\w+", text.casefold()))
    if not words <= FOLLOWUP_WORDS:
        return None
    temperature = words & {"температура", "температуре", "температуру", "градус", "градуса", "градусов", "холодно", "тепло"}
    wind = words & {"ветер", "ветра", "дует"}
    precipitation = bool(words & {"дождь", "дождя", "снег", "снега", "осадки", "осадков"})
    requests = sum(map(bool, (temperature, wind, precipitation)))
    if not requests:
        return None
    metric = ("temperature" if temperature else "wind") if requests == 1 and not precipitation else None
    return ForecastInput(cities=[], metric=metric, precipitation=precipitation, weather_summary=requests > 1)


def day_followup(text, messages, context):
    stripped = text.strip().lower()
    calendar = CALENDAR_FOLLOWUP.fullmatch(stripped)
    if calendar:
        day = int(calendar["day"])
        month = calendar["month"]
        if month == "числа":
            if calendar["year"]:
                return None
            periods = [Period(kind="calendar_day", value=f"{day:02d}")]
        else:
            month_number = MONTHS.index(month) + 1
            month_day = f"{month_number:02d}-{day:02d}"
            periods = [Period(kind="date", value=f"{calendar['year']}-{month_day}")] if calendar["year"] else [
                Period(kind="calendar_day", value=month_day)
            ]
    elif DAY_FOLLOWUP.fullmatch(stripped):
        periods = [Period(kind="offset", value=RELATIVE_DAYS[word])
                   for word in dict.fromkeys(re.findall(DAY_WORD, stripped))]
    else:
        return None
    cities = []
    if not context.get("cities"):
        # Older conversations kept a successful city lookup only in the visible reply.
        if len(messages) < 2 or messages[-2]["role"] != "assistant":
            return None
        previous = messages[-2]["content"]
        match = re.match(r"^Найден город: ([^,\n.]+)", previous)
        if not match:
            return None
        cities = [City(name=match[1])]
    return ForecastInput(cities=cities, periods=periods)


def same_city_inflection(original, candidate):
    original_words = normalized(original).split()
    candidate_words = normalized(candidate).split()
    endings = re.compile(r"(?:ыми|ими|ого|его|ому|ему|ами|ями|ах|ях|ых|их|ая|яя|ое|ее|ые|ие|ый|ий|ой|ом|ем|ам|ям|[аеиёоуыюя])$")
    return (
        original_words != candidate_words
        and len(original_words) == len(candidate_words)
        and all(left == right or (
            len(endings.sub("", left).rstrip("ь")) >= 3
            and endings.sub("", left).rstrip("ь") == endings.sub("", right).rstrip("ь")
        ) for left, right in zip(original_words, candidate_words))
    )


def restore_periods(saved, messages):
    periods = [Period.model_validate(item) for item in saved]
    if not any(period.kind in {"offset", "weekday"} for period in periods):
        return periods
    # Older dialogs saved relative periods. Recover their dates only from a prior successful forecast.
    for previous, reply in reversed(list(zip(messages[:-1], messages[1:-1]))):
        if previous.get("role") != "user" or not previous.get("created_at"):
            continue
        for call in reply.get("diagnostics", {}).get("calls", []):
            if call.get("tool") != FORECAST or call.get("status") != "ok":
                continue
            try:
                data = unpack_result(call["result"])
                times = (data.get("daily") or {}).get("time") or []
                if not times:
                    continue
                anchor = local_date(call["arguments"], datetime.fromisoformat(previous["created_at"]))
                restored = [
                    period if period.kind == "now" else
                    Period(kind="date", value=requested_date(period, anchor).isoformat())
                    for period in periods
                ]
                if all(period.kind == "now" or period.value in times for period in restored):
                    return restored
            except (KeyError, ValueError, OverflowError, ServiceError):
                continue
        if any(call.get("tool") == FORECAST for call in reply.get("diagnostics", {}).get("calls", [])):
            break
    return periods


def answer_numbers(text):
    return {
        token.replace(" ", "").replace("\u00a0", "").replace("−", "-").replace(".", ",").lstrip("+")
        for token in NUMBER_TOKEN.findall(text)
    }


def check_weather_wording(answer, facts):
    answer = WATERPROOF_CLOTHING.sub(
        lambda match: f"{WATERPROOF_ADJECTIVES[match[1].lower()]} {match[1].lower()}", answer
    )
    if MIXED_SCRIPT_WORD.search(answer) or FOREIGN_CLOTHING.search(answer):
        raise ValueError("Unlocalized wording in generated answer")
    wind_units = {}
    for value, unit in WIND_FACT.findall(facts):
        wind_units.setdefault(frozenset(answer_numbers(value)), set()).add(unit)

    def retain_wind_unit(match):
        units = wind_units.get(frozenset(answer_numbers(match["value"])), set())
        supplied = re.sub(r"\s+", "", (match["unit"] or "").lower())
        if supplied in {"", "м", "m"} and len(units) == 1:
            supplied = next(iter(units))
        if supplied not in units:
            raise ValueError("Unverified wind speed or unit")
        return match["prefix"] + match["value"] + " " + supplied

    answer = WIND_VALUE.sub(retain_wind_unit, answer)
    if ABSOLUTE_DRY.search(answer):
        if "По прогнозу осадков не ожидается." not in facts:
            raise ValueError("Unverified dry forecast")
        if re.search(r"осадков не ожидается", answer, re.I):
            answer = re.sub(rf"(?<=[.!?])\s+{ABSOLUTE_DRY.pattern}[.!]?", "", answer, flags=re.I)
        answer = ABSOLUTE_DRY.sub("по прогнозу осадков не ожидается", answer)
        answer = re.sub(r"(^|[.!?]\s+)(по прогнозу)", lambda match: match[1] + "По прогнозу", answer)
    return answer


def tool_definition(name, description, parameters):
    return {"type": "function", "function": {
        "name": name, "description": description, "parameters": parameters.model_json_schema(),
    }}


def remote_arguments(tool, provided):
    schema = tool["inputSchema"]
    properties = schema["properties"]
    parameters = {key: value for key, value in provided.items() if key in properties}
    if any(key not in parameters for key in schema.get("required", [])):
        raise ServiceError("Схема MCP требует неизвестные приложению параметры.")
    for key, value in parameters.items():
        field = properties[key]
        if not isinstance(field, dict):
            continue
        if "enum" in field and value not in field["enum"]:
            raise ServiceError(f"Схема MCP не принимает значение параметра {key}.")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if value < field.get("minimum", value) or value > field.get("maximum", value):
                raise ServiceError(f"Параметр {key} вне диапазона схемы MCP.")
    return parameters


async def traced_call(mcp, catalog, name, supplied, city, diagnostics, parse, *, source):
    arguments = remote_arguments(catalog[name], supplied)
    city_fields = {"name"} if name == GEOCODE else {"latitude", "longitude"}
    if not city_fields <= arguments.keys():
        raise ServiceError("Схема MCP не содержит параметров местоположения.")
    trace = {"tool": name, "city": city, "arguments": arguments, "status": "error", "source": source}
    diagnostics["calls"].append(trace)
    start = perf_counter()
    try:
        trace["result"] = await mcp.call(name, arguments)
        parsed = parse(unpack_result(trace["result"]))
        trace["status"] = "ok"
        return parsed
    except ServiceError as exc:
        trace["error"] = str(exc)
        raise
    finally:
        trace["duration_ms"] = round((perf_counter() - start) * 1000)


class WeatherAgent:
    def __init__(self, mcp, llm):
        self.mcp = mcp
        self.llm = llm

    async def reply(self, messages, context):
        diagnostics = {"llm_count": 0, "calls": [], "status": "ok",
                       "tool_selection": {"source": "none", "proposed": []}}
        try:
            self.llm.check_config()
            catalog = await self.mcp.tools()
            text = messages[-1]["content"]
            followup = day_followup(text, messages, context) or metric_followup(text, context)
            if followup is not None:
                diagnostics["tool_selection"]["source"] = "context"
                return await self.forecast(catalog, [followup], context, diagnostics, messages)
            weather_question = bool(WEATHER_QUERY.search(text))
            forecast_tool = tool_definition(
                FORECAST, "Погода по всем городам из запроса и выбранным датам.", ForecastInput
            )
            tools = [forecast_tool]
            if not weather_question:
                tools.append(tool_definition(
                    GEOCODE, "Поиск населённого пункта по названию и региону. Для вопроса о погоде выбери get_weather_forecast.",
                    City,
                ))
            tools.append(tool_definition("clarify", "Задать уточняющий вопрос о запросе", ClarifyInput))
            prompt = [
                {"role": "system", "content": SYSTEM + "\nДата UTC: " + datetime.now(timezone.utc).date().isoformat()
                 + "\nКонтекст диалога: " + json.dumps(context, ensure_ascii=False)},
                *[
                    {"role": item["role"], "content": item["content"][:1000]}
                    for item in messages[-8:-1]
                ],
                {"role": "user", "content": messages[-1]["content"]},
            ]
            diagnostics["llm_count"] += 1
            calls, model = await self.llm.choose(prompt, tools)
            selection = {"source": "model", "model": model, "proposed": [
                {"tool": call["function"]["name"], "arguments": call["function"].get("arguments")}
                for call in calls
            ]}
            diagnostics["tool_selection"] = selection
            if weather_question and all(call["function"]["name"] != FORECAST for call in calls) and any(
                call["function"]["name"] == GEOCODE for call in calls
            ):
                diagnostics["llm_count"] += 1
                retry, retry_model = await self.llm.choose(prompt, [forecast_tool])
                selection["source"] = "corrected"
                selection["proposed"].extend(
                    {"tool": call["function"]["name"], "arguments": call["function"].get("arguments"), "model": retry_model}
                    for call in retry
                )
                calls = [call for call in retry if call["function"]["name"] == FORECAST]
            explicit_now = bool(weather_question and NOW.search(text))
            city_change = CITY_FOLLOWUP.fullmatch(text.strip())
            inherit_period = bool(
                (context.get("periods") or context.get("period"))
                and city_change and not DATE_WORD.search(city_change["city"])
            )
            for name in (FORECAST, GEOCODE, "clarify"):
                matching = [call["function"] for call in calls if call["function"]["name"] == name]
                if not matching:
                    continue
                if name == FORECAST:
                    requests = []
                    for call in matching:
                        parameters = json.loads(call["arguments"])
                        if isinstance(parameters, dict) and isinstance(parameters.get("period"), str):
                            parameters["period"] = json.loads(parameters["period"])
                        request = ForecastInput.model_validate(parameters)
                        if inherit_period:
                            named_cities = [
                                city for city in request.cities
                                if normalized(city.name) == normalized(city_change["city"])
                                or same_city_inflection(city_change["city"], city.name)
                            ]
                            if len(named_cities) == 1:
                                if request.cities != named_cities:
                                    selection["source"] = "corrected"
                                request.cities = named_cities
                            else:
                                city = await self.resolve_city_mention(city_change["city"], diagnostics)
                                if city is None:
                                    raise ServiceError("Не удалось определить город. Уточните название.")
                                selection["source"] = "corrected"
                                request.cities = [city]
                        if inherit_period and (request.periods or request.period.kind != "keep"):
                            selection["source"] = "corrected"
                            request.periods = []
                            request.period = Period(kind="keep")
                        elif explicit_now and not request.periods and request.period.kind == "keep":
                            request.period = Period(kind="now")
                        requests.append(request)
                    return await self.forecast(catalog, requests, context, diagnostics, messages)
                arguments = matching[0]["arguments"]
                if name == GEOCODE:
                    parameters = json.loads(arguments)
                    if isinstance(parameters, dict):
                        # The MCP lookup limit is chosen by the app so city ambiguity can be checked.
                        parameters.pop("count", None)
                    city = City.model_validate(parameters)
                    if explicit_now or inherit_period:
                        selection["source"] = "corrected"
                        request = ForecastInput(cities=[city], period=Period(kind="now" if explicit_now else "keep"))
                        return await self.forecast(catalog, [request], context, diagnostics, messages)
                    result = await self.geocode(catalog, city, diagnostics, source="model")
                    context = {**context, "cities": [city.model_copy(update={"name": result["name"]}).model_dump()]}
                    return f"Найден город: {location_label(result)}. На какую дату посмотреть погоду?", context, diagnostics
                reason = ClarifyInput.model_validate_json(arguments).reason
                if reason == "city" and inherit_period:
                    city = await self.resolve_city_mention(city_change["city"], diagnostics)
                    if city is not None:
                        selection["source"] = "corrected"
                        return await self.forecast(
                            catalog, [ForecastInput(cities=[city])], context, diagnostics, messages
                        )
                return CLARIFICATIONS[reason], context, diagnostics
            raise ServiceError("Модель не выбрала доступный погодный инструмент.")
        except ServiceError as exc:
            diagnostics.update(status="error", error=str(exc))
            return str(exc), context, diagnostics
        except (ValidationError, TypeError, KeyError, json.JSONDecodeError):
            error = "Не удалось уточнить параметры запроса. Укажите город и период ещё раз."
            diagnostics.update(status="error", error=error)
            return error, context, diagnostics

    async def resolve_city_mention(self, mention, diagnostics):
        diagnostics["llm_count"] += 1
        try:
            calls, model = await self.llm.choose(
                [
                    {"role": "system", "content": "Извлеки название города в именительном падеже. Не меняй город и не угадывай регион."},
                    {"role": "user", "content": mention},
                ],
                [tool_definition(GEOCODE, "Название города и, если указан, регион.", City)],
            )
            for call in calls:
                function = call["function"]
                if function["name"] == GEOCODE:
                    diagnostics["tool_selection"]["proposed"].append(
                        {"tool": GEOCODE, "arguments": function["arguments"], "model": model}
                    )
                    return City.model_validate_json(function["arguments"])
        except (ServiceError, ValidationError, TypeError, KeyError):
            pass
        return None

    async def geocode(self, catalog, city, diagnostics, *, source):
        try:
            return await self.lookup_city(catalog, city, diagnostics, source=source)
        except LocationNotFound:
            candidate = await self.resolve_city_mention(city.name, diagnostics)
            if candidate is None or not same_city_inflection(city.name, candidate.name):
                raise
            corrected = city.model_copy(update={"name": candidate.name})
            return await self.lookup_city(catalog, corrected, diagnostics, source="corrected")

    async def lookup_city(self, catalog, city, diagnostics, *, source):
        return await traced_call(
            self.mcp, catalog, GEOCODE,
            {"name": city.name, "count": 10, "language": "ru"}, city.name, diagnostics,
            lambda data: choose_location(data, city), source=source,
        )

    async def forecast(self, catalog, requests, context, diagnostics, messages):
        jobs = {}
        for request in requests[:5]:
            cities = request.cities or [City.model_validate(city) for city in context.get("cities", [])]
            periods = request.periods or [request.period]
            if len(periods) == 1 and periods[0].kind == "keep":
                saved = context.get("periods") or [context.get("period", {"kind": "now"})]
                periods = restore_periods(saved, messages)
            for city in cities:
                _, chosen, _ = jobs.setdefault((city.name.casefold(), city.region.casefold()), (city, [], request))
                for period in periods:
                    if period.kind != "keep" and period not in chosen:
                        chosen.append(period)
        if not jobs:
            pending = requests[0].periods or [requests[0].period]
            if pending[0].kind != "keep":
                context = {**context, "period": pending[0].model_dump(),
                           "periods": [item.model_dump() for item in pending]}
            return CLARIFICATIONS["city"], context, diagnostics
        if len(jobs) > 5:
            return CLARIFICATIONS["too_many_cities"], context, diagnostics
        replies = await asyncio.gather(*[
            self.city_forecast(catalog, city, chosen[:5], request, diagnostics)
            for city, chosen, request in jobs.values()
        ])
        confirmed = [resolved.model_dump() for _, resolved, _, _ in replies if resolved is not None]
        selected = next((periods for _, _, facts, periods in replies if facts is not None), None)
        if selected is None:
            selected = next((periods for _, _, _, periods in replies if periods), [])
        if selected:
            context = {**context, "period": selected[0], "periods": selected}
        if confirmed:
            context = {**context, "cities": confirmed}
        failures = sum(facts is None for _, _, facts, _ in replies)
        fallback = "\n\n".join(text for text, _, _, _ in replies)
        if failures:
            diagnostics["status"] = "partial" if failures < len(replies) else "error"
            return fallback, context, diagnostics
        facts = "\n\n".join(facts for _, _, facts, _ in replies)
        if len(replies) > 1:
            return fallback, context, diagnostics
        answer = await self.compose_answer(messages, facts, fallback, diagnostics)
        return answer, context, diagnostics

    async def compose_answer(self, messages, facts, fallback, diagnostics):
        prompt = [
            {"role": "system", "content": ANSWER_SYSTEM},
            {"role": "user", "content": json.dumps(
                {"вопрос": messages[-1]["content"], "данные MCP": facts,
                 "предыдущие реплики": [
                     {"role": item["role"], "content": item["content"][:1000]}
                     for item in messages[-5:-1]
                 ]}, ensure_ascii=False
            )},
        ]
        diagnostics["llm_count"] += 1
        try:
            answer = await self.llm.write_answer(prompt)
            answer = check_weather_wording(answer, facts)
            if len(answer) <= 1500 and answer_numbers(answer) <= answer_numbers(facts):
                dated = [block.splitlines()[0] for block in facts.split("\n\n")]
                dated = [title for title in dated if not title.endswith(" · сейчас")]
                return "\n".join([*dated, "", answer]) if dated else answer
        except (ServiceError, ValueError):
            pass
        return fallback

    async def city_forecast(self, catalog, city, periods, request, diagnostics):
        resolved = None
        label = city.name
        selected = []
        try:
            origin = diagnostics["tool_selection"]["source"]
            location = await self.geocode(catalog, city, diagnostics, source="dependency")
            resolved = city.model_copy(update={"name": location["name"]})
            label = location_label(location)
            arguments = {
                "latitude": location["latitude"], "longitude": location["longitude"],
                "timezone": location.get("timezone") or "auto",
                "temperature_unit": "celsius", "wind_speed_unit": "ms",
            }
            periods = periods or [Period(kind="now")]
            days = [None] if any(period.kind == "now" for period in periods) else []
            daily_periods = [period for period in periods if period.kind != "now"]
            arguments.update(current_weather=bool(days), forecast_days=1)
            if daily_periods:
                today = local_date(location)
                try:
                    dates = sorted({requested_date(period, today) for period in daily_periods})
                except OverflowError as exc:
                    raise ServiceError("Дата выходит за пределы прогноза.") from exc
                days.extend(dates)
                selected = [Period(kind="date", value=day.isoformat()).model_dump() if day else
                            Period(kind="now").model_dump() for day in days]
                for day in dates:
                    if not 0 <= (day - today).days < 16:
                        raise ServiceError(f"Дата {date_label(day)} за пределами прогноза MCP на 16 дней.")
                arguments.update(daily=DAILY_FIELDS, forecast_days=(dates[-1] - today).days + 1)
            else:
                selected = [Period(kind="now").model_dump()]
            summary = request.weather_summary
            if summary is None:
                summary = not (request.clothes or request.precipitation)
            reports = await traced_call(
                self.mcp, catalog, FORECAST, arguments, label, diagnostics,
                lambda data: self.describe_forecast(data, label, days, arguments["timezone"], request, summary),
                source=origin,
            )
            answer, facts = zip(*reports)
            return "\n\n".join(answer), resolved, "\n\n".join(facts), selected
        except ServiceError as exc:
            text = str(exc)
            return (f"{label} · {text}" if resolved else text), resolved, None, selected

    @staticmethod
    def describe_forecast(data, label, days, timezone_name, request, summary):
        returned_zone = data.get("timezone")
        dated = [day for day in days if day]
        if dated and returned_zone and timezone_name != returned_zone:
            dates = ", ".join(date_label(day) for day in dated)
            raise ServiceError(f"Не удалось подтвердить прогноз на {dates}: часовой пояс ответа MCP отличается.")
        return [
            describe(data, label, day, clothes=request.clothes, precipitation=request.precipitation,
                     weather_summary=summary, metric=request.metric)
            for day in days
        ]
