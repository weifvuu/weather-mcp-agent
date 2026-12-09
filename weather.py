import re
from datetime import date, datetime, timedelta, timezone
from calendar import monthrange
from math import isfinite
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from services import ServiceError


WEATHER_CODES = {
    0: "ясно", 1: "преимущественно ясно", 2: "переменная облачность", 3: "пасмурно",
    45: "туман", 48: "туман с изморозью", 51: "слабая морось", 53: "морось",
    55: "сильная морось", 56: "ледяная морось", 57: "ледяная морось",
    61: "слабый дождь", 63: "дождь", 65: "сильный дождь",
    66: "ледяной дождь", 67: "ледяной дождь", 71: "слабый снег", 73: "снег",
    75: "сильный снег", 77: "снежные зёрна", 80: "небольшой ливень", 81: "ливень",
    82: "сильный ливень", 85: "снегопад", 86: "сильный снегопад",
    95: "гроза", 96: "гроза с градом", 99: "сильная гроза с градом",
}
RAIN_CODES = {51, 53, 55, 56, 57, 61, 63, 65, 66, 67, 80, 81, 82}
SNOW_CODES = {71, 73, 75, 77, 85, 86}
DRY_CODES = {0, 1, 2, 3, 45, 48}
MONTHS = (
    "января", "февраля", "марта", "апреля", "мая", "июня", "июля",
    "августа", "сентября", "октября", "ноября", "декабря",
)
DAILY_FIELDS = (
    "temperature_2m_min,temperature_2m_max,weather_code,"
    "wind_speed_10m_max,rain_sum,showers_sum,snowfall_sum,precipitation_probability_max"
)


def number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value)


def normalized(value):
    return re.sub(r"[\W_]+", " ", str(value or "").casefold().replace("ё", "е")).strip()


class LocationNotFound(ServiceError):
    pass


def choose_location(payload, city):
    rows = payload.get("results")
    if rows is None or rows == []:
        raise LocationNotFound(f"{city.name}: город не найден. Уточните название или регион.")
    if not isinstance(rows, list):
        raise ServiceError(f"{city.name}: MCP вернул неподдерживаемый результат поиска.")
    candidates = [
        row for row in rows
        if isinstance(row, dict) and isinstance(row.get("name"), str)
        and number(row.get("latitude")) and -90 <= row["latitude"] <= 90
        and number(row.get("longitude")) and -180 <= row["longitude"] <= 180
    ]
    if city.region:
        hint = normalized(city.region)
        parts = hint.split()
        candidates = [
            row for row in candidates
            if all(part in normalized(" ".join(
                str(row.get(key) or "") for key in ("admin1", "admin2", "country", "country_code")
            )).split() for part in parts)
        ]
    if not candidates:
        raise ServiceError(f"{city.name}: подходящий город не найден. Уточните название или регион.")
    exact = [row for row in candidates if normalized(row["name"]) == normalized(city.name)]
    if not exact:
        location = candidates[0]
        raise ServiceError(
            f"Для «{city.name}» MCP предлагает {location_label(location)}. Это нужный город?"
        )
    if len(exact) == 1:
        return exact[0]
    ranked = sorted(exact, key=population, reverse=True)
    if not city.region and population(ranked[0]) >= max(100_000, 20 * population(ranked[1])):
        return ranked[0]
    options = " / ".join(dict.fromkeys(location_label(row) for row in ranked[:4]))
    raise ServiceError(f"Какой город вы имели в виду? {options}.")


def population(row):
    value = row.get("population")
    return value if number(value) and value > 0 else 0


def location_label(row):
    names = (row["name"], row.get("admin1"), row.get("country"))
    return ", ".join(dict.fromkeys(str(name) for name in names if name))


def local_date(location, now=None):
    try:
        zone = ZoneInfo(location.get("timezone") or "")
    except (ZoneInfoNotFoundError, ValueError, TypeError) as exc:
        raise ServiceError("MCP не указал часовой пояс города для расчёта даты.") from exc
    return (now or datetime.now(timezone.utc)).astimezone(zone).date()


def requested_date(period, today):
    value = period.value
    if period.kind == "offset":
        return today + timedelta(days=int(value))
    if period.kind == "weekday":
        return today + timedelta(days=(int(value) - today.isoweekday()) % 7)
    if period.kind == "calendar_day":
        if "-" in value:
            month, day = map(int, value.split("-"))
            year = today.year + ((month, day) < (today.month, today.day))
            if day > monthrange(year, month)[1]:
                raise ServiceError("Такой даты в календаре нет.")
            return date(year, month, day)
        day = int(value)
        for offset in range(3):
            year, month = divmod(today.year * 12 + today.month - 1 + offset, 12)
            month += 1
            if day <= monthrange(year, month)[1] and (offset or day >= today.day):
                return date(year, month, day)
    return date.fromisoformat(value)


def fmt(value):
    return f"{value:g}".replace(".", ",")


def date_label(day):
    return f"{day.day} {MONTHS[day.month - 1]} {day.year}"


def daily_values(data, day):
    daily = data.get("daily")
    times = daily.get("time") if isinstance(daily, dict) else None
    if not isinstance(times, list) or not times:
        raise ServiceError("MCP не вернул данные дневного прогноза.")
    if day.isoformat() not in times:
        raise ServiceError(f"В ответе MCP нет прогноза на {date_label(day)}.")
    index = times.index(day.isoformat())
    return {
        key: values[index] for key, values in daily.items()
        if key != "time" and isinstance(values, list) and index < len(values)
    }


def describe(data, label, day, *, clothes, precipitation, weather_summary, metric=None):
    if day:
        values = daily_values(data, day)
        units = data.get("daily_units") or {}
        title = f"{label} · {date_label(day)}"
        temperature_fields = ("temperature_2m_min", "temperature_2m_max")
        wind_fields = ("wind_speed_10m_max",)
    else:
        values = data.get("current_weather") or data.get("current")
        units = data.get("current_weather_units") or data.get("current_units") or {}
        title = f"{label} · сейчас"
        temperature_fields = ("temperature", "temperature_2m")
        wind_fields = ("windspeed", "wind_speed_10m")
    if not isinstance(values, dict):
        raise ServiceError("MCP не вернул данные для выбранного периода.")
    if not isinstance(units, dict):
        units = {}
    temperatures = [key for key in temperature_fields if number(values.get(key))]
    wind = next((key for key in wind_fields if number(values.get(key))), None)
    raw_code = values.get("weather_code", values.get("weathercode"))
    code = raw_code if number(raw_code) else None
    conditions = WEATHER_CODES.get(code)
    rain = positive_fields(values, ("rain_sum", "showers_sum", "rain", "showers"), RAIN_CODES, code, day)
    snow = positive_fields(values, ("snowfall_sum", "snowfall"), SNOW_CODES, code, day)
    chance = values.get("precipitation_probability_max")
    if not any((temperatures, wind, conditions, rain is not None, snow is not None, number(chance))):
        raise ServiceError("MCP не вернул погодных показателей для выбранного периода.")

    weather_lines = []
    if temperatures:
        text = " / ".join(display_value(values[key], units.get(key) or "°C") for key in temperatures)
        if day:
            temperature_label = "Температура, мин. / макс." if len(temperatures) == 2 else (
                "Минимум" if temperatures[0].endswith("_min") else "Максимум"
            )
        else:
            temperature_label = "Температура"
        weather_lines.append(f"{temperature_label} — {text}")
    else:
        weather_lines.append("Температура — нет данных")
    weather_lines.append(f"Условия — {conditions or 'нет данных'}")
    if wind:
        wind_label = "Максимальная скорость ветра" if day else "Ветер"
        wind_unit = units.get(wind) or "м/с"
        if wind_unit in {"м", "m"}:
            wind_unit = "м/с"
        weather_lines.append(f"{wind_label} — {display_value(values[wind], wind_unit)}")
    else:
        weather_lines.append("Ветер — нет данных")
    if day and rain is False and snow is False:
        rain_lines = ["По прогнозу осадков не ожидается."]
    else:
        rain_lines = [f"Дождь — {precipitation_text(rain, day)}. Снег — {precipitation_text(snow, day)}."]
    if number(chance):
        rain_lines.append(f"Максимальная вероятность осадков — {fmt(chance)} %")
    lines = [title if day else label]
    if metric:
        lines.append(weather_lines[0] if metric == "temperature" else weather_lines[-1])
    elif weather_summary or not (clothes or precipitation):
        lines.extend(weather_lines)
    if precipitation:
        lines.extend(rain_lines)
    if clothes:
        temp = values[temperatures[0]] if temperatures else None
        if temperatures and units.get(temperatures[0]) in {"°F", "F", "fahrenheit"}:
            temp = (temp - 32) * 5 / 9
        wind_speed = values[wind] if wind else 0
        if wind and units.get(wind) in {"km/h", "kmh", "км/ч"}:
            wind_speed /= 3.6
        lines.append(clothing_tip(temp, wind_speed, rain, snow, chance))
    return "\n".join(lines), "\n".join([title, *weather_lines, *rain_lines])


def display_value(value, unit):
    localized = {"km/h": "км/ч", "kmh": "км/ч", "m/s": "м/с", "ms": "м/с"}
    return f"{fmt(value)} {localized.get(unit, unit)}"


def positive_fields(values, keys, wet_codes, code, day):
    amounts = [values[key] for key in keys if number(values.get(key))]
    if code in wet_codes or any(amount > 0 for amount in amounts):
        return True
    if amounts and all(number(values.get(key)) for key in keys if key.endswith("_sum")) and day:
        return False
    if amounts and not day:
        return False
    # Current conditions often expose only a weather code.
    if not day and code in DRY_CODES | RAIN_CODES | SNOW_CODES:
        return False
    return None


def precipitation_text(value, day):
    if value is None:
        return "нет данных"
    if day:
        return "есть в прогнозе" if value else "не указан в прогнозе"
    return "идёт" if value else "не указан в текущих данных"


def clothing_tip(temperature, wind, rain, snow, chance):
    tips = []
    if temperature is not None:
        if temperature < 0:
            tips.append("тёплая куртка, шапка и перчатки")
        elif temperature < 12:
            tips.append("куртка и дополнительный слой")
        elif temperature < 20:
            tips.append("лёгкая куртка или свитер")
        else:
            tips.append("лёгкая одежда")
    if wind >= 8:
        tips.append("верхний слой с защитой от ветра")
    if rain or (number(chance) and chance >= 60 and not snow):
        tips.append("дождевик или зонт")
    if snow:
        tips.append("непромокаемая обувь")
    return "Что надеть — " + (", ".join(tips) if tips else "данных для совета недостаточно") + "."
