from .. import ha_client
from ..config import ENTITY_ID_SCHEMA, is_valid_entity_id
from .registry import ToolContext, tool


@tool(
    "get_weather",
    "Повернути поточну зовнішню температуру, погодні умови та прогноз weather-сутності. Використовуй для питань про погоду, не для заданої температури термостата. Тип прогнозу: hourly (за замовчуванням), daily або twice_daily.",
    {
        "entity_id": {**ENTITY_ID_SCHEMA},
        "forecast_type": {
            "type": "string",
            "enum": ["hourly", "daily", "twice_daily"],
            "default": "hourly",
        },
    },
    ["entity_id"],
)
def get_weather(
    entity_id: str,
    forecast_type: str = "hourly",
    *,
    context: ToolContext,
) -> dict:
    if not is_valid_entity_id(entity_id) or not entity_id.startswith("weather."):
        return {"error": "потрібен коректний entity_id домену weather"}

    current_state = ha_client.get_state(context.settings, entity_id)
    if current_state is None:
        weather_states = [
            state
            for state in ha_client.get_states(context.settings)
            if state["entity_id"].startswith("weather.")
        ]
        if len(weather_states) == 1:
            current_state = weather_states[0]
            entity_id = current_state["entity_id"]
        elif not weather_states:
            return {
                "error_code": "weather_entity_not_found",
                "error": "У Home Assistant не знайдено погодних сутностей.",
            }
        else:
            return {
                "error_code": "weather_entity_ambiguous",
                "error": "Знайдено кілька погодних сутностей; потрібно вибрати одну.",
                "entities": [
                    {
                        "entity_id": state["entity_id"],
                        "name": (state.get("attributes") or {}).get("friendly_name"),
                    }
                    for state in weather_states[:20]
                ],
                "truncated": len(weather_states) > 20,
            }
    attributes = current_state.get("attributes", {})
    current_fields = (
        "temperature",
        "temperature_unit",
        "apparent_temperature",
        "humidity",
        "pressure",
        "pressure_unit",
        "wind_speed",
        "wind_speed_unit",
        "precipitation",
        "precipitation_unit",
    )

    response_data = ha_client.call_service(
        context.settings,
        "weather",
        "get_forecasts",
        {"entity_id": entity_id, "type": forecast_type},
        return_response=True,
    )
    service_response = (
        response_data.get("service_response") if isinstance(response_data, dict) else None
    )
    entity_response = (
        service_response.get(entity_id) if isinstance(service_response, dict) else None
    )
    forecast = entity_response.get("forecast") if isinstance(entity_response, dict) else None
    if not isinstance(forecast, list):
        return {"error": "Home Assistant не повернув прогноз для цієї сутності"}

    forecast_fields = (
        "datetime",
        "condition",
        "temperature",
        "templow",
        "apparent_temperature",
        "precipitation",
        "precipitation_probability",
        "wind_speed",
        "humidity",
    )
    forecast_items = [
        {key: item[key] for key in forecast_fields if key in item}
        for item in forecast
        if isinstance(item, dict)
    ]
    return {
        "entity_id": entity_id,
        "condition": current_state.get("state"),
        "current": {key: attributes[key] for key in current_fields if key in attributes},
        "forecast_type": forecast_type,
        "forecast": forecast_items[:12],
        "truncated": len(forecast_items) > 12,
    }
