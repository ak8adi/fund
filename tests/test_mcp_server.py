"""Tests für den Fund MCP-Server (Stdio JSON-RPC, Streamable HTTP /mcp und alle 12 Tools)."""

import json
import os
from pathlib import Path
import subprocess

from fastapi.testclient import TestClient

from fundus import ai, db, mcp_server, runner, scoring
from fundus.models import Listing
from fundus.web import app as webapp


def _call(name: str, arguments: dict | None = None):
    resp = mcp_server.handle_jsonrpc({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments or {}},
    })
    assert resp and "result" in resp and not resp["result"]["isError"], resp
    return json.loads(resp["result"]["content"][0]["text"])


def test_mcp_protocol_and_all_tools(monkeypatch):
    scans: list[list[int] | None] = []
    monkeypatch.setattr(runner, "run_in_background", lambda trig, ids=None: scans.append(ids) or True)
    monkeypatch.setattr(ai, "start_background_evaluation", lambda sid: None)

    init_resp = mcp_server.handle_jsonrpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert init_resp["result"]["protocolVersion"] == mcp_server.PROTOCOL_VERSION
    assert init_resp["result"]["serverInfo"]["name"] == "fund"

    list_resp = mcp_server.handle_jsonrpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
    names = {t["name"] for t in list_resp["result"]["tools"]}
    assert len(names) == 12
    assert {
        "fund_get_overview", "fund_get_offers", "fund_get_group_offers",
        "fund_create_search", "fund_update_search", "fund_delete_search",
        "fund_manage_group", "fund_mark_offer", "fund_save_advisor_briefing",
        "fund_get_advisor_state", "fund_trigger_scan", "fund_get_status",
    } == names

    created = _call("fund_create_search", {
        "query": "ThinkCentre Tiny",
        "alt_queries": ["Lenovo Tiny"],
        "exclude": "defekt",
        "max_price": 220,
        "requirements": "mind. 16GB RAM",
        "trigger_scan": True,
    })
    sid = created["search"]["id"]
    assert created["search"]["query"] == "ThinkCentre Tiny"
    assert [sid] in scans

    for i, p in enumerate((160, 190, 210)):
        l = Listing(platform="tutti", external_id=f"m{i}", title=f"ThinkCentre Tiny #{i}", url=f"https://x/m{i}",
                    price=p, description_full="16GB RAM, top Zustand")
        db.upsert_listing(l, "neutral", [])
        db.add_hit(sid, l.key, True)
        db.update_hit_ai(sid, l.key, True, "passt", "gut", "ja", req="ja")
    scoring.rescore_search(sid)

    ov = _call("fund_get_overview")
    assert any(s["id"] == sid for s in ov["searches"])

    offers = _call("fund_get_offers", {"search_id": sid})
    assert len(offers["offers"]) == 3

    _call("fund_mark_offer", {"search_id": sid, "listing_key": "tutti:m0", "action": "favorite"})
    assert len(db.favorites_for_search(sid)) == 1
    _call("fund_mark_offer", {"search_id": sid, "listing_key": "tutti:m2", "action": "defective", "note": "kein Bild"})
    assert len(_call("fund_get_offers", {"search_id": sid})["offers"]) == 2
    _call("fund_mark_offer", {"search_id": sid, "listing_key": "tutti:m1", "action": "hide"})
    assert len(_call("fund_get_offers", {"search_id": sid})["offers"]) == 1
    _call("fund_mark_offer", {"search_id": sid, "listing_key": "tutti:m1", "action": "restore"})
    assert len(_call("fund_get_offers", {"search_id": sid})["offers"]) == 2

    grp = _call("fund_manage_group", {"group_name": "HomeServer", "search_ids": [sid], "requirements": "ab M720q"})
    assert grp["scope_key"] == "g:homeserver"
    assert len(_call("fund_get_group_offers", {"group_name": "HomeServer"})["searches"]) == 1

    upd = _call("fund_update_search", {"search_id": sid, "max_price": 200, "trigger_scan": False})
    assert upd["search"]["max_price"] == 200

    _call("fund_save_advisor_briefing", {
        "scope_key": "g:homeserver",
        "briefing": "Fazit: ab M720q ideal.",
        "preferences": "mind. 16GB RAM",
        "questions": [{"q": "Budget fix?", "options": ["ja", "flexibel"]}],
    })
    st = _call("fund_get_advisor_state", {"scope_key": "g:homeserver"})
    assert st["memory"]["preferences"] == "mind. 16GB RAM"
    assert len(st["messages"]) == 1

    assert _call("fund_get_status")["version"]
    assert _call("fund_trigger_scan", {"search_id": sid})["ok"] is True

    deleted = _call("fund_delete_search", {"search_id": sid})
    assert deleted["deleted_id"] == sid and db.get_search(sid) is None


def test_mcp_http_and_stdio_subprocess(tmp_path):
    with TestClient(webapp.app) as client:
        r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 10, "method": "tools/list", "params": {}})
        assert r.status_code == 200
        assert len(r.json()["result"]["tools"]) == 12
        notif = client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"})
        assert notif.status_code == 202

    repo = Path(__file__).resolve().parent.parent
    py = repo / ".venv" / "bin" / "python"
    env = {
        **os.environ,
        "FUNDUS_CONFIG": str(tmp_path / "nope.yaml"),
        "FUNDUS_DATA_DIR": str(tmp_path / "data"),
        "FUNDUS_SCHEDULE_TIMES": "",
    }
    stdin_payload = "\n".join([
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "fund_get_status", "arguments": {}}}),
    ]) + "\n"
    proc = subprocess.run([str(py), "-m", "fundus.mcp_server"], input=stdin_payload, text=True, capture_output=True, env=env, cwd=str(repo), timeout=20)
    assert proc.returncode == 0, proc.stderr
    lines = [json.loads(line) for line in proc.stdout.strip().splitlines()]
    assert len(lines) == 2 and lines[0]["id"] == 1 and lines[1]["id"] == 2
    assert not lines[1]["result"]["isError"]


def test_mcp_eager_runner_spec_fields_and_live_forward(monkeypatch):
    assert hasattr(mcp_server, "runner")

    sid = db.save_search({"query": "MacBook Pro 16"})
    for i, p in enumerate((750, 900, 1000)):
        l = Listing(platform="tutti", external_id=f"sp{i}", title=f"MacBook Pro 16 {i}", url=f"https://www.tutti.ch/de/vi/{500 + i}", price=p)
        db.upsert_listing(l, "ok", [])
        db.add_hit(sid, l.key, False)
        db.update_hit_ai(sid, l.key, True, "passt", "sehr gut")
        db.update_hit_valuation(sid, l.key, 1200.0, "M1 Pro · 16GB · 1TB")
    scoring.rescore_search(sid)

    ov = _call("fund_get_overview")
    s_ov = next(s for s in ov["searches"] if s["id"] == sid)
    assert s_ov["top_deals"][0]["spec"] == "M1 Pro · 16GB · 1TB"

    # Mit gesetztem FUNDUS_CONFIG wird nie weitergeleitet
    req = {"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "fund_get_overview", "arguments": {}}}
    assert mcp_server._forward_to_live_server(req) is None

    # Ohne FUNDUS_CONFIG wird an Live-Server /mcp weitergeleitet
    monkeypatch.delenv("FUNDUS_CONFIG", raising=False)
    monkeypatch.setattr(mcp_server, "get_config", lambda: {"web": {"port": 8199}})

    class FakeResp:
        status_code = 200
        def json(self):
            return {"jsonrpc": "2.0", "id": 9, "result": {"content": [], "isError": False}}

    seen = []
    monkeypatch.setattr(mcp_server.httpx, "post", lambda url, **kw: seen.append(url) or FakeResp())
    forwarded = mcp_server._forward_to_live_server(req)
    assert forwarded is not None and forwarded["id"] == 9
    assert seen == ["http://127.0.0.1:8199/mcp"]


def test_mcp_search_shipping_and_area_fields(monkeypatch):
    monkeypatch.setattr(runner, "run_in_background", lambda *a, **kw: True)
    monkeypatch.setattr(ai, "start_background_evaluation", lambda sid: None)

    created = _call("fund_create_search", {
        "query": "Charlie Crane Levo",
        "require_shipping": True,
        "near_place": "Winterthur",
        "near_km": 60,
        "trigger_scan": False,
    })
    s = created["search"]
    sid = s["id"]
    assert s["require_shipping"] == 1
    assert s["near_place"] == "Winterthur"
    assert s["near_km"] == 60

    l_pick = Listing(platform="kleinanzeigen", external_id="p99", title="Charlie Crane Levo",
                     url="https://x/p99", price=115, currency="EUR", location="10119 Prenzlauer Berg", shipping="nein")
    db.upsert_listing(l_pick, "neutral", [])
    db.add_hit(sid, l_pick.key, False)
    db.update_hit_ai(sid, l_pick.key, True, "Levo", "gut", "nein")

    ov = _call("fund_get_overview")
    s_ov = next(x for x in ov["searches"] if x["id"] == sid)
    assert s_ov["require_shipping"] is True
    off = _call("fund_get_offers", {"search_id": sid, "include_ko": True})
    assert off["search"]["require_shipping"] is True
    assert off["search"]["near_place"] == "Winterthur"
    assert off["search"]["near_km"] == 60

    # Wechsel auf nur Versand ohne Nähe muss Abholangebot sofort als NO_SHIPPING markieren
    _call("fund_update_search", {"search_id": sid, "near_km": None, "near_place": None, "trigger_scan": False})
    h = db.hits_for_search(sid, include_hidden=True)[0]
    assert h["ai_relevant"] == 0 and h["ai_reason"] == db.NO_SHIPPING

    # Und zurück auf Versand + 60 km Winterthur öffnet Treffer wieder zur Neubewertung
    upd = _call("fund_update_search", {"search_id": sid, "near_km": 60, "near_place": "Winterthur", "trigger_scan": False})
    assert upd["reevaluated"] is True
    assert db.hits_for_search(sid, include_hidden=True)[0]["ai_relevant"] is None
