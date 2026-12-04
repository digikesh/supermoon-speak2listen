import json
import logging
import shutil
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from s2l import status
from s2l.analytics import Analytics


class _Hook:
    def read_pressed(self):
        return True  # handset down


class _Engine:
    state = "IDLE"


class StatusTests(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.cfg = {"paths": {"data_dir": str(self.d)}}
        self.tail = status.LogTail()
        logging.getLogger("s2l.test").addHandler(self.tail)
        logging.getLogger("s2l.test").setLevel(logging.INFO)
        self.an = Analytics(self.d)

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def test_snapshot_set_and_fallback(self):
        st = status.Status(self.cfg, _Engine(), None, _Hook(), self.tail, self.an)
        snap = st.snapshot()
        self.assertEqual((snap["state"], snap["handset"], snap["stage"]), ("IDLE", "down", None))
        self.assertEqual(snap["today"]["pickups"], 0)
        st.set(state="TALKING", stage=3, replies=2, led=0.6, echo=False, murmur=False, sid="abc")
        snap = st.snapshot()
        self.assertEqual((snap["state"], snap["stage"], snap["led"], snap["sid"]),
                         ("TALKING", 3, 0.6, "abc"))
        self.assertIsNotNone(snap["call_s"])
        st.set(state="IDLE")
        self.assertIsNone(st.snapshot()["call_s"])

    def test_http_page_json_and_csv(self):
        self.an.start("lift")
        self.an.event("press", since_intro_s=1.0)
        self.an.end("hangup", held_s=10.0)
        logging.getLogger("s2l.test").info("hello monitor")
        st = status.Status(self.cfg, None, None, _Hook(), self.tail, self.an)
        srv = status.serve(st, "127.0.0.1", 0)
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            d = json.loads(urllib.request.urlopen(base + "/status.json").read())
            self.assertEqual(d["state"], "IDLE")
            self.assertEqual((d["today"]["pickups"], d["today"]["starts"]), (1, 1))
            self.assertTrue(any("hello monitor" in line[3] for line in d["log"]))
            page = urllib.request.urlopen(base + "/").read().decode()
            self.assertIn("booth monitor", page)
            self.assertIn("sessions.csv", page)
            r = urllib.request.urlopen(base + "/sessions.csv?all=1")
            self.assertIn("text/csv", r.headers["Content-Type"])
            with r:
                self.assertEqual(len(r.read().decode().strip().splitlines()), 2)
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(base + "/sessions.csv?day=../../etc")
            self.assertEqual(cm.exception.code, 400)
            cm.exception.close()
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
