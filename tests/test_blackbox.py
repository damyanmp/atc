"""Tests for the incident-window blackbox (lib/blackbox.py) and the library
changes it relies on. Pure functions are tested directly; HTTP paths use
httpx.MockTransport; the CLI is driven through CliRunner with collect_all
stubbed. No network.
"""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta, timezone

import httpx
import pytest
from typer.testing import CliRunner

from lib import blackbox as bb
from lib.blackbox import (
    BlackboxDump,
    Cluster,
    Event,
    SourceResult,
    Window,
    classify,
    clean_line,
    cluster_lines,
    clusters_to_events,
    distinct_in_window,
    group_restarts,
    increases,
    intervals,
    is_steady,
    line_level,
    make_window,
    normal_rate,
    parse_when,
    quiet_spans,
    render_markdown,
    select_timeline,
    silent_gaps,
    stable_literal,
    strip_syslog_prefix,
    to_json,
)

EST = timezone(timedelta(hours=-5))
# 2026-12-24 01:00:00 EST
NOW = datetime(2026, 12, 24, 1, 0, 0, tzinfo=EST).timestamp()


# ── time parsing / window ────────────────────────────────────────────────────

class TestParseWhen:
    def test_now_and_empty(self):
        assert parse_when("now", NOW, EST) == NOW
        assert parse_when("  ", NOW, EST) == NOW

    @pytest.mark.parametrize("text,secs", [("90m", 5400), ("26h", 93600), ("1d ago", 86400),
                                           ("-2h", 7200), ("30s", 30), ("1w", 604800)])
    def test_relative(self, text, secs):
        assert parse_when(text, NOW, EST) == NOW - secs

    def test_bare_clock_in_past_is_today(self):
        ts = parse_when("00:30", NOW, EST)
        assert datetime.fromtimestamp(ts, EST) == datetime(2026, 12, 24, 0, 30, tzinfo=EST)

    def test_bare_clock_in_future_is_yesterday(self):
        ts = parse_when("14:00", NOW, EST)
        assert datetime.fromtimestamp(ts, EST) == datetime(2026, 12, 23, 14, 0, tzinfo=EST)

    def test_yesterday_and_today(self):
        assert datetime.fromtimestamp(parse_when("yesterday 14:05", NOW, EST), EST) == \
            datetime(2026, 12, 23, 14, 5, tzinfo=EST)
        assert datetime.fromtimestamp(parse_when("today 00:10:30", NOW, EST), EST) == \
            datetime(2026, 12, 24, 0, 10, 30, tzinfo=EST)
        assert datetime.fromtimestamp(parse_when("yesterday", NOW, EST), EST).hour == 12

    def test_iso_local_and_offset(self):
        assert parse_when("2026-12-22 03:10", NOW, EST) == \
            datetime(2026, 12, 22, 3, 10, tzinfo=EST).timestamp()
        assert parse_when("2026-12-22T08:10:00Z", NOW, EST) == \
            datetime(2026, 12, 22, 8, 10, tzinfo=UTC).timestamp()

    @pytest.mark.parametrize("bad", ["soon", "25:00", "yesterday 9pm", "2026-13-01"])
    def test_rejects(self, bad):
        with pytest.raises(ValueError):
            parse_when(bad, NOW, EST)


class TestMakeWindow:
    def test_default_ends_now(self):
        w = make_window(None, 2, None, EST, now=NOW)
        assert w.end == NOW and w.start == NOW - 7200 and w.anchor is None and w.is_live

    def test_default_hours_24_without_at_2_with(self):
        assert make_window(None, None, None, EST, now=NOW).seconds == 24 * 3600
        w = make_window("00:30", None, None, EST, now=NOW)
        assert w.start == w.anchor - 7200

    def test_at_adds_30_minutes_after(self):
        w = make_window("2026-12-22 03:10", 1.5, None, EST, now=NOW)
        at = datetime(2026, 12, 22, 3, 10, tzinfo=EST).timestamp()
        assert (w.start, w.end, w.anchor) == (at - 5400, at + 1800, at)
        assert not w.is_live

    def test_after_clipped_to_now(self):
        w = make_window("30m", 1, 120, EST, now=NOW)
        assert w.end == NOW

    def test_future_and_bad_hours(self):
        with pytest.raises(ValueError):
            make_window("2027-01-01 00:00", 1, None, EST, now=NOW)
        with pytest.raises(ValueError):
            make_window(None, 0, None, EST, now=NOW)

    def test_fmt_adds_date_across_midnight(self):
        w = make_window(None, 2, None, EST, now=NOW)  # 23:00 -> 01:00
        assert w.fmt(NOW) == "12-24 01:00:00"
        w2 = make_window(None, 0.5, None, EST, now=NOW)  # 00:30 -> 01:00
        assert w2.fmt(NOW) == "01:00:00"


# ── series helpers ───────────────────────────────────────────────────────────

class TestSeriesHelpers:
    def test_intervals_split_on_gap(self):
        assert intervals([0, 60, 120, 600, 660], 60) == [(0, 120), (600, 660)]
        assert intervals([], 60) == []

    def test_distinct_in_window(self):
        assert distinct_in_window([100.2, 100.4, 500, 900, 50], 90, 600) == [100.0, 500.0]

    def test_increases(self):
        assert increases([(0, 1), (60, 1), (120, 3), (180, 3)]) == [(120, 2)]

    def test_silent_gaps(self):
        pts = [0, 60, 120, 900, 960]
        assert silent_gaps(pts, 0, 960, 60, min_gap=300) == [(120, 840, False)]
        assert silent_gaps([0, 60], 0, 600, 60, min_gap=300) == [(60, 600, True)]
        assert silent_gaps([], 0, 600, 60, 60) == []

    def test_quiet_spans_detects_outage_and_ongoing(self):
        vals = [(t, 50.0) for t in range(0, 600, 60)] + [(t, 50.0) for t in range(1800, 2400, 60)]
        spans = quiet_spans(vals, 0, 2340, 60, normal=50, min_span=300)
        assert len(spans) == 1
        a, b, frac, ongoing = spans[0]
        assert (a, b, frac, ongoing) == (600, 1800, 0.0, False)
        tail = quiet_spans([(t, 50.0) for t in range(0, 600, 60)], 0, 1200, 60, 50, 300)
        assert tail[0][3] is True and tail[0][1] == 1200

    def test_quiet_spans_counts_low_volume_and_merges_blips(self):
        vals = [(t, 50.0) for t in range(0, 300, 60)]
        vals += [(t, 1.0) for t in range(300, 900, 60)]       # dropped to 2%
        vals += [(900, 40.0), (960, 40.0)]                     # 2-step blip
        vals += [(t, 1.0) for t in range(1020, 1500, 60)]
        vals += [(t, 50.0) for t in range(1500, 1800, 60)]
        spans = quiet_spans(vals, 0, 1740, 60, normal=50, min_span=300)
        assert len(spans) == 1 and spans[0][0] == 300 and spans[0][1] == 1500
        assert 0 < spans[0][2] < 0.1

    def test_normal_rate_uses_pre_window(self):
        vals = [(t, 20.0) for t in range(0, 600, 60)]  # pre-window, steady 20
        vals += [(t, 0.5) for t in range(600, 1200, 60)]  # outage fills the window
        assert normal_rate(vals, before=600, step=60, grid_start=0) == 20.0


# ── log handling ─────────────────────────────────────────────────────────────

class TestLogHandling:
    def test_clean_line_strips_ansi_and_leading_timestamp(self):
        raw = "\x1b[32m2026-12-22 02:10:37.123 +00:00\x1b[0m | ERROR   boom  now"
        assert clean_line(raw) == "ERROR boom now"
        assert clean_line("2026-12-22T13:43:18.127Z level=ERROR x") == "level=ERROR x"
        assert clean_line("Dec 24 01:09:33 dnsmasq[201]: x") == "dnsmasq[201]: x"
        assert clean_line("2026/12/24 05:52:31.431AM WRN x") == "WRN x"
        assert len(clean_line("x" * 500, width=50)) == 50

    def test_strip_syslog_prefix_only_for_same_host(self):
        assert strip_syslog_prefix("docker-1 systemd[1]: Started x", "docker-1") == "Started x"
        assert strip_syslog_prefix("other systemd[1]: Started x", "docker-1") == "other systemd[1]: Started x"

    def test_cluster_lines_collapses_numbers(self):
        rows = [(1.0, "h/c", "error id=123 took 5ms", "error"),
                (2.0, "h/c", "error id=456 took 7ms", "error"),
                (3.0, "h/other", "error id=1 took 1ms", "error")]
        cl = cluster_lines(rows)
        assert [(c.where, c.count, c.first, c.last) for c in cl] == [("h/c", 2, 1.0, 2.0), ("h/other", 1, 3.0, 3.0)]

    @pytest.mark.parametrize("line,level", [
        ('ts=1 level=error msg="x"', "error"), ("WARNING agent: tool returned error", "warning"),
        ("[Error] RadarrErrorPipeline", "error"), ("12:00 WRN thing failed", "warning"),
        ("plain words only", None), ("[Fatal] SonarrErrorPipeline", "crit"),
    ])
    def test_line_level(self, line, level):
        assert line_level(line) == level

    @pytest.mark.parametrize("line,hint,sev", [
        ("kernel: Out of memory: Killed process 123", "", "crit"),
        ("WARNING agent.tool_executor: Tool terminal returned error", "", "info"),
        ("Starting apt-daily-upgrade.service - Daily apt upgrade", "", "info"),
        ("veth5383d37: Link DOWN", "", "info"),
        ("Port 15 link down", "", "warn"),
        ("udhcpc: received DHCP NAK", "", "warn"),
        ("Failed to get team HTTP headers", "error", "warn"),
        ("s6-rc: fatal: timed out", "", "crit"),
        ("replication: invalid json data", "error", "warn"),
        ("Kernel command line: BOOT_IMAGE=/boot/vmlinuz ro panic=-1", "", "info"),
        ("auth key pair too old, rotating..", "warning", "info"),
    ])
    def test_classify(self, line, hint, sev):
        assert classify(line, hint) == sev

    def test_stable_literal(self):
        s = "replication: invalid json data in '/var/lib/pve-manager/pve-replication-state.json'"
        assert stable_literal(s) == "/var/lib/pve-manager/pve-replication-state.json"
        assert stable_literal("123 456 789") is None

    def test_is_steady(self):
        assert is_steady(Cluster("h", "x", 10, 0, 950), 1000)
        assert not is_steady(Cluster("h", "x", 10, 0, 300), 1000)
        assert not is_steady(Cluster("h", "x", 3, 0, 990), 1000)


class TestClustersToEvents:
    def _c(self, count, first=0.0, last=990.0, sample="thing failed"):
        return Cluster("h/c", sample, count, first, last, "error")

    def test_without_baseline_steady_goes_to_background(self):
        ev, bg = clusters_to_events([self._c(20), self._c(2, 10, 20, "other error")], "docker-log", 1000)
        assert [e.what for e in bg] == ["thing failed"] and [e.what for e in ev] == ["other error"]

    def test_baseline_new_message_stays_in_timeline(self):
        c = self._c(20)
        ev, bg = clusters_to_events([c], "docker-log", 1000, baseline={id(c): 0})
        assert ev and not bg and "not seen" in ev[0].detail

    def test_baseline_elevated_rate_stays_in_timeline(self):
        c = self._c(30)
        ev, bg = clusters_to_events([c], "docker-log", 1000, baseline={id(c): 5})
        assert ev and "6x" in ev[0].detail

    def test_baseline_same_rate_is_background(self):
        c = self._c(20)
        ev, bg = clusters_to_events([c], "journal", 1000, baseline={id(c): 18})
        assert bg and not ev


class TestGroupRestarts:
    def test_burst_becomes_one_event(self):
        starts = [(100, "cadvisor", n) for n in ("a", "b", "c", "d")] + [(5000, "cadvisor", "e")]
        ev = group_restarts(starts)
        assert len(ev) == 2
        assert ev[0].count == 4 and "4 containers" in ev[0].what
        assert ev[1].what == "container e (re)started"


# ── rendering ────────────────────────────────────────────────────────────────

class TestLongWindows:
    def test_slices_cover_window_exactly(self):
        assert bb.slices(0, 18000, 7200) == [(0, 7200), (7200, 14400), (14400, 18000)]
        assert bb.slices(0, 100, 7200) == [(0, 100)]

    def test_loki_rows_fetches_every_slice(self, monkeypatch):
        from lib import loki

        calls = []

        def fake_fetch(cfg, q, since_s, until_s=0, limit=200, now=None):
            calls.append((now - since_s, now))
            n = limit if now - since_s == w.start else 1  # first slice hits its cap
            return [{"ts": datetime.fromtimestamp(now - i, UTC).isoformat(), "labels": {}, "line": "x"}
                    for i in range(n)]

        monkeypatch.setattr(loki, "fetch_lines", fake_fetch)
        w = _w(24 * 3600)
        rows, trunc = bb._loki_rows(type("C", (), {"loki": object()})(), "{q}", w, limit=5)
        assert len(calls) == 12 and trunc
        assert min(a for a, _ in calls) == w.start and max(b for _, b in calls) == w.end
        assert [r["ts"] for r in rows] == sorted(r["ts"] for r in rows)
        assert len(rows) == 5 + 11

    def test_hot_spots_rank_and_zoom(self):
        w = make_window(None, 24, None, EST, now=NOW)
        evs = [Event(ts=w.start + 3600 * h, source="syslog", where="x", what="noise", sev="warn")
               for h in range(24)]
        burst = w.start + 10 * 3600
        evs += [Event(ts=burst + 60 * i, source="loki", where="nas/pihole", what="stopped sending logs",
                      sev="crit") for i in range(4)]
        evs += [Event(ts=burst + 200, source="docker-log", where="nas/app", what="db locked", sev="warn")]
        spots = bb.hot_spots(evs, w)
        assert spots and spots[0].crit == 4 and spots[0].start <= burst < spots[0].end
        assert spots[0].first.what == "stopped sending logs"
        cmd = bb.zoom_command(spots[0], w)
        assert cmd.startswith('atc blackbox --at "2026-12-23 ') and "--hours" in cmd

    def test_hot_spots_empty_when_quiet(self):
        w = make_window(None, 24, None, EST, now=NOW)
        assert bb.hot_spots([Event(ts=w.start, source="s", where="w", what="i", sev="info")], w) == []

    def test_markdown_shows_hot_spots_only_for_long_windows(self):
        w = make_window(None, 24, None, EST, now=NOW)
        src = SourceResult("loki", events=[Event(ts=w.start + 7200 + i, source="loki", where="h",
                                                 what="down", sev="crit") for i in range(3)])
        md = render_markdown(BlackboxDump(window=w, sources=[src]))
        assert "## Hot spots" in md and "zoom in: `atc blackbox --at" in md
        short = make_window(None, 2, None, EST, now=NOW)
        assert "## Hot spots" not in render_markdown(BlackboxDump(window=short, sources=[src]))
        assert "hot_spots" in to_json(BlackboxDump(window=w, sources=[src]))


def _dump() -> BlackboxDump:
    w = make_window("2026-12-22 03:10", 1, 30, EST, now=NOW)
    p = SourceResult("prometheus", stats=["0 alert firing span(s)"])
    p.events.append(Event(ts=w.start + 600, end=w.start + 900, source="prometheus", where="docker-1",
                          what="scrape target down: job=x (5m)", sev="crit"))
    lk = SourceResult("loki", notes=["capped"])
    lk.events.append(Event(ts=w.start + 60, source="docker-log", where="nas/app", what="db locked",
                           sev="warn", count=3, end=w.start + 120, detail="not seen before"))
    lk.background.append(Event(ts=w.start, end=w.end, source="journal", where="node-a", what="chronic",
                               sev="warn", count=90))
    d = SourceResult("docker", state=["docker-1: 39/39 running"], error="boom")
    return BlackboxDump(window=w, sources=[p, lk, d])


class TestRender:
    def test_markdown_sections_and_order(self):
        md = render_markdown(_dump())
        for head in ("## Verdict", "## Timeline", "## Background", "## Sources", "## Collection problems"):
            assert head in md
        tl = md[md.index("## Timeline"):md.index("## Background")]
        assert tl.index("db locked") < tl.index("scrape target down")  # time order
        assert "1 critical, 1 warning" in md
        assert "**CRIT** prometheus · docker-1" in md
        assert "×3 db locked" in md and "not seen before" in md
        assert "now (collection time, not incident time)" in md
        assert "Incident time (--at): 2026-12-22T03:10:00-05:00" in md
        assert "docker: boom" in md

    def test_quiet_window(self):
        w = make_window(None, 1, None, EST, now=NOW)
        md = render_markdown(BlackboxDump(window=w, sources=[SourceResult("prometheus")]))
        assert "No critical or warning events" in md

    def test_json_shape(self):
        j = to_json(_dump())
        json.dumps(j)  # serialisable
        assert j["verdict"] == {"crit": 1, "warn": 1, "info": 0, "sources_with_errors": ["docker"]}
        assert j["events"][0]["ts"].startswith("2026-12-22T02:11") and j["events"][0]["count"] == 3
        assert j["window"]["anchor"] == "2026-12-22T03:10:00-05:00"
        assert j["background"][0]["what"] == "chronic"

    def test_select_timeline_cap_drops_info_first(self):
        evs = [Event(ts=i, source="s", where="w", what=str(i), sev="info") for i in range(10)]
        evs.append(Event(ts=99, source="s", where="w", what="big", sev="crit"))
        kept, dropped = select_timeline(evs, cap=3)
        assert dropped == 8 and "big" in [e.what for e in kept]
        assert [e.ts for e in kept] == sorted(e.ts for e in kept)


# ── collectors (stubbed I/O) ─────────────────────────────────────────────────

class TestSshUser:
    def test_guest_user_fallback(self):
        from config import SSHConfig
        ssh = SSHConfig(guest_users={"docker-1": "dmp"})
        assert bb.ssh_user_for("docker-1", None, ssh) == "dmp"
        assert bb.ssh_user_for("docker-1", "ops", ssh) == "ops"
        assert bb.ssh_user_for("other", None, ssh) is None

    def test_login_banner_is_detected(self):
        assert bb._LOGIN_REFUSED.search('Please login as the user "dmp" rather than the user "root".')


def _w(seconds=3600) -> Window:
    return Window(start=NOW - seconds, end=NOW, tz=EST, collected_at=NOW)


class TestPrometheusCollector:
    def test_alerts_targets_reboots_and_restarts(self, monkeypatch):
        from lib import prometheus

        w = _w(3600)
        step = bb.pick_step(w.seconds)
        grid = [w.start + i * step for i in range(int(w.seconds / step) + 1)]

        def fake_range(cfg, q, start, end, step_s, timeout=30):
            R = prometheus.RangeResult
            if q == "count(up)":
                return [R(metric={}, values=[(t, 5) for t in grid])]
            if q.startswith("ALERTS"):
                return [R(metric={"alertname": "HostDown", "severity": "critical", "instance": "n1"},
                          values=[(grid[2], 1), (grid[3], 1)])]
            if q == "up == 0":
                return [R(metric={"job": "cadvisor", "instance": "c:8080"}, values=[(grid[5], 0)])]
            if q == "node_boot_time_seconds":
                return [R(metric={"instance": "n1"}, values=[(t, w.start + 100) for t in grid])]
            if q.startswith("max by (name, job)"):
                return [R(metric={"name": "app", "job": "cadvisor"},
                          values=[(t, w.start - 999 if t < grid[10] else grid[10]) for t in grid]),
                        R(metric={"name": "gone", "job": "cadvisor"}, values=[(grid[0], w.start - 5000)])]
            return []

        monkeypatch.setattr(prometheus, "query_range_between", fake_range)
        monkeypatch.setattr(prometheus, "query", lambda *a, **k: [])
        cfg = type("C", (), {"prometheus": object()})()
        r = bb.collect_prometheus(cfg, w)
        whats = [e.what for e in r.events]
        assert any("alert HostDown firing" in x for x in whats)
        assert any("scrape target down: job=cadvisor" in x for x in whats)
        assert "host booted (reboot or power loss)" in whats
        assert "container app (re)started" in whats
        assert any("container gone stopped reporting" in x for x in whats)
        assert not r.error

    def test_prometheus_outage_is_reported(self, monkeypatch):
        from lib import prometheus

        w = _w(3600)
        step = bb.pick_step(w.seconds)

        def fake_range(cfg, q, start, end, step_s, timeout=30):
            if q == "count(up)":  # data only in the first 10 minutes
                return [prometheus.RangeResult(metric={}, values=[(w.start + i * step, 5) for i in range(int(600 / step))])]
            return []

        monkeypatch.setattr(prometheus, "query_range_between", fake_range)
        monkeypatch.setattr(prometheus, "query", lambda *a, **k: [])
        r = bb.collect_prometheus(type("C", (), {"prometheus": object()})(), w)
        assert any("Prometheus recorded nothing" in e.what for e in r.events)


class TestHomeAssistantCollector:
    def test_burst_ignores_chronic_flappers(self, monkeypatch):
        from lib import ha

        w = _w(3600)
        t0 = datetime.fromtimestamp(w.start + 600, UTC)

        def when(dt):
            return dt.isoformat()

        entries = []
        for i in range(10):  # 10 NAS entities drop together
            entries.append({"when": when(t0), "name": f"NAS sensor {i}", "state": "unavailable"})
        for k in range(5):  # TV flaps all the time
            entries.append({"when": when(t0 + timedelta(minutes=10 * k)), "name": "TV", "state": "unavailable"})
        entries.append({"when": when(t0), "domain": "homeassistant", "message": "started", "name": "HA"})
        monkeypatch.setattr(ha, "fetch_logbook", lambda *a, **k: entries)
        monkeypatch.setattr(ha, "fetch_persistent_notifications", lambda *a, **k: [])
        r = bb.collect_homeassistant(type("C", (), {"ha": object()})(), w)
        bursts = [e for e in r.events if "went unavailable" in e.what]
        assert len(bursts) == 1 and bursts[0].count == 10 and "TV" not in bursts[0].what
        assert any(e.what == "Home Assistant started" for e in r.events)


# ── library changes ──────────────────────────────────────────────────────────

class TestPortainerWindowing:
    def test_events_params_always_have_until(self):
        from lib.portainer import container_events_params
        p = container_events_params(3600, now=1_800_000_000)
        assert p["until"] == 1_800_000_000 and p["since"] == 1_800_000_000 - 3600
        p2 = container_events_params(600, until_ts=1_700_000_000)
        assert (p2["since"], p2["until"]) == (1_699_999_400, 1_700_000_000)

    def test_log_params_until(self):
        from lib.portainer import log_query_params
        p = log_query_params(600, 100, now=1_700_000_000, until_ts=1_700_000_000)
        assert p["since"] == 1_699_999_400 and p["until"] == 1_700_000_000
        assert "until" not in log_query_params(600, 100, now=1_700_000_000)

    def test_ongoing_outage_runs_to_window_end(self):
        from lib.portainer import outages_from_events
        ev = [{"time": 1000, "Action": "die", "Actor": {"Attributes": {"name": "x", "exitCode": "137"}}}]
        o = outages_from_events("env", ev, end_ts=1000 + 600)
        assert o[0].ended_at == "ongoing" and o[0].duration_min == 10 and o[0].exit_code == "137"


def _client_factory(handler):
    real = httpx.Client

    def _make(*args, **kwargs):
        kwargs.pop("verify", None)
        kwargs["transport"] = httpx.MockTransport(handler)
        return real(*args, **kwargs)
    return _make


class TestHttpHelpers:
    def test_prometheus_query_at_and_between(self, monkeypatch):
        from config import PrometheusConfig
        from lib import prometheus

        seen = []

        def handler(req: httpx.Request):
            seen.append(dict(req.url.params))
            if req.url.path.endswith("/query"):
                return httpx.Response(200, json={"status": "success", "data": {"result": []}})
            return httpx.Response(200, json={"status": "success", "data": {"result": [
                {"metric": {"a": "b"}, "values": [[10, "1"], [20, "2"]]}]}})

        monkeypatch.setattr(prometheus.httpx, "Client", _client_factory(handler))
        cfg = PrometheusConfig(host="p", port=9090, https=False, verify_ssl=False)
        prometheus.query(cfg, "up", at=123.0)
        out = prometheus.query_range_between(cfg, "up", 100, 200, 15)
        assert seen[0]["time"] == "123.0"
        assert (seen[1]["start"], seen[1]["end"], seen[1]["step"]) == ("100", "200", "15")
        assert out[0].values == [(10.0, 1.0), (20.0, 2.0)]

    def test_loki_metric_range(self, monkeypatch):
        from config import LokiConfig
        from lib import loki

        def handler(req: httpx.Request):
            assert req.url.params["step"] == "60s"
            return httpx.Response(200, json={"data": {"result": [
                {"metric": {"host": "h"}, "values": [[1700000000, "5"], [1700000060, "7"]]}]}})

        monkeypatch.setattr(loki.httpx, "Client", _client_factory(handler))
        out = loki.metric_range(LokiConfig(host="l", port=3100, https=False, verify_ssl=False),
                                "q", 1_700_000_000, 1_700_000_120, 60)
        assert out == [{"labels": {"host": "h"}, "values": [(1700000000.0, 5.0), (1700000060.0, 7.0)]}]

    def test_ha_logbook_passes_end_time(self, monkeypatch):
        from config import HAConfig
        from lib import ha

        def handler(req: httpx.Request):
            assert req.url.path == "/api/logbook/2026-12-22T00:00:00+00:00"
            assert req.url.params["end_time"] == "2026-12-22T01:00:00+00:00"
            return httpx.Response(200, json=[{"when": "x"}])

        monkeypatch.setattr(ha.httpx, "Client", _client_factory(handler))
        cfg = HAConfig(host="ha", token="t")
        assert ha.fetch_logbook(cfg, "2026-12-22T00:00:00+00:00", "2026-12-22T01:00:00+00:00") == [{"when": "x"}]


# ── CLI ──────────────────────────────────────────────────────────────────────

class TestCli:
    def _run(self, monkeypatch, tmp_path, *args):
        import cli

        captured = {}

        async def fake_collect(cfg, window, all_containers=False):
            captured["window"] = window
            return _dump()

        monkeypatch.setattr(cli, "_load", lambda *a, **k: object())
        monkeypatch.setattr(cli._bb, "collect_all", fake_collect)
        monkeypatch.chdir(tmp_path)
        res = CliRunner().invoke(cli.app, ["blackbox", *args])
        return res, captured

    def test_writes_markdown_file(self, monkeypatch, tmp_path):
        res, cap = self._run(monkeypatch, tmp_path, "--tz", "America/New_York", "--hours", "3")
        assert res.exit_code == 0, res.output
        files = list(tmp_path.glob("blackbox-*.md"))
        assert len(files) == 1 and "## Timeline" in files[0].read_text()
        assert cap["window"].seconds == 3 * 3600

    def test_json_to_stdout(self, monkeypatch, tmp_path):
        res, cap = self._run(monkeypatch, tmp_path, "--at", "2026-12-22 03:10", "--tz", "America/New_York",
                             "-o", "json", "--out", "-")
        assert res.exit_code == 0, res.output
        body = res.stdout[res.stdout.index("{"):]
        assert json.loads(body)["verdict"]["crit"] == 1
        assert cap["window"].anchor == datetime(2026, 12, 22, 3, 10, tzinfo=EST).timestamp()

    def test_bad_inputs_exit_2(self, monkeypatch, tmp_path):
        assert self._run(monkeypatch, tmp_path, "-o", "xml")[0].exit_code == 2
        assert self._run(monkeypatch, tmp_path, "--at", "whenever")[0].exit_code == 2
        assert self._run(monkeypatch, tmp_path, "--tz", "Mars/Olympus")[0].exit_code == 2
