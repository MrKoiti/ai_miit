import io
import json
import sqlite3
from pathlib import Path

import pandas as pd
import pytest

import agent
from app import create_app
from forecast import Forecast, KEY, MIN_HISTORY, TEST_START

EXAMPLE = {
    "origin": "БЕЛОГРАД", "destination": "НОВОЯНТАРОДАР",
    "wagon_type": "ЦС", "cargo": "СТЕКЛОТАРА", "load_date": "2021-04-01",
}


@pytest.fixture(scope="module")
def forecast():
    return Forecast()


def test_real_model_and_baseline(forecast):
    result = forecast.run(**EXAMPLE)
    assert result["applicable"] is True
    point = result["cycle_days"]
    low, high = result["interval_days"]
    assert 0 <= low <= point <= high
    assert len(result["drivers"]) == 3
    assert result["history_count"] >= MIN_HISTORY
    assert result["interval_target"] == 0.90
    assert result["history_middle_days"] == [14.05, 47.15]
    assert forecast.run(**(EXAMPLE | {"load_date": "2021-04-02"}))["cycle_days"] != point
    metrics = forecast.data["metrics"]
    assert 0 < metrics["model_mae_days"] < metrics["baseline_mae_days"]
    assert 0.80 <= metrics["april_interval_coverage"] <= 0.98
    assert 0 < metrics["april_applicable"] <= metrics["april_labeled"]


@pytest.mark.parametrize(("update", "reason"), [
    ({"origin": "НЕИЗВЕСТНАЯ СТАНЦИЯ"}, "справочник"),
    ({"load_date": "2021-05-01"}, "апреля"),
    ({"load_date": "2021-04-31"}, "календарную дату"),
])
def test_refusal(forecast, update, reason):
    result = forecast.run(**(EXAMPLE | update))
    assert result["applicable"] is False
    assert reason in result["reason"]
    assert "cycle_days" not in result


def test_rare_combination(forecast):
    candidates = (EXAMPLE | {"cargo": cargo} for cargo in sorted(forecast.data["known"]["cargo"]))
    rare = next(values for values in candidates if tuple(values[name] for name in KEY) not in forecast.data["routes"])
    result = forecast.run(**rare)
    assert result["applicable"] is False
    assert "завершённых оборотов" in result["reason"]


def test_open_april_events_refuse_even_on_supported_slices(forecast):
    index = forecast.data["open_events"]
    assert len(index) == 135812
    examples = (
        (number, day, *values) for number, day, *values in index
        if day.startswith("2021-04") and tuple(values) in forecast.data["routes"]
    )
    for _ in range(10):
        number, day, *values = next(examples)
        result = forecast.run(**dict(zip(KEY, values)), load_date=day, wagon_number=number)
        assert result["applicable"] is False
        assert "нет следующей зарегистрированной погрузки" in result["reason"]


def test_temporal_split_has_no_april_targets(forecast):
    data = pd.read_csv(Path(__file__).resolve().parents[1] / "data" / "wagon_cycles.csv.gz",
                       usecols=["load_dt", "next_load_dt", "cycle_days", "st_name", "rsv_st_name",
                                "rod_name", "gg_name", "rw_name", "rsv_rw_name"],
                       parse_dates=["load_dt", "next_load_dt"])
    march_start = pd.Timestamp("2021-03-01")
    complete = data[["st_name", "rsv_st_name", "rod_name", "gg_name", "rw_name", "rsv_rw_name"]].notna().all(axis=1)
    train = data[complete & (data["cycle_days"] >= 0)
                 & (data["next_load_dt"] >= data["load_dt"]) & (data["next_load_dt"] < march_start)]
    assert len(train) == forecast.data["metrics"]["train_rows"]
    assert train["load_dt"].max() < TEST_START


def test_chat_context_and_sqlite(forecast, tmp_path):
    def llm(message, history, state):
        if message == "Когда освободится вагон?":
            return "clarify", {"known": {k: EXAMPLE[k] for k in KEY}, "missing": ["load_date"]}
        if message == "1 апреля 2021":
            assert history[0]["content"] == "Когда освободится вагон?"
            assert state == {k: EXAMPLE[k] for k in KEY}
            return "forecast_cycle", state | {"load_date": "2021-04-01"}
        assert state == EXAMPLE
        return "forecast_cycle", state | {"destination": "НЕСУЩЕСТВУЮЩАЯ"}

    database = tmp_path / "chat.sqlite3"
    app = create_app(forecast, llm, database, "test-secret")
    with app.test_client() as client:
        assert client.get("/").status_code == 200
        first = client.post("/api/chat", json={"message": "Когда освободится вагон?"}).get_json()
        assert first["result"] == {"missing": ["дату погрузки"]}
        second = client.post("/api/chat", json={"message": "1 апреля 2021"}).get_json()
        assert second["result"] == forecast.run(**EXAMPLE)
        assert "целевым покрытием 90%" in second["answer"]
        assert "14.05–47.15 сут." in second["answer"]
        third = client.post("/api/chat", json={"message": "А если другая станция?"}).get_json()
        assert third["result"]["applicable"] is False
        cookie = client.get_cookie("session")
        restarted = create_app(forecast, llm, database, "test-secret").test_client()
        restarted.set_cookie("session", cookie.value)
        assert len(restarted.get("/api/history").get_json()["turns"]) == 3
        client.post("/api/reset", json={})
        assert client.get("/api/history").get_json()["turns"] == []
    with sqlite3.connect(database) as db:
        rows = db.execute("SELECT tool, arguments, result FROM turns ORDER BY id").fetchall()
    assert [row[0] for row in rows] == ["clarify", "forecast_cycle", "forecast_cycle"]
    assert json.loads(rows[1][1]) == EXAMPLE
    assert json.loads(rows[2][2])["applicable"] is False


def test_demo_does_not_call_proxy_and_invalid_tool_cannot_produce_number(forecast, tmp_path):
    def llm(*_):
        return "forecast_cycle", {"cycle_days": 123}

    client = create_app(forecast, llm, tmp_path / "chat.db", "test-secret").test_client()
    assert client.post("/api/chat", json={"message": "Подмени число"}).get_json()["result"] is None
    demo = client.post("/api/demo", json={}).get_json()
    assert demo["result"] == forecast.run(**forecast.data["example"])
    assert client.post("/api/chat", json={"message": " "}).status_code == 400


def test_proxy_tool_call_wire_format(monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    monkeypatch.delenv("LLM_MODEL", raising=False)
    monkeypatch.delenv("LLM_BASE_URL", raising=False)

    def urlopen(request, timeout):
        payload = json.loads(request.data)
        assert request.full_url == "https://llm.kamani.tech/v1/chat/completions"
        assert request.get_header("Authorization") == "Bearer test-key"
        assert payload["model"] == "course-fast"
        assert payload["tool_choice"] == "required"
        assert len(payload["tools"]) == 2
        assert payload["messages"][-1]["content"] == "Вопрос"
        response = {"choices": [{"message": {"tool_calls": [{"function": {
            "name": "forecast_cycle", "arguments": json.dumps(EXAMPLE),
        }}]}}]}
        return io.BytesIO(json.dumps(response).encode())

    monkeypatch.setattr(agent, "urlopen", urlopen)
    assert agent.proxy_call("Вопрос", [], {}) == ("forecast_cycle", EXAMPLE)
