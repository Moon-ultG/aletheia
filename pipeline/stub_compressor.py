import json
from http.server import BaseHTTPRequestHandler, HTTPServer


class StubHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length) or b"{}")
        print("STUB COMPRESSOR received:", json.dumps(body)[:300])
        resp = {
            "session_id": body.get("session_id"),
            "compression_run_id": "stub-run-id-123",
            "blocks_evicted": len(body.get("blocks", [])),
            "summary_text": f"[STUB SUMMARY of {len(body.get('blocks', []))} blocks]",
            "stats": {"raw_byte_length": 1000, "summary_byte_length": 40, "compression_ratio": 0.04},
        }
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(resp).encode())

    def log_message(self, format, *args):
        pass  # quiet


if __name__ == "__main__":
    HTTPServer(("0.0.0.0", 5001), StubHandler).serve_forever()
