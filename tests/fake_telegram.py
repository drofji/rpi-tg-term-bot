"""A small stand-in for the Telegram Bot API, on a free local port."""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class FakeTelegram:
    def __init__(self):
        self.calls = []        # (method, params) of every successful call
        self.updates = []
        self.faults = {}       # method -> list of "429", "502", "drop", "400"
        self.files = {}        # file_id -> bytes
        self.delays = {}       # file_id -> seconds before the download answers
        self.cond = threading.Condition()
        self.next_update = 1
        self.next_message = 100
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, code, body, kind="application/json"):
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                file_id = self.path.rsplit("/", 1)[-1]
                time.sleep(fake.delays.get(file_id, 0))
                self.reply(200, fake.files.get(file_id, b""), "application/octet-stream")

            def do_POST(self):
                method = self.path.rsplit("/", 1)[-1]
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                if self.headers["Content-Type"].startswith("application/json"):
                    params = json.loads(raw)
                else:
                    params = {"body": raw.decode("utf-8", "replace")}
                with fake.cond:
                    queue = fake.faults.get(method)
                    fault = queue.pop(0) if queue else None
                if fault == "drop":
                    self.close_connection = True
                    return
                if fault == "429":
                    return self.reply(429, {"ok": False, "description": "Too Many Requests",
                                            "parameters": {"retry_after": 0.05}})
                if fault == "502":
                    return self.reply(502, b"<html>Bad Gateway</html>", "text/html")
                if fault == "400":
                    return self.reply(400, {"ok": False, "description": "Bad Request"})
                self.reply(200, {"ok": True, "result": fake.result(method, params)})

        class Server(ThreadingHTTPServer):
            def handle_error(self, request, client_address):
                pass    # a bot that is stopped drops its connections

        self.server = Server(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def result(self, method, params):
        with self.cond:
            if method == "getUpdates":
                end = time.time() + min(params.get("timeout", 0), 0.1)
                while True:
                    found = [u for u in self.updates if u["update_id"] >= params.get("offset", 0)]
                    if found or time.time() >= end:
                        break
                    self.cond.wait(end - time.time())
                self.calls.append((method, params))
                return found
            if method in ("sendMessage", "sendDocument"):
                self.next_message += 1
                params["message_id_sent"] = self.next_message
            self.calls.append((method, params))
            self.cond.notify_all()
            if method == "getFile":
                return {"file_path": f"files/{params['file_id']}"}
            return {"message_id": self.next_message}

    def push(self, **update):
        with self.cond:
            update["update_id"] = self.next_update
            self.next_update += 1
            self.updates.append(update)
            self.cond.notify_all()

    def texts(self, *methods):
        methods = methods or ("sendMessage", "editMessageText")
        with self.cond:
            return [p["text"] for m, p in self.calls if m in methods]

    def of(self, method):
        with self.cond:
            return [p for m, p in self.calls if m == method]
