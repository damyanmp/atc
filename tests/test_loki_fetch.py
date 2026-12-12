"""Tests for the generic Loki fetch helpers behind `atc logs` (lib/loki.py).

httpx.MockTransport only — no network.
"""
from __future__ import annotations

import httpx
import pytest
from typer.testing import CliRunner

from config import LokiConfig
from lib import loki
from lib.loki import (
    ALL_STREAMS,
    build_query,
    build_selector,
    collapse_repeats,
    count_by,
    fetch_lines,
    label_values,
    parse_duration,
    strip_ansi,
)

_RealClient = httpx.Client


def _cfg() -> LokiConfig:
    return LokiConfig(host="loki.example", port=3100)


def _client_factory(handler):
    def _make(*args, **kwargs):
        kwargs.pop("verify", None)
        kwargs["transport"] = httpx.MockTransport(handler)
        return _RealClient(*args, **kwargs)
    return _make


class TestParseDuration:
    @pytest.mark.parametrize("text,want", [
        ("90", 90), ("90s", 90), ("15m", 900), ("2h", 7200), ("3d", 259200),
        ("1w", 604800), ("1.5h", 5400), (" 10M ", 600), ("0", 0),
    ])
    def test_units(self, text, want):
        assert parse_duration(text) == want

    @pytest.mark.parametrize("bad", ["", "h", "2y", "-5m", "1h30m"])
    def test_rejects(self, bad):
        with pytest.raises(ValueError):
            parse_duration(bad)


class TestBuildSelector:
    def test_no_filters_matches_everything(self):
        assert build_selector() == ALL_STREAMS

    def test_host_is_case_insensitive_exact(self):
        assert build_selector(host="Globemaster") == '{host=~"(?i)Globemaster"}'

    def test_container_is_substring_and_escaped(self):
        assert build_selector(container="api.v1") == '{container=~"(?i).*api\\\\.v1.*"}'

    def test_combined_with_labels(self):
        s = build_selector(host="h", job="docker", labels={"unit": "ssh.service"})
        assert s == '{host=~"(?i)h", job="docker", unit="ssh.service"}'

    def test_bad_label_name(self):
        with pytest.raises(ValueError):
            build_selector(labels={"bad-name": "x"})

    def test_quotes_are_escaped(self):
        assert build_selector(job='a"b') == '{job="a\\"b"}'


class TestBuildQuery:
    def test_literal_grep_and_exclude(self):
        q = build_query('{job="x"}', grep=["error", "a.b"], exclude=["health"])
        assert q == '{job="x"} |~ "(?i)error" |~ "(?i)a\\\\.b" !~ "(?i)health"'

    def test_regex_mode_passes_pattern_through(self):
        assert build_query('{job="x"}', grep=["oom|killed"], regex=True) == '{job="x"} |~ "(?i)oom|killed"'

    def test_case_sensitive(self):
        assert build_query('{job="x"}', grep=["ERR"], case_sensitive=True) == '{job="x"} |~ "ERR"'


def _streams_payload():
    return {"status": "success", "data": {"resultType": "streams", "result": [
        {"stream": {"host": "h1", "container": "c1"},
         "values": [["1700000002000000000", "second"], ["1700000001000000000", "first"]]},
        {"stream": {"host": "h2"}, "values": [["1700000003000000000", "third"]]},
    ]}}


class TestFetchLines:
    def test_sorts_oldest_first_and_sends_window(self, monkeypatch):
        seen = {}

        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/loki/api/v1/query_range"
            seen.update(dict(request.url.params))
            return httpx.Response(200, json=_streams_payload())

        monkeypatch.setattr(loki.httpx, "Client", _client_factory(handler))
        rows = fetch_lines(_cfg(), '{job="x"}', since_s=3600, until_s=60, limit=50, now=1_700_000_100)
        assert [r["line"] for r in rows] == ["first", "second", "third"]
        assert rows[0]["labels"] == {"host": "h1", "container": "c1"}
        assert rows[0]["ts"] == "2023-11-14T22:13:21+00:00"
        assert seen["limit"] == "50" and seen["direction"] == "backward"
        assert int(seen["end"]) == (1_700_000_100 - 60) * 10**9
        assert int(seen["start"]) == (1_700_000_100 - 3600) * 10**9

    def test_http_error_raises(self, monkeypatch):
        monkeypatch.setattr(loki.httpx, "Client",
                            _client_factory(lambda r: httpx.Response(400, text="parse error")))
        with pytest.raises(RuntimeError, match="HTTP 400"):
            fetch_lines(_cfg(), "{bad", since_s=60)

    def test_until_must_be_before_since(self):
        with pytest.raises(ValueError):
            fetch_lines(_cfg(), '{job="x"}', since_s=60, until_s=120)


class TestCountAndLabels:
    def test_count_by_sorted_desc(self, monkeypatch):
        def handler(request):
            assert "count_over_time" in request.url.params["query"]
            assert request.url.params["query"].startswith("sum by (host,container)")
            return httpx.Response(200, json={"data": {"result": [
                {"metric": {"host": "a"}, "value": [0, "3"]},
                {"metric": {"host": "b"}, "value": [0, "10"]},
            ]}})
        monkeypatch.setattr(loki.httpx, "Client", _client_factory(handler))
        out = count_by(_cfg(), '{job="x"}', 3600)
        assert [o["count"] for o in out] == [10, 3]

    def test_count_by_rejects_injection(self):
        with pytest.raises(ValueError):
            count_by(_cfg(), '{job="x"}', 60, by="host) or vector(1")

    def test_label_values(self, monkeypatch):
        def handler(request):
            assert request.url.path == "/loki/api/v1/label/host/values"
            return httpx.Response(200, json={"data": ["beta", "Alpha"]})
        monkeypatch.setattr(loki.httpx, "Client", _client_factory(handler))
        assert label_values(_cfg(), "host", 86400) == ["Alpha", "beta"]


class TestPostProcessing:
    def test_strip_ansi(self):
        assert strip_ansi("\x1b[90m2026\x1b[0m \x1b[32mINF\x1b[0m ok") == "2026 INF ok"

    def test_collapse_only_consecutive_same_stream(self):
        L = {"host": "h"}
        rows = [
            {"ts": "t1", "labels": L, "line": 'GET /health 200 port=5001'},
            {"ts": "t2", "labels": L, "line": 'GET /health 200 port=5002'},
            {"ts": "t3", "labels": L, "line": 'GET /health 200 port=5003'},
            {"ts": "t4", "labels": L, "line": "real error"},
            {"ts": "t5", "labels": L, "line": 'GET /health 200 port=5004'},
            {"ts": "t6", "labels": {"host": "other"}, "line": 'GET /health 200 port=5005'},
        ]
        out = collapse_repeats(rows)
        assert [o["line"] for o in out] == [
            "GET /health 200 port=5001", "real error",
            "GET /health 200 port=5004", "GET /health 200 port=5005",
        ]
        assert out[0]["repeat"] == 3 and out[0]["last_ts"] == "t3"
        assert "repeat" not in out[1]
        assert rows[0].get("repeat") is None  # input not mutated


class TestLogsCli:
    def _run(self, monkeypatch, args, rows):
        import cli
        monkeypatch.setattr(cli, "_load", lambda *a, **k: type("C", (), {"loki": _cfg()})())
        monkeypatch.setattr(loki, "fetch_lines", lambda *a, **k: rows)
        return CliRunner().invoke(cli.app, ["logs", *args])

    def test_text_output_plain_and_collapsed(self, monkeypatch):
        L = {"host": "docker-2", "container": "api"}
        rows = [{"ts": f"2026-01-01T00:00:0{i}+00:00", "labels": L, "line": f"\x1b[32mping {i}\x1b[0m"}
                for i in range(3)]
        r = self._run(monkeypatch, ["-c", "api", "--since", "5m"], rows)
        assert r.exit_code == 0, r.output
        assert "2026-01-01T00:00:00 docker-2/api | ping 0  [×3 until 00:00:02]" in r.output
        assert "\x1b[32m" not in r.output.split("\n")[0]

    def test_empty_result_exit_3(self, monkeypatch):
        r = self._run(monkeypatch, ["-H", "nobody"], [])
        assert r.exit_code == 3

    def test_bad_duration_exit_2(self, monkeypatch):
        r = self._run(monkeypatch, ["--since", "forever"], [])
        assert r.exit_code == 2
