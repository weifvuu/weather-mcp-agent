import socket
import webbrowser
from contextlib import closing
from http.client import HTTPConnection, HTTPException
from threading import Thread

import uvicorn


HOST = "127.0.0.1"
PORT = 8000
APP_TITLE = "<title>Метеодиалог</title>".encode("utf-8")


def existing_app(port):
    try:
        with closing(HTTPConnection(HOST, port, timeout=1)) as connection:
            connection.request("GET", "/")
            response = connection.getresponse()
            return response.status == 200 and APP_TITLE in response.read(8192)
    except (OSError, HTTPException):
        return False


def open_browser(url):
    try:
        if webbrowser.open(url):
            return
    except (OSError, webbrowser.Error):
        pass
    print(f"Браузер не открылся. Адрес чата: {url}", flush=True)


class BrowserServer(uvicorn.Server):
    async def startup(self, sockets=None):
        await super().startup(sockets=sockets)
        if self.started:
            url = f"http://{self.config.host}:{self.config.port}/"
            Thread(target=open_browser, args=(url,), daemon=True).start()


def main(port=PORT):
    with socket.socket() as listener:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            listener.bind((HOST, port))
        except OSError:
            if existing_app(port):
                print("Метеодиалог уже запущен. Открываю чат.", flush=True)
                open_browser(f"http://{HOST}:{port}/")
                return 0
            print(f"Порт {port} занят или недоступен. Не удалось запустить Метеодиалог.", flush=True)
            return 1

        server = BrowserServer(uvicorn.Config("app:app", host=HOST, port=listener.getsockname()[1]))
        print("Чтобы остановить сервер, нажми Ctrl+C.", flush=True)
        server.run(sockets=[listener])
        return 0 if server.started else 1


if __name__ == "__main__":
    raise SystemExit(main())
