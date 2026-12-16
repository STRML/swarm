"""A local HTTP server standing in for an inference server's health endpoint."""
import http.server
import socket
import threading
import time


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        time.sleep(self.server.delay)
        self.server.hits += 1
        self.send_response(self.server.status)
        if self.server.location:
            self.send_header("Location", self.server.location)
        self.end_headers()
        try:
            self.wfile.write(self.server.body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, *_args):
        pass


class ProbeServer(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, status=200, delay=0.0, body=b"{}"):
        super().__init__(("127.0.0.1", 0), Handler)
        self.status = status
        self.delay = delay
        self.hits = 0
        self.body = body
        self.location = None
        threading.Thread(target=self.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server_address[1]}/health"

    def stop(self):
        self.shutdown()
        self.server_close()


def closed_port_url():
    """A URL on a port nothing listens on."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    return f"http://127.0.0.1:{port}/health"
