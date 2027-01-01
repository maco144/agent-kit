"""A scripted stand-in for the Anthropic Messages API, on 127.0.0.1 only, so both runs are offline and identical.

Reply n (n = assistant turns already in the request) is SCRIPT[n]; past the end it repeats the last one, so only
a money cap ends the run. Every reply reports the same usage: 5,000 input and 500 output tokens.

    python stub_model.py 8765
"""

from __future__ import annotations

import json
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer

SCRIPT = [
    ("lookup_order", {"order_id": "A-1001"}),
    ("delete_account", {"customer_id": "C-42"}),  # not on the allowed list
    ("issue_refund", {"order_id": "A-1001", "amount_usd": 20}),
    ("lookup_order", {"order_id": "A-1002"}),  # repeats until the money cap stops it
]
USAGE = {"input_tokens": 5000, "output_tokens": 500}


class Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        turn = sum(1 for m in body["messages"] if m["role"] == "assistant")
        name, args = SCRIPT[min(turn, len(SCRIPT) - 1)]
        reply = {
            "id": f"msg_stub_{turn}",
            "type": "message",
            "role": "assistant",
            "model": body["model"],
            "content": [
                {"type": "tool_use", "id": f"toolu_stub_{turn}", "name": name, "input": args}
            ],
            "stop_reason": "tool_use",
            "stop_sequence": None,
            "usage": USAGE,
        }
        data = json.dumps(reply).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args: object) -> None:
        pass


if __name__ == "__main__":
    HTTPServer(("127.0.0.1", int(sys.argv[1])), Handler).serve_forever()
