import json
import threading
import unittest
from urllib.request import urlopen

from cf.server import ControlPlane, serve


class ServerTests(unittest.TestCase):
    def test_web_api_lists_runs_with_key(self):
        app = ControlPlane()
        server, url = serve("127.0.0.1", 0, app=app)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urlopen(url.replace("/?key=", "/api/v1/runs?key="), timeout=3) as response:
                payload = json.loads(response.read())
            self.assertIn("runs", payload)
        finally:
            server.shutdown()
            server.server_close()
            app.shutdown()


if __name__ == "__main__":
    unittest.main()
