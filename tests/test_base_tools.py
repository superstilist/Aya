"""Base pack: time, arithmetic, unit conversion and peeking inside a file."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from aya.tools import base as base_module
from aya.tools.base import Calculate, DataPeek, TimeNow, TimeSince, _trim


def run(tool, **arguments):
    instance = tool() if isinstance(tool, type) else tool
    return asyncio.run(instance.run(arguments))


# ------------------------------------------------------------------- time_now


def test_time_now_defaults_to_prague() -> None:
    result = run(TimeNow())
    assert result.success
    payload = json.loads(result.output)
    assert payload["timezone"] == "Europe/Prague"
    assert payload["offset"] in {"UTC+01:00", "UTC+02:00"}
    assert payload["weekday"] in {
        "Monday", "Tuesday", "Wednesday", "Thursday",
        "Friday", "Saturday", "Sunday",
    }
    # Local and UTC must be the same instant, apart by the reported offset.
    local = datetime.strptime(payload["local"], "%Y-%m-%d %H:%M:%S")
    utc = datetime.strptime(payload["utc"], "%Y-%m-%d %H:%M:%S")
    hours = int(payload["offset"][4:6])
    assert abs((local - utc) - timedelta(hours=hours)) <= timedelta(minutes=1)


def test_time_now_accepts_utc_and_aliases() -> None:
    for zone in ("UTC", "utc", "gmt", "Z"):
        result = run(TimeNow(), timezone=zone)
        assert result.success, zone
        assert json.loads(result.output)["offset"] == "UTC+00:00"

    prague = run(TimeNow(), timezone="prague")
    assert prague.success
    assert json.loads(prague.output)["timezone"] == "Europe/Prague"


def test_time_now_local_and_rejection() -> None:
    local = run(TimeNow(), timezone="local")
    assert local.success

    bad = run(TimeNow(), timezone="mars/olympus")
    assert not bad.success
    assert "unknown timezone" in bad.error


def test_time_now_falls_back_without_tzdata(monkeypatch) -> None:
    """Windows hosts have no tzdata wheel; Prague must still resolve."""

    class Boom(Exception):
        pass

    import zoneinfo

    def explode(name):
        raise zoneinfo.ZoneInfoNotFoundError(name)

    monkeypatch.setattr(zoneinfo, "ZoneInfo", explode)
    result = run(TimeNow(), timezone="Europe/Prague")
    assert result.success
    payload = json.loads(result.output)
    assert payload["timezone"] == "Europe/Prague"
    assert payload["offset"] in {"UTC+01:00", "UTC+02:00"}


# ----------------------------------------------------------------- time_since


def test_time_since_between_two_dates() -> None:
    result = run(
        TimeSince, start="2026-01-01T00:00:00Z", end="2026-01-02T03:30:00Z"
    )
    assert result.success
    payload = json.loads(result.output)
    assert payload["days"] == 1
    assert payload["hours"] == 27
    assert payload["minutes"] == 27 * 60 + 30
    assert payload["human"] == "1d 3h"


def test_time_since_orders_arguments_and_handles_naive() -> None:
    forwards = json.loads(
        run(TimeSince, start="2026-01-01T00:00:00", end="2026-01-01T02:00:00").output
    )
    backwards = json.loads(
        run(TimeSince, start="2026-01-01T02:00:00", end="2026-01-01T00:00:00").output
    )
    assert forwards["total_seconds"] == backwards["total_seconds"] == 7200


def test_time_since_defaults_to_now() -> None:
    result = run(TimeSince, start="2026-01-01T00:00:00Z")
    assert result.success
    assert json.loads(result.output)["total_seconds"] > 0


def test_time_since_rejects_garbage() -> None:
    result = run(TimeSince, start="not-a-date")
    assert not result.success
    assert "invalid timestamp" in result.error


# ------------------------------------------------------------------ calculate


@pytest.mark.parametrize(
    "expression, expected",
    [
        ("2+2", "4"),
        ("10/4", "2.5"),
        ("2**10", "1024"),
        ("sqrt(16)*3", "12"),
        ("round(2.567, 2)", "2.57"),
        ("max(3, 9, 4)", "9"),
        ("pi*2", "6.283185307"),
        ("(1+2)*3", "9"),
        ("-5 + 2", "-3"),
        ("10 % 3", "1"),
        ("7 // 2", "3"),
    ],
)
def test_calculate_arithmetic(expression: str, expected: str) -> None:
    result = run(Calculate, expression=expression)
    assert result.success, result.error
    assert json.loads(result.output)["formatted"] == expected


def test_calculate_huge_power_does_not_crash() -> None:
    """`2**10000` used to raise OverflowError inside float formatting."""
    result = run(Calculate, expression="2**10000")
    assert result.success
    payload = json.loads(result.output)
    assert payload["result"] == 2**10000
    assert payload["formatted"].startswith("19950631")


def test_calculate_rejects_absurd_exponent() -> None:
    result = run(Calculate, expression="2**2**64")
    assert not result.success
    assert "exponent" in result.error


@pytest.mark.parametrize(
    "expression",
    [
        "__import__('os').system('ls')",
        "open('/etc/passwd')",
        "[x for x in range(10)]",
        "lambda: 1",
        "a + 1",
        "'text' + 'more'",
    ],
)
def test_calculate_refuses_anything_but_numbers(expression: str) -> None:
    assert not run(Calculate, expression=expression).success


def test_calculate_reports_division_by_zero() -> None:
    result = run(Calculate, expression="1/0")
    assert not result.success
    assert result.error == "division by zero"


def test_calculate_converts_units() -> None:
    miles = json.loads(run(Calculate, expression="12 km to mi").output)
    assert miles["formatted"] == "12 km = 7.456454307 mi"

    megabytes = json.loads(run(Calculate, expression="5 GB to MB").output)
    assert megabytes["result"] == 5120

    minutes = json.loads(run(Calculate, expression="2.5 h to min").output)
    assert minutes["result"] == 150


def test_calculate_rejects_cross_family_conversion() -> None:
    result = run(Calculate, expression="1 m to kg")
    assert not result.success
    assert "same family" in result.error


def test_calculate_requires_expression() -> None:
    assert not run(Calculate).success
    assert not run(Calculate, expression="   ").success
    assert not run(Calculate, expression="1+" * 400).success


def test_trim_handles_extremes() -> None:
    assert _trim(2**10000).startswith("1995")
    assert _trim(4.0) == "4"
    assert _trim(float("inf")) == "inf"
    assert _trim(float("nan")) == "nan"


# ------------------------------------------------------------------ data_peek


@pytest.fixture()
def data_dir(tmp_path, monkeypatch):
    """Point the allowed roots at a temp dir so tests never touch real data."""
    monkeypatch.setattr(base_module, "_resolve_data_path", _local_resolver(tmp_path))
    return tmp_path


def _local_resolver(root: Path):
    def resolve(raw: str):
        candidate = (root / raw).resolve()
        if not str(candidate).startswith(str(root.resolve())):
            return None
        return candidate if candidate.is_file() else None

    return resolve


def test_data_peek_csv(data_dir: Path) -> None:
    (data_dir / "people.csv").write_text(
        "name,age,city\nAda,36,London\nAlan,41,Wilmslow\nGrace,85,NYC\n",
        encoding="utf-8",
    )
    payload = json.loads(run(DataPeek, path="people.csv", limit=2).output)
    assert payload["kind"] == "table"
    assert payload["columns"] == ["name", "age", "city"]
    assert payload["row_count"] == 3
    assert payload["sample_rows"] == [["Ada", "36", "London"], ["Alan", "41", "Wilmslow"]]
    assert payload["truncated"] is True


def test_data_peek_tsv_and_empty_file(data_dir: Path) -> None:
    (data_dir / "t.tsv").write_text("a\tb\n1\t2\n", encoding="utf-8")
    payload = json.loads(run(DataPeek, path="t.tsv").output)
    assert payload["columns"] == ["a", "b"]

    (data_dir / "empty.csv").write_text("", encoding="utf-8")
    empty = json.loads(run(DataPeek, path="empty.csv").output)
    assert empty["rows"] == 0


def test_data_peek_json_object_and_array(data_dir: Path) -> None:
    (data_dir / "obj.json").write_text(
        json.dumps({"a": 1, "b": [1, 2, 3], "c": "x" * 500}), encoding="utf-8"
    )
    payload = json.loads(run(DataPeek, path="obj.json", limit=3).output)
    assert payload["kind"] == "object"
    assert payload["key_count"] == 3
    assert payload["keys"] == ["a", "b", "c"]
    assert len(payload["sample"]["c"]) == 120

    (data_dir / "arr.json").write_text(json.dumps([1, 2, 3, 4]), encoding="utf-8")
    array = json.loads(run(DataPeek, path="arr.json", limit=2).output)
    assert array["kind"] == "array"
    assert array["length"] == 4
    assert array["sample"] == [1, 2]


def test_data_peek_jsonl_and_text(data_dir: Path) -> None:
    (data_dir / "log.jsonl").write_text(
        '{"a": 1}\n{"a": 2}\nbroken\n', encoding="utf-8"
    )
    payload = json.loads(run(DataPeek, path="log.jsonl").output)
    assert payload["kind"] == "jsonl"
    assert payload["record_count"] == 3
    assert payload["sample"][0] == {"a": 1}
    assert payload["sample"][2] == "broken"

    (data_dir / "notes.md").write_text("# Hi\nthere\n", encoding="utf-8")
    text = json.loads(run(DataPeek, path="notes.md").output)
    assert text["kind"] == "text"
    assert text["head"][0] == "# Hi"


def test_data_peek_rejects_bad_paths(data_dir: Path) -> None:
    assert not run(DataPeek).success
    missing = run(DataPeek, path="nope.csv")
    assert not missing.success
    assert "not allowed or not found" in missing.error
    escape = run(DataPeek, path="../../etc/passwd")
    assert not escape.success


def test_data_peek_refuses_large_files(data_dir: Path, monkeypatch) -> None:
    monkeypatch.setattr(base_module, "_MAX_DATA_BYTES", 10)
    (data_dir / "big.csv").write_text("a,b\n" + "1,2\n" * 50, encoding="utf-8")
    result = run(DataPeek, path="big.csv")
    assert not result.success
    assert "python_exec" in result.error


def test_data_peek_clamps_limit(data_dir: Path) -> None:
    (data_dir / "many.csv").write_text(
        "n\n" + "".join(f"{i}\n" for i in range(500)), encoding="utf-8"
    )
    payload = json.loads(run(DataPeek, path="many.csv", limit=9999).output)
    assert len(payload["sample_rows"]) == base_module._MAX_SAMPLE_ROWS

    weird = json.loads(run(DataPeek, path="many.csv", limit="lots").output)
    assert len(weird["sample_rows"]) == 10


def test_data_peek_resolves_real_relative_paths(tmp_path, monkeypatch) -> None:
    """`data/x.csv` must mean <project>/data/x.csv, not <root>/data/x.csv."""
    project = tmp_path / "project"
    data = project / "data"
    data.mkdir(parents=True)
    (data / "real.csv").write_text("a,b\n1,2\n", encoding="utf-8")

    # `_resolve_data_path` imports these from runtime at call time.
    import aya.tools.runtime as runtime_module

    monkeypatch.setattr(
        runtime_module, "_PROJECT_ROOT", project, raising=False
    )
    monkeypatch.setattr(
        runtime_module,
        "_ALLOWED_FILE_ROOTS",
        {project / "aya", data, project / "config"},
        raising=False,
    )

    from_path = base_module._resolve_data_path("data/real.csv")
    assert from_path is not None, "data/real.csv should resolve from the project root"
    assert from_path == (data / "real.csv").resolve()

    bare = base_module._resolve_data_path("real.csv")
    assert bare == (data / "real.csv").resolve()

    assert base_module._resolve_data_path("../../../etc/passwd") is None
