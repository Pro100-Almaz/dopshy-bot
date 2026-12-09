from chat.system_prompts.sp_1 import get_data_extract_prompt
from chat.tools.arena_tools import EXTRACT_DATA_LLM
from handlers import extractor


def test_schema_has_duration():
    p = EXTRACT_DATA_LLM["function"]["parameters"]
    assert p["properties"]["duration_minutes"]["type"] == ["integer", "null"]
    assert "duration_minutes" in p["required"]  # strict mode requires every key


def test_empty_result_has_duration(monkeypatch):
    def boom(**kwargs):
        raise RuntimeError()
    monkeypatch.setattr(extractor.client.chat.completions, "create", boom)
    assert extractor.extract_booking_details([], "x")["duration_minutes"] is None


def test_prompt_has_weekday():
    days = ("понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье")
    assert any(w in get_data_extract_prompt() for w in days)


def test_schema_has_ampm_flag(monkeypatch):
    p = EXTRACT_DATA_LLM["function"]["parameters"]
    assert p["properties"]["time_ampm_ambiguous"]["type"] == "boolean"
    assert "time_ampm_ambiguous" in p["required"]
    monkeypatch.setattr(extractor.client.chat.completions, "create",
                        lambda **kw: (_ for _ in ()).throw(RuntimeError()))
    assert extractor.extract_booking_details([], "x")["time_ampm_ambiguous"] is False
