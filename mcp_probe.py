"""Minimal MCP client used only to *test* a URL-based MCP server from Settings: it runs the
handshake (initialize) and lists the server's tools, over MCP's Streamable HTTP transport.
The model itself talks to MCP servers through LM Studio, not through this module."""
import json

import requests

PROTOCOL = "2025-06-18"


def _rpc_result(response, want_id):
    """A JSON-RPC response arrives either as plain JSON or as Server-Sent Events."""
    ctype = response.headers.get("Content-Type", "")
    if "text/event-stream" in ctype:
        for raw in response.iter_lines(decode_unicode=False):
            line = (raw or b"").decode("utf-8", errors="replace")
            if not line.startswith("data:"):
                continue
            try:
                msg = json.loads(line[5:].strip())
            except json.JSONDecodeError:
                continue
            if isinstance(msg, dict) and msg.get("id") == want_id:
                return msg
        raise ValueError("the event stream ended without a reply")
    msg = response.json()
    if isinstance(msg, list):
        msg = next((m for m in msg if isinstance(m, dict) and m.get("id") == want_id), None)
    if not isinstance(msg, dict):
        raise ValueError("unexpected reply")
    return msg


def probe(url, headers=None, timeout=12):
    """Returns {"ok", "message", "server", "tools": [{"name", "description"}]}."""
    base = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream", **(headers or {})}
    s = requests.Session()
    try:
        r = s.post(url, headers=base, stream=True, timeout=(5, timeout), json={
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": PROTOCOL, "capabilities": {},
                       "clientInfo": {"name": "localgrid-test", "version": "1.0"}}})
        if r.status_code in (401, 403):
            return {"ok": False, "message": f"The server refused the credentials (HTTP {r.status_code}). Check the headers."}
        if r.status_code == 404 or r.status_code == 405:
            return {"ok": False, "message": f"HTTP {r.status_code}: no MCP endpoint at this URL (it must support "
                                            "the Streamable HTTP transport; older SSE-only servers can't be tested here)."}
        if not r.ok:
            return {"ok": False, "message": f"HTTP {r.status_code}: {r.text[:200]}"}
        init = _rpc_result(r, 1)
        r.close()
        if "error" in init:
            return {"ok": False, "message": f"initialize failed: {init['error'].get('message', init['error'])}"}
        info = (init.get("result") or {}).get("serverInfo") or {}
        sid = r.headers.get("Mcp-Session-Id")
        follow = {**base, "MCP-Protocol-Version": (init.get("result") or {}).get("protocolVersion", PROTOCOL)}
        if sid:
            follow["Mcp-Session-Id"] = sid
        s.post(url, headers=follow, timeout=(5, timeout),
               json={"jsonrpc": "2.0", "method": "notifications/initialized"}).close()
        r = s.post(url, headers=follow, stream=True, timeout=(5, timeout),
                   json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        if not r.ok:
            return {"ok": False, "message": f"tools/list failed: HTTP {r.status_code}"}
        listed = _rpc_result(r, 2)
        r.close()
        if "error" in listed:
            return {"ok": False, "message": f"tools/list failed: {listed['error'].get('message', listed['error'])}"}
        tools = [{"name": t.get("name"), "description": " ".join(str(t.get("description") or "").split())[:200]}
                 for t in (listed.get("result") or {}).get("tools", []) if isinstance(t, dict) and t.get("name")]
        if sid:   # be polite: end the test session
            try:
                s.delete(url, headers=follow, timeout=(3, 5)).close()
            except requests.RequestException:
                pass
        name = info.get("name") or "MCP server"
        return {"ok": True, "server": name, "tools": tools,
                "message": f"Connected to {name}{' ' + info['version'] if info.get('version') else ''} · {len(tools)} tool(s)."}
    except requests.Timeout:
        return {"ok": False, "message": "Timed out."}
    except requests.RequestException as exc:
        return {"ok": False, "message": f"Cannot reach the server: {exc.__class__.__name__}"}
    except (ValueError, KeyError) as exc:
        return {"ok": False, "message": f"Not an MCP reply: {exc}"}
    finally:
        s.close()
