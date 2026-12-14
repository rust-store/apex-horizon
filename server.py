#!/usr/bin/env python3
"""Apex Horizon: сервер игры и мультиплеера. Запуск: python server.py  (порт 8080, без pip-пакетов)."""
import base64, hashlib, json, os, socket, struct, sys, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# порт: из аргумента, из переменной PORT (так делают хостинги) или 8080
PORT = int(sys.argv[1] if len(sys.argv) > 1 else os.environ.get("PORT", 8080))
HERE = os.path.dirname(os.path.abspath(__file__))
CDN = "https://cdnjs.cloudflare.com/ajax/libs/three.js/r128/three.min.js"
MAX_PLAYERS, MAX_FRAME = 12, 4096

lock = threading.Lock()
clients = {}            # id -> Client
next_id = 1
race = None             # настройки последнего общего старта


class Client:
    def __init__(self, sock):
        self.sock, self.wlock = sock, threading.Lock()
        self.id, self.info = 0, {}

    def send(self, data, opcode=1):
        n = len(data)
        if n < 126:
            head = bytes([0x80 | opcode, n])
        elif n < 65536:
            head = bytes([0x80 | opcode, 126]) + struct.pack(">H", n)
        else:
            head = bytes([0x80 | opcode, 127]) + struct.pack(">Q", n)
        try:
            with self.wlock:
                self.sock.sendall(head + data)
        except OSError:
            pass

    def json(self, obj):
        self.send(json.dumps(obj, ensure_ascii=False).encode())


def broadcast(obj, skip=0):
    with lock:
        targets = [c for c in clients.values() if c.id != skip]
    for c in targets:
        c.json(obj)


def clean_name(value):
    name = "".join(ch for ch in str(value) if ch.isprintable() and ch not in "<>&\"'").strip()
    return name[:16] or "Гонщик"


def num(value, lo, hi, default=0):
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    return min(hi, max(lo, v)) if v == v else default


def handle(client, msg):
    global race
    kind = msg.get("t")
    if kind in ("hello", "lobby"):
        client.info = {"name": clean_name(msg.get("name")), "car": int(num(msg.get("car"), 0, 11)),
                       "ready": bool(msg.get("ready"))}
        broadcast({"t": "join" if kind == "hello" else "lobby", "id": client.id, **client.info}, client.id)
        if kind == "hello":
            broadcast({"t": "lobby", "id": client.id, **client.info}, client.id)
    elif kind == "chat":
        text = "".join(ch for ch in str(msg.get("text", "")) if ch.isprintable()).strip()[:80]
        if text:
            broadcast({"t": "chat", "name": client.info.get("name", "Гонщик"), "text": text})
    elif kind == "hit":
        target = clients.get(int(num(msg.get("to"), 0, 1e9)))
        if target:
            out = {"t": "hit", "id": client.id}
            for key, lim in (("dvx", 40), ("dvz", 40), ("dw", 8), ("x", 1e5), ("z", 1e5), ("f", 60)):
                out[key] = num(msg.get(key), -lim, lim)
            target.json(out)
    elif kind == "dent":
        broadcast({"t": "dent", "id": client.id, "x": num(msg.get("x"), -5, 5), "z": num(msg.get("z"), -5, 5),
                   "f": num(msg.get("f"), 0, 60)}, client.id)
    elif kind == "fix":
        broadcast({"t": "fix", "id": client.id}, client.id)
    elif kind == "s":
        out = {"t": "s", "id": client.id, "name": clean_name(msg.get("name"))}
        for key in ("x", "y", "z", "h", "vx", "vz", "steer", "prog"):
            out[key] = num(msg.get(key), -1e6, 1e6)
        out["car"] = int(num(msg.get("car"), 0, 11))
        out["color"] = int(num(msg.get("color"), 0, 0xFFFFFF))
        out["track"] = int(num(msg.get("track"), 0, 3))
        out["lap"] = int(num(msg.get("lap"), 0, 100))
        out["done"] = None if msg.get("done") is None else num(msg.get("done"), 0, 1e6)
        client.info = {**client.info, "name": out["name"], "car": out["car"], "ready": False}
        out["roll"] = num(msg.get("roll"), -1e4, 1e4)
        out["air"] = num(msg.get("air"), 0, 50)
        out["hp"] = num(msg.get("hp"), 0, 100, 100)
        broadcast(out, client.id)
    elif kind == "start":
        race = {"track": int(num(msg.get("track"), 0, 3)), "wx": int(num(msg.get("wx"), 0, 3)),
                "laps": int(num(msg.get("laps"), 1, 5, 3))}
        with lock:
            ids = sorted(clients)
        broadcast({"t": "start", "ids": ids, "by": client.info.get("name", ""), **race})
    elif kind == "out":
        broadcast({"t": "out", "id": client.id}, client.id)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def reply(self, code, body=b"", ctype="text/plain; charset=utf-8", extra=()):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in extra:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_HEAD(self):  # проверки доступности (UptimeRobot и т.п.)
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def file(self, name, ctype):
        with open(os.path.join(HERE, name), "rb") as f:
            self.reply(200, f.read(), ctype)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/ws":
            return self.websocket()
        if path in ("/", "/index.html"):
            return self.file("index.html", "text/html; charset=utf-8")
        if path == "/manifest.json":  # «На экран Домой» открывает игру без панелей браузера
            app = {"name": "Apex Horizon", "short_name": "Apex", "start_url": "/", "display": "fullscreen",
                   "orientation": "landscape", "background_color": "#0b0f17", "theme_color": "#0b0f17"}
            return self.reply(200, json.dumps(app).encode(), "application/manifest+json")
        if path == "/three.min.js":
            if os.path.exists(os.path.join(HERE, "three.min.js")):
                return self.file("three.min.js", "application/javascript")
            return self.reply(302, extra=[("Location", CDN)])
        self.reply(404, b"not found")

    def websocket(self):
        global next_id
        key = self.headers.get("Sec-WebSocket-Key")
        if not key:
            return self.reply(400, b"websocket only")
        accept = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
        self.send_response(101)
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept)
        self.end_headers()
        self.close_connection = True
        self.connection.settimeout(90)
        client = Client(self.connection)
        with lock:
            if len(clients) >= MAX_PLAYERS:
                client.json({"t": "full"})
                return
            client.id, next_id = next_id, next_id + 1
            clients[client.id] = client
            others = [{"id": c.id, "name": c.info.get("name", "Гонщик"), "car": c.info.get("car", 0),
                       "ready": c.info.get("ready", False)} for c in clients.values() if c.id != client.id]
        print(f"+ игрок #{client.id} ({self.client_address[0]}), всего {len(clients)}")
        client.json({"t": "welcome", "id": client.id, "players": others, "race": race})
        try:
            while True:
                head = self.rfile.read(2)
                if len(head) < 2:
                    break
                opcode, masked, size = head[0] & 0x0F, head[1] & 0x80, head[1] & 0x7F
                if size == 126:
                    size = struct.unpack(">H", self.rfile.read(2))[0]
                elif size == 127:
                    size = struct.unpack(">Q", self.rfile.read(8))[0]
                if size > MAX_FRAME or not masked:
                    break
                mask = self.rfile.read(4)
                data = bytes(b ^ mask[i % 4] for i, b in enumerate(self.rfile.read(size)))
                if opcode == 8:
                    break
                if opcode == 9:
                    client.send(data, 10)
                elif opcode == 1:
                    try:
                        msg = json.loads(data)
                        if isinstance(msg, dict):
                            handle(client, msg)
                    except (ValueError, OverflowError):
                        pass
        except (OSError, struct.error):
            pass
        finally:
            with lock:
                clients.pop(client.id, None)
            broadcast({"t": "left", "id": client.id})
            print(f"- игрок #{client.id} вышел, всего {len(clients)}")


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


if __name__ == "__main__":
    ThreadingHTTPServer.daemon_threads = True
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"Apex Horizon запущен.\n  Ты:     http://localhost:{PORT}\n  Друзья: http://{lan_ip()}:{PORT}  (в одной сети Wi-Fi)\nCtrl+C — остановить.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nСервер остановлен.")
