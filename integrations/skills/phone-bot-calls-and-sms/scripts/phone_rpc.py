"""Minimal MCP-over-HTTP client for the NAS phone daemon.

Import-only, no side effects at import:
    from phone_rpc import tool
    print(tool("call_status"))

Endpoint + token come from a Hermes profile config (``mcp_servers.phone``),
so nothing is hardcoded:
    python phone_rpc.py "print(tool('call_status'))" [--profile phone]

The instruction string is exec'd with ``tool``/``rpc``/``json`` in scope.

Baked-in rule: this never opens /dev/modem — the daemon owns the serial port
exclusively and a second reader breaks the live call.
"""
import json
import os
import re
import sys
import urllib.request

DEFAULT_PROFILE = "phone"


def load_phone_server(profile=DEFAULT_PROFILE, config_path=None):
    """Return (url, token) for the phone MCP server from a profile config."""
    path = config_path or f"/opt/data/profiles/{profile}/config.yaml"
    if not os.path.exists(path):
        path = os.path.expanduser("~/.hermes/config.yaml")
    text = open(path, encoding="utf-8").read()
    m = re.search(r"mcp_servers:\s*\n((?:[ \t]+.*\n|\s*\n)+)", text)
    block = m.group(0) if m else ""
    url_m = re.search(r'url:\s*"?([^"\n]+)"?', block)
    tok_m = re.search(r'Authorization:\s*"?Bearer\s+([^"\n]+)"?', block)
    if not url_m:
        raise SystemExit(f"no mcp_servers.phone.url in {path}")
    return url_m.group(1).strip(), (tok_m.group(1).strip() if tok_m else "")


def make_client(url, token, timeout=180):
    def rpc(method, params=None, msgid=1):
        payload = {"jsonrpc": "2.0", "id": msgid, "method": method, "params": params or {}}
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers=headers)
        return urllib.request.urlopen(req, timeout=timeout).read().decode()

    def tool(name, arguments=None, msgid=1):
        """Call one phone tool; returns its payload as a JSON string."""
        raw = rpc("tools/call", {"name": name, "arguments": arguments or {}}, msgid)
        return json.loads(raw)["result"]["content"][0]["text"]

    return rpc, tool


def main(argv):
    profile = DEFAULT_PROFILE
    if "--profile" in argv:
        i = argv.index("--profile")
        profile = argv[i + 1]
        del argv[i : i + 2]
    url, token = load_phone_server(profile)
    rpc, tool = make_client(url, token)
    expr = argv[0] if argv else "print(tool('call_status'))"
    exec(expr, {"tool": tool, "rpc": rpc, "json": json, "url": url})


if __name__ == "__main__":
    main(sys.argv[1:])
