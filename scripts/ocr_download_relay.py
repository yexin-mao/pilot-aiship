"""Relay only temporary OCR file downloads through a separate loopback port."""

import argparse
import re
from http.client import HTTPConnection, HTTPException, HTTPResponse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


DOWNLOAD_PATH = re.compile(r"/api/ocr-files/[A-Za-z0-9_-]{43}")


class DownloadRelay(ThreadingHTTPServer):
    def __init__(self, port: int, app_port: int):
        self.app_port = app_port
        super().__init__(("127.0.0.1", port), DownloadHandler)


class DownloadHandler(BaseHTTPRequestHandler):
    server: DownloadRelay
    timeout = 30

    def log_message(self, *args):
        # Standard access logs include the token in the request target.
        pass

    def parse_request(self) -> bool:
        if not super().parse_request():
            return False
        if self.command not in {"GET", "HEAD"}:
            self._empty_response(405)
            return False
        return True

    def do_GET(self):
        self._download(send_body=True)

    def do_HEAD(self):
        self._download(send_body=False)

    def _empty_response(self, status: int):
        try:
            self.send_response(status)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", "0")
            if status == 405:
                self.send_header("Allow", "GET, HEAD")
            self.end_headers()
        except OSError:
            pass
        finally:
            print(f"status={status} bytes=0", flush=True)

    def _download(self, *, send_body: bool):
        if DOWNLOAD_PATH.fullmatch(self.path) is None:
            self._empty_response(404)
            return

        connection = HTTPConnection("127.0.0.1", self.server.app_port, timeout=self.timeout)
        try:
            # The app exposes GET. A HEAD probe uses the same headers without forwarding the body.
            connection.request("GET", self.path)
            response = connection.getresponse()
        except (OSError, HTTPException):
            self._empty_response(502)
        else:
            self._send_file(response, send_body=send_body)
        finally:
            connection.close()

    def _send_file(self, response: HTTPResponse, *, send_body: bool):
        sent = 0
        try:
            self.send_response(response.status)
            self.send_header("Cache-Control", "no-store")
            media_type = response.getheader("Content-Type")
            if media_type and media_type.isascii() and media_type.isprintable():
                self.send_header("Content-Type", media_type)
            length = response.getheader("Content-Length")
            if length and length.isascii() and length.isdecimal() and not response.getheader("Transfer-Encoding"):
                self.send_header("Content-Length", length)
            self.end_headers()
            if send_body:
                while chunk := response.read(64 * 1024):
                    self.wfile.write(chunk)
                    sent += len(chunk)
        except (OSError, HTTPException):
            pass
        finally:
            print(f"status={response.status} bytes={sent}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--app-port", type=int, default=8000)
    args = parser.parse_args()
    if not 1 <= args.port <= 65535 or not 1 <= args.app_port <= 65535:
        parser.error("ports must be between 1 and 65535")
    if args.port == args.app_port:
        parser.error("the relay and application must use different ports")

    with DownloadRelay(args.port, args.app_port) as server:
        print(f"OCR download relay listening on 127.0.0.1:{args.port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
