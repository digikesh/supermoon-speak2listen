import json
import logging
import queue
import random
import shutil
import tempfile
import unittest
import urllib.request
from pathlib import Path

from s2l import config, status
from s2l.audio import MockAudio
from s2l.engine import Engine
from s2l.light import NullLight
from s2l.store import Store


class _Hook:
    def read_pressed(self):
        return True  # handset down


class StatusTests(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        cfg = config.load(None)
        cfg["paths"]["data_dir"] = str(self.d)
        self.cfg = cfg
        self.store = Store(cfg)
        self.eng = Engine(cfg, MockAudio(cfg), self.store, NullLight(), queue.Queue(),
                          random.Random(1))
        self.tail = status.LogTail()
        logging.getLogger("s2l.test").addHandler(self.tail)
        logging.getLogger("s2l.test").setLevel(logging.INFO)

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def test_snapshot_and_http(self):
        logging.getLogger("s2l.test").info("hello monitor")
        st = status.Status(self.cfg, self.eng, self.store, _Hook(), self.tail)
        snap = st.snapshot()
        self.assertEqual(snap["state"], "IDLE")
        self.assertEqual(snap["handset"], "down")
        self.assertEqual(snap["messages"], 0)
        srv = status.serve(st, "127.0.0.1", 0)
        try:
            port = srv.server_address[1]
            d = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/status.json").read())
            self.assertEqual(d["state"], "IDLE")
            self.assertTrue(any("hello monitor" in line[3] for line in d["log"]))
            page = urllib.request.urlopen(f"http://127.0.0.1:{port}/").read().decode()
            self.assertIn("booth monitor", page)
        finally:
            srv.shutdown()


if __name__ == "__main__":
    unittest.main()
