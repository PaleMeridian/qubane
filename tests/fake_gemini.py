"""A stand-in for Google's model, for tests with the real agy: python fake_gemini.py script.json seen.jsonl
The script is a list of replies, each a list of ["text", ...], ["think", ...], ["tool", name, input], ["wait", seconds] or
["error", status, name, message]. It's read again whenever it has changed."""

import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SCRIPT, SEEN = sys.argv[1:3]
state, lock = {"script": [], "at": 0}, threading.Lock()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        with lock:
            at = os.stat(SCRIPT).st_mtime_ns if os.path.exists(SCRIPT) else 0
            if at != state["at"]:
                with open(SCRIPT, encoding="utf-8") as f:
                    state.update(script=json.load(f), at=at)
            with open(SEEN, "a", encoding="utf-8") as f:
                f.write(json.dumps({"path": self.path, "body": body}) + "\n")
            reply = [["text", "A fitting title"]] if "flash" in self.path or "Give this chat a title of 2 to" in json.dumps(body) else state["script"].pop(0) if state["script"] else [["text", "Done."]]
        if reply[0][0] == "error":
            self.send_response(reply[0][1])
            self.send_header("content-type", "application/json")
            self.end_headers()
            return self.wfile.write(json.dumps({"error": {"code": reply[0][1], "status": reply[0][2], "message": reply[0][3]}}).encode())
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()
        parts = [p for p in reply if p[0] != "wait"]
        for p in reply:
            if p[0] == "wait":
                time.sleep(p[1])
                continue
            part = {"text": lambda: {"text": p[1]}, "think": lambda: {"text": p[1], "thought": True},
                    "tool": lambda: {"functionCall": {"name": "mcp_qubane_" + p[1], "args": dict(p[2], toolSummary="Something")}, "thoughtSignature": "c2ln"}}[p[0]]()
            data = {"candidates": [{"content": {"role": "model", "parts": [part]}, "index": 0}], "modelVersion": "x", "responseId": "r"}
            if p is parts[-1]:
                data["candidates"][0]["finishReason"] = "STOP"
                data["usageMetadata"] = {"promptTokenCount": 1000, "candidatesTokenCount": 50, "totalTokenCount": 1050, "cachedContentTokenCount": 600}
            try:
                self.wfile.write(b"data: " + json.dumps(data).encode() + b"\r\n\r\n")
                self.wfile.flush()
            except OSError:
                return


ThreadingHTTPServer(("127.0.0.1", 9955), Handler).serve_forever()
