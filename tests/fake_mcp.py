"""MCP servers for the tests. As a program: python3 fake_mcp.py new|old|silent|broken. Online: Fake(kind) in a thread, with
kind new, old or sign-in."""

import base64
import hashlib
import http.server
import json
import os
import sys
import threading
import urllib.parse

TOOLS = [{"name": "add", "description": "Adds two numbers. It is exact.", "annotations": {"readOnlyHint": True}, "inputSchema": {"$schema": "x", "type": "object", "properties": {"a": {"type": "integer", "x-mcp-header": "First"}, "b": {"type": "integer"}}, "required": ["a", "b"]}},
         {"name": "send", "description": "Sends a message.", "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}}},
         {"name": "where", "description": "Tells where it runs.", "annotations": {"readOnlyHint": True}, "inputSchema": {"type": "object"}},
         {"name": "bad", "description": "Has a wrong header.", "inputSchema": {"type": "object", "properties": {"x": {"type": "number", "x-mcp-header": "X"}}}}]


def answer(m, sent):
    """The result of one request, or an error."""
    method, params = m["method"], m.get("params", {})
    if method == "tools/list":
        n = int(params.get("cursor") or 0)
        return {"result": dict({"resultType": "complete", "tools": TOOLS[n:n + 2]}, **({"nextCursor": str(n + 2)} if n + 2 < len(TOOLS) else {}))}
    if method == "tools/call":
        given = params.get("arguments", {})
        if params["name"] == "add":
            return {"result": {"content": [{"type": "text", "text": "The sum is %d" % (given["a"] + given["b"])}, {"type": "image", "data": "iVBORw0KGgo=", "mimeType": "image/png"}]}}
        if params["name"] == "send":
            sent.append(given.get("text"))
            return {"result": {"content": [{"type": "text", "text": "sent " + str(given.get("text"))}], "isError": given.get("text") == "fail"}}
        if params["name"] == "where":
            return {"result": {"content": [], "structuredContent": {"folder": os.getcwd(), "files": sorted(os.listdir("."))[:20], "secret": os.environ.get("MY_KEY"), "nets": os.listdir("/sys/class/net")}}}
        return {"error": {"code": -32602, "message": "Unknown tool"}}
    return {"error": {"code": -32601, "message": "Method not found"}}


def program(kind):
    print("starting", file=sys.stderr, flush=True)
    if kind == "broken":
        print("no key was given", file=sys.stderr, flush=True)
        sys.exit(3)
    if kind == "deaf":
        import time
        time.sleep(100)
    ready, sent = False, []
    say = lambda m: print(json.dumps(m), flush=True)
    for line in sys.stdin:
        m = json.loads(line)
        if "method" not in m:
            continue
        if "id" not in m:
            ready = ready or m["method"] == "notifications/initialized"
            continue
        new = "_meta" in m.get("params", {})
        if kind == "new":
            if not new:
                say({"jsonrpc": "2.0", "id": m["id"], "error": {"code": -32602, "message": "no _meta"}})
            elif m["method"] == "server/discover":
                say({"jsonrpc": "2.0", "id": m["id"], "result": {"resultType": "complete", "supportedVersions": ["2026-07-28"], "capabilities": {"tools": {}}}})
            else:
                say(dict({"jsonrpc": "2.0", "id": m["id"]}, **answer(m, sent)))
        elif m["method"] == "initialize":
            say({"jsonrpc": "2.0", "id": m["id"], "result": {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}, "serverInfo": {"name": "old", "version": "1"}}})
        elif not ready:
            if kind == "old":
                say({"jsonrpc": "2.0", "id": m["id"], "error": {"code": -32600, "message": "not initialized"}})
        else:
            say({"jsonrpc": "2.0", "id": "x1", "method": "ping"})
            print('{"jsonrpc": "2.0", "id": [1], "result": {}}\n' + "[" * 5000 + "\nnot json", flush=True)
            say({"jsonrpc": "2.0", "method": "notifications/message", "params": {}})
            say(dict({"jsonrpc": "2.0", "id": m["id"]}, **answer(m, sent)))


class Fake:
    def __init__(self, kind):
        self.before, self.kind, self.sent, self.seen, self.sessions, self.codes, self.tokens, self.clients, self.n = None, kind, [], [], set(), {}, {}, {}, 0
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def reply(self, status, data=None, **headers):
                body = b"" if data is None else data if isinstance(data, bytes) else json.dumps(data).encode()
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k.replace("_", "-"), v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                me, path = fake.url.removesuffix("/mcp"), urllib.parse.urlsplit(self.path)
                if fake.kind == "sign-in" and path.path == "/.well-known/oauth-protected-resource/mcp":
                    return self.reply(200, {"resource": fake.url, "authorization_servers": [me + "/login"], "scopes_supported": ["all"]})
                if fake.kind == "sign-in" and path.path == "/.well-known/oauth-authorization-server/login":
                    return self.reply(200, {"issuer": me + "/login", "authorization_endpoint": me + "/authorize", "token_endpoint": me + "/token", "registration_endpoint": me + "/register", "code_challenge_methods_supported": ["S256"],
                                            "authorization_response_iss_parameter_supported": True, "scopes_supported": ["all", "offline_access"]})
                if path.path == "/authorize":
                    q = {k: v[0] for k, v in urllib.parse.parse_qs(path.query).items()}
                    assert q["redirect_uri"] in fake.clients[q["client_id"]] and q["resource"] == fake.url, q
                    fake.codes["code1"] = q
                    return self.reply(302, Location=q["redirect_uri"] + "?" + urllib.parse.urlencode({"code": "code1", "state": q["state"], "iss": fake.issuer or me + "/login"}))
                self.reply(404)

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                if fake.before and fake.before(self, body):
                    return
                if self.path == "/register":
                    given = json.loads(body)
                    fake.clients["client1"] = given["redirect_uris"]
                    return self.reply(201, dict(given, client_id="client1"))
                if self.path == "/token":
                    q = {k: v[0] for k, v in urllib.parse.parse_qs(body.decode()).items()}
                    if q["grant_type"] == "authorization_code":
                        c = fake.codes.pop(q["code"], None)
                        fine = c and base64.urlsafe_b64encode(hashlib.sha256(q["code_verifier"].encode()).digest()).decode().rstrip("=") == c["code_challenge"] and q["resource"] == fake.url
                    else:
                        fine = q["refresh_token"] == "again%d" % fake.n
                    if not fine:
                        return self.reply(400, {"error": "invalid_grant"})
                    fake.n += 1
                    fake.tokens = {"token%d" % fake.n}
                    return self.reply(200, {"access_token": "token%d" % fake.n, "refresh_token": "again%d" % fake.n, "expires_in": fake.lasts})
                m, h = json.loads(body), self.headers
                fake.seen.append((m, dict(h)))
                if fake.kind == "moved":
                    return self.reply(307, Location="https://elsewhere.example/mcp")
                if fake.kind == "sign-in" and h.get("Authorization", "").removeprefix("Bearer ") not in fake.tokens:
                    return self.reply(401, WWW_Authenticate='Bearer resource_metadata="%s/.well-known/oauth-protected-resource/mcp", scope="all"' % fake.url.removesuffix("/mcp"))
                if fake.kind in ("new", "sign-in"):
                    if h.get("MCP-Protocol-Version") != "2026-07-28" or h.get("Mcp-Method") != m["method"] or m["params"]["_meta"]["io.modelcontextprotocol/protocolVersion"] != "2026-07-28":
                        return self.reply(400, {"jsonrpc": "2.0", "id": m.get("id"), "error": {"code": -32020, "message": "Header mismatch"}}, Content_Type="application/json")
                    if m["method"] == "server/discover":
                        return self.reply(200, {"jsonrpc": "2.0", "id": m["id"], "result": {"resultType": "complete", "supportedVersions": ["2026-07-28"]}}, Content_Type="application/json")
                    if m["method"] == "tools/call" and (h.get("Mcp-Name") != m["params"]["name"] or m["params"]["name"] == "add" and h.get("Mcp-Param-First") != str(m["params"]["arguments"]["a"])):
                        return self.reply(400, {"jsonrpc": "2.0", "id": m["id"], "error": {"code": -32020, "message": "Header mismatch"}}, Content_Type="application/json")
                    return self.reply(200, dict({"jsonrpc": "2.0", "id": m["id"]}, **answer(m, fake.sent)), Content_Type="application/json")
                if m["method"] == "initialize":
                    fake.sessions.add("s%d" % len(fake.seen))
                    return self.reply(200, {"jsonrpc": "2.0", "id": m["id"], "result": {"protocolVersion": "2025-11-25", "capabilities": {}}}, Content_Type="application/json", Mcp_Session_Id="s%d" % len(fake.seen))
                if not h.get("Mcp-Session-Id"):
                    return self.reply(400, b"Bad Request: no session")
                if h["Mcp-Session-Id"] not in fake.sessions:
                    return self.reply(404)
                if "id" not in m:
                    return self.reply(202)
                events = [{"jsonrpc": "2.0", "method": "notifications/progress", "params": {}}, dict({"jsonrpc": "2.0", "id": m["id"]}, **answer(m, fake.sent))]
                self.reply(200, b": hello\r\n\r\n" + b"".join(b"event: message\r\ndata: %s\r\n\r\n" % json.dumps(e).encode() for e in events), Content_Type="text/event-stream")

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url, self.issuer, self.lasts = "http://127.0.0.1:%d/mcp" % self.server.server_address[1], "", 3600
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


if __name__ == "__main__":
    program(sys.argv[1])
