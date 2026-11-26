"""Train and serve the wagon turnaround model."""
from datetime import date
from itertools import combinations
from math import ceil, comb
from pathlib import Path
import json
import os
import tempfile

import joblib
import numpy as np
import pandas as pd
from sklearn.compose import ColumnTransformer
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import TargetEncoder
from threadpoolctl import threadpool_limits

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data" / "wagon_cycles.csv.gz"
ARTIFACT = ROOT / "artifacts" / "forecast.joblib"
CAL_START = pd.Timestamp("2021-03-01")
TEST_START = pd.Timestamp("2021-04-01")
TEST_END = pd.Timestamp("2021-05-01")
MIN_HISTORY = 5
COVERAGE = 0.90
KEY = ["origin", "destination", "wagon_type", "cargo"]
ROADS = ["origin_road", "destination_road"]
CATEGORIES = KEY + ROADS
FEATURES = CATEGORIES + ["weekday"]
# Keep station and its associated railway together when explaining a prediction.
GROUPS = [
    ("Станция и дорога погрузки", [0, 4]),
    ("Станция и дорога назначения", [1, 5]),
    ("Род вагона", [2]),
    ("Группа груза", [3]),
    ("День недели", [6]),
]
LABELS = dict(zip(KEY, ["станцию погрузки", "станцию назначения", "род вагона", "группу груза"]))
WEEKDAYS = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
WAGON_ALIASES = {"ПОЛУВАГОН": "ПВ", "ПЛАТФОРМА": "ПЛ", "КРЫТЫЙ ВАГОН": "КР", "ЦИСТЕРНА": "ЦС"}
SOURCE_NAMES = dict(zip(
    ["st_name", "rsv_st_name", "rod_name", "gg_name", "rw_name", "rsv_rw_name"],
    CATEGORIES,
))


def normalize(value):
    return " ".join(value.upper().replace("Ё", "Е").split())


def load_data(path):
    frame = pd.read_csv(path, usecols=[*SOURCE_NAMES, "wagnum", "load_dt", "next_load_dt", "cycle_days"],
                        dtype={"wagnum": str}, parse_dates=["load_dt", "next_load_dt"])
    frame = frame.rename(columns=SOURCE_NAMES)
    for column in CATEGORIES:
        frame[column] = frame[column].fillna("").map(normalize)
    frame["weekday"] = frame["load_dt"].dt.dayofweek
    return frame


def eligibility(history, train):
    counts = history.groupby(CATEGORIES).size()
    trained = set(train[KEY].itertuples(index=False, name=None))
    routes = {}
    for key, rows in counts.groupby(level=KEY):
        if key in trained and len(rows) == 1 and rows.iloc[0] >= MIN_HISTORY:
            routes[key] = (tuple(rows.index[0][-2:]), int(rows.iloc[0]))
    return routes


def supported(frame, routes):
    mask = [key in routes and routes[key][0] == roads
            for key, roads in zip(frame[KEY].itertuples(index=False, name=None),
                                  frame[ROADS].itertuples(index=False, name=None))]
    return frame.loc[mask]


def predict(model, frame):
    with threadpool_limits(limits=1, user_api="openmp"):
        return np.maximum(model.predict(frame[FEATURES]), 0)


def interval_scale(prediction):
    return np.sqrt(1 + prediction)


def train(data_path=DATA, artifact=ARTIFACT):
    data = load_data(data_path)
    complete = data[data[CATEGORIES].ne("").all(axis=1)]
    labeled = complete[complete["cycle_days"].notna() & (complete["cycle_days"] >= 0)
                       & (complete["next_load_dt"] >= complete["load_dt"])]
    train_rows = labeled[labeled["next_load_dt"] < CAL_START]
    history = labeled[labeled["next_load_dt"] < TEST_START]
    calibration_routes = eligibility(train_rows, train_rows)
    calibration = supported(history[history["load_dt"] >= CAL_START], calibration_routes)
    routes = eligibility(history, train_rows)
    quartiles = history.groupby(KEY)["cycle_days"].quantile([0.25, 0.75]).unstack()
    history_middle = {key: tuple(quartiles.loc[key]) for key in routes}
    april = data[(data["load_dt"] >= TEST_START) & (data["load_dt"] < TEST_END)]
    april_labeled = april[april["cycle_days"].notna()]
    test = supported(april_labeled, routes)
    if min(len(train_rows), len(calibration), len(test)) == 0:
        raise ValueError("Недостаточно размеченных данных для обучения, калибровки или проверки.")

    encoder = ColumnTransformer([
        ("categorical", TargetEncoder(target_type="continuous", cv=5, random_state=42), CATEGORIES)
    ], remainder="passthrough")
    model = make_pipeline(encoder, HistGradientBoostingRegressor(
        loss="absolute_error", max_iter=350, learning_rate=0.07, max_leaf_nodes=31,
        l2_regularization=3.0, early_stopping=False, random_state=42,
    ))
    with threadpool_limits(limits=4, user_api="openmp"):
        model.fit(train_rows[FEATURES], train_rows["cycle_days"])
    calibration_pred = predict(model, calibration)
    scores = np.sort(np.abs(calibration["cycle_days"].to_numpy() - calibration_pred)
                     / interval_scale(calibration_pred))
    rank = min(len(scores), ceil((len(scores) + 1) * COVERAGE))
    quantile = float(scores[rank - 1])
    predictions = predict(model, test)
    errors = np.abs(test["cycle_days"].to_numpy() - predictions)
    medians = history.groupby(ROADS)["cycle_days"].median()
    baseline = medians.reindex(pd.MultiIndex.from_frame(test[ROADS])).to_numpy()
    baseline_errors = np.abs(test["cycle_days"].to_numpy() - baseline)
    open_rows = data[data["cycle_days"].isna()].assign(day=lambda d: d["load_dt"].dt.strftime("%Y-%m-%d"))
    open_events = set(open_rows[["wagnum", "day", *KEY]].itertuples(index=False, name=None))
    metrics = {
        "train_rows": len(train_rows), "calibration_rows": len(calibration),
        "known_slices": len(routes), "open_events": len(open_events),
        "april_rows": len(april), "april_labeled": len(april_labeled), "april_applicable": len(test),
        "april_labeled_availability": len(test) / len(april_labeled),
        "model_mae_days": float(errors.mean()), "baseline_mae_days": float(baseline_errors.mean()),
        "interval_target": COVERAGE, "april_interval_coverage": float((errors <= quantile * interval_scale(predictions)).mean()),
    }
    # A reproducible, small training background is enough to compute local group attributions.
    references = train_rows[FEATURES].sample(min(24, len(train_rows)), random_state=42)
    known = {column: set(history[column]) for column in KEY}
    candidate = test.iloc[np.abs(predictions - np.median(predictions)).argmin()]
    example = {**candidate[KEY].to_dict(), "load_date": candidate["load_dt"].date().isoformat()}
    package = dict(model=model, routes=routes, known=known, open_events=open_events, example=example,
                   quantile=quantile, references=references, metrics=metrics, history_middle=history_middle)
    artifact.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=artifact.parent, delete=False) as temporary:
        temporary_path = Path(temporary.name)
    try:
        joblib.dump(package, temporary_path, compress=3)
        os.replace(temporary_path, artifact)
    finally:
        temporary_path.unlink(missing_ok=True)
    artifact.with_name("metrics.json").write_text(json.dumps(metrics, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(metrics, indent=2))


class Forecast:
    def __init__(self, artifact=ARTIFACT):
        self.data = joblib.load(artifact)

    def explain(self, row):
        references = self.data["references"].to_numpy()
        group_count = len(GROUPS)
        subsets = [subset for size in range(group_count + 1)
                   for subset in combinations(range(group_count), size)]
        batches = []
        for subset in subsets:
            batch = references.copy()
            for group in subset:
                columns = GROUPS[group][1]
                batch[:, columns] = row[columns]
            batches.append(batch)
        frame = pd.DataFrame(np.concatenate(batches), columns=FEATURES)
        frame["weekday"] = frame["weekday"].astype(int)
        averages = predict(self.data["model"], frame).reshape(len(subsets), len(references)).mean(axis=1)
        values = dict(zip(subsets, averages))
        effects = []
        for i, (label, columns) in enumerate(GROUPS):
            effect = sum(
                (values[tuple(sorted((*subset, i)))] - values[subset])
                / (group_count * comb(group_count - 1, len(subset)))
                for subset in subsets if i not in subset
            )
            value = WEEKDAYS[row[6]] if i == 4 else " · ".join(str(row[j]) for j in columns)
            effects.append({"feature": label, "value": value, "effect_days": round(float(effect), 2)})
        return sorted(effects, key=lambda item: abs(item["effect_days"]), reverse=True)[:3]

    def run(self, origin, destination, wagon_type, cargo, load_date, wagon_number=None):
        try:
            day = date.fromisoformat(load_date)
        except (ValueError, TypeError):
            return refusal("Укажите календарную дату погрузки в формате ГГГГ-ММ-ДД.")
        key = tuple(map(normalize, (origin, destination, wagon_type, cargo)))
        key = (*key[:2], WAGON_ALIASES.get(key[2], key[2]), key[3])
        if (wagon_number, day.isoformat(), *key) in self.data["open_events"]:
            return refusal("У этой погрузки в наборе нет следующей зарегистрированной погрузки вагона.")
        if not TEST_START.date() <= day < TEST_END.date():
            return refusal("Модель проверена для погрузок с 1 по 30 апреля 2021 года.")
        for field, value in zip(KEY, key):
            if value not in self.data["known"][field]:
                return refusal(f"Исторический справочник не содержит {LABELS[field]} «{value}».")
        route = self.data["routes"].get(key)
        if route is None:
            return refusal(f"Для сочетания станций, рода вагона и груза требуется однозначная пара дорог, "
                           f"опыт обучения на срезе и минимум {MIN_HISTORY} завершённых оборотов.")
        roads, count = route
        row = (*key, *roads, day.weekday())
        point = float(predict(self.data["model"], pd.DataFrame([row], columns=FEATURES))[0])
        radius = float(self.data["quantile"] * interval_scale(point))
        return {
            "applicable": True, "cycle_days": round(point, 2), "history_count": count,
            "interval_days": [round(max(0, point - radius), 2), round(point + radius, 2)],
            "interval_target": COVERAGE, "drivers": self.explain(np.array(row, dtype=object)),
            "history_middle_days": [round(value, 2) for value in self.data["history_middle"][key]],
        }


def refusal(reason):
    return {"applicable": False, "reason": reason}


if __name__ == "__main__":
    train()
