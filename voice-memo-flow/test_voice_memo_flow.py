"""python3 -m unittest で実行。ffmpeg も Mac も不要。"""
import json, os, struct, subprocess, sys, tempfile, threading, time, unittest
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import voice_memo_flow as v


def box(kind, body):
    return struct.pack(">I4s", len(body) + 8, kind) + body


def m4a(seconds=60, transcript=None):
    mvhd = box(b"mvhd", struct.pack(">IIIII", 0, 0, 0, 1000, seconds * 1000) + b"\0" * 80)
    tsrp = box(b"tsrp", json.dumps(transcript).encode()) if transcript else b""
    return box(b"ftyp", b"M4A ") + box(b"mdat", b"x" * 50) + box(
        b"moov", mvhd + box(b"trak", box(b"mdia", b"") + box(b"udta", tsrp)))


class Hook(BaseHTTPRequestHandler):
    got, code = [], 200

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        Hook.got.append((self.headers["Authorization"], body["text"]))
        self.send_response(Hook.code); self.end_headers(); self.wfile.write(b"{}")

    def log_message(self, *a): pass


class FlowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.rec, self.vault = d / "rec", d / "va ult"
        self.rec.mkdir(); (self.vault / "01_Input").mkdir(parents=True); (d / "base").mkdir()
        v.BASE = d / "base"
        v.CONFIG, v.STATE, v.STATUS = (v.BASE / n for n in ("config.json", "state.json", "status.json"))
        self.srv = HTTPServer(("127.0.0.1", 0), Hook)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        Hook.got, Hook.code = [], 200
        self.cfg = {"vault": str(self.vault), "recordings": str(self.rec), "since": time.time() - 86400,
                    "transcriber": str(d / "transcribe.sh"), "fire_token": "T",
                    "fire_url": "http://127.0.0.1:%d/" % self.srv.server_port}
        self.d = d
        self.root = self.vault / "01_Input/voice-memo"

    def tearDown(self):
        self.srv.shutdown(); self.srv.server_close(); self.tmp.cleanup()

    def add(self, minutes_ago=60, seconds=60, apple="こんにちは", settled=True):
        t = datetime.now() - timedelta(minutes=minutes_ago)
        p = self.rec / (t.strftime("%Y%m%d %H%M%S") + "-ABCD.m4a")
        tr = {"attributedString": {"runs": [apple, 0, "です", 1], "attributeTable": []}} if apple else None
        p.write_bytes(m4a(seconds, tr))
        if settled:
            os.utime(p, (time.time() - 300,) * 2)
        return t

    def go(self):
        v.save(v.CONFIG, self.cfg)
        v.run()
        return json.loads(v.STATUS.read_text())

    def notes(self):
        return sorted((self.root / "自動文字起こし").glob("*.md"))

    def test_apple_transcript_saved_and_sent_once(self):
        self.add()
        self.go(); self.go()
        self.assertEqual(len(self.notes()), 1)
        self.assertIn("こんにちはです", self.notes()[0].read_text())
        self.assertEqual(len(Hook.got), 1)
        self.assertEqual(Hook.got[0][0], "Bearer T")
        self.assertTrue(Hook.got[0][1].endswith("---\nこんにちはです"))

    def test_interleaved_layout(self):
        self.assertEqual(v.transcript_text({"attributedString": ["あ", {"timeRange": [0, 1]}, "い"]}), "あい")

    def test_transcriber_folder_and_file_styles(self):
        for style in ('echo 本文 > "$2/a.txt"', '[ -d "$2" ] && exit 1; echo 本文 > "$2"'):
            Path(self.cfg["transcriber"]).write_text(style)
            self.assertEqual(v.run_transcriber(self.cfg["transcriber"], "x.m4a"), "本文")

    def test_broken_transcriber_falls_back_to_apple(self):
        Path(self.cfg["transcriber"]).write_text("exit 3")
        self.add()
        self.assertEqual(self.go()["errors"], [])
        self.assertIn("Apple", self.notes()[0].read_text())

    def test_no_transcript_yet_is_retried(self):
        self.add(apple=None)
        self.assertEqual(len(self.go()["errors"]), 1)
        self.assertEqual(self.notes(), [])
        Path(self.cfg["transcriber"]).write_text('echo 後で > "$2/a.txt"')
        self.assertEqual(self.go()["errors"], [])
        self.assertEqual(len(self.notes()), 1)

    def test_phone_already_sent(self):
        t = self.add(seconds=600)
        phone = self.root / "自動文字起こし/iPhone"; phone.mkdir(parents=True)
        end = t + timedelta(seconds=600)
        (phone / (end.strftime("%Y-%m-%d_%H%M") + "_iPhone.md")).write_text("x")
        self.go()
        self.assertEqual(len(self.notes()), 1)
        self.assertEqual(Hook.got, [])

    def test_waits_for_phone_then_sends(self):
        self.add(minutes_ago=5)
        self.go()
        self.assertEqual((len(self.notes()), Hook.got), (1, []))

    def test_skips_old_and_unfinished(self):
        self.add(minutes_ago=60 * 48)
        self.add(settled=False)
        (self.rec / "20991231 000000-X.m4a").write_bytes(b"\0\0\0\x08ftyp")
        os.utime(self.rec / "20991231 000000-X.m4a", (1, 1))
        self.assertEqual(self.go()["errors"], [])
        self.assertEqual(self.notes(), [])

    def test_send_failure_retries_without_duplicate_note(self):
        self.add(); Hook.code = 503
        self.assertEqual(len(self.go()["errors"]), 1)
        Hook.code = 200
        self.assertEqual(self.go()["errors"], [])
        self.assertEqual((len(self.notes()), len(Hook.got)), (1, 2))

    def test_token_added_later_sends_backlog(self):
        self.add(); tok = self.cfg.pop("fire_token")
        self.go(); self.assertEqual(Hook.got, [])
        self.cfg["fire_token"] = tok
        self.go(); self.assertEqual(len(Hook.got), 1)

    def test_long_text_is_split_losslessly(self):
        self.add(apple="あ" * 130000)
        self.go()
        self.assertEqual(len(Hook.got), 3)
        self.assertEqual("".join(t.split("---\n", 1)[1] for _, t in Hook.got), "あ" * 130000 + "です")
        self.assertTrue(all(len(t) < 65536 for _, t in Hook.got))

    def test_unreadable_folder_is_reported(self):
        self.cfg["recordings"] = str(self.d / "none")
        self.assertIn("フルディスクアクセス", self.go()["errors"][0])

    def test_import_analysis_never_overwrites(self):
        work, repo = self.d / "w", self.d / "r.git"
        g = lambda *a: subprocess.run(["git", "-C", str(work), "-c", "user.name=t", "-c", "user.email=t@t",
                                       "-c", "commit.gpgsign=false", *a], check=True, capture_output=True)
        subprocess.run(["git", "init", "-q", "--bare", str(repo)], check=True)
        self.cfg["inbox_repo"] = str(repo)
        self.assertEqual(self.go()["errors"], [])          # まだ枝がなくても失敗しない
        subprocess.run(["git", "init", "-q", str(work)], check=True)
        (work / v.CLOUD_DIR).mkdir()
        (work / v.CLOUD_DIR / "2026-12-26_100000_分析.md").write_text("クラウド")
        g("add", "-A"); g("commit", "-qm", "x"); g("push", str(repo), "HEAD:refs/heads/" + v.BRANCH)
        out = self.root / "分析"; out.mkdir(parents=True, exist_ok=True)
        mine = out / "2026-12-26_100000_分析.md"; mine.write_text("手書き")
        self.assertEqual(self.go()["今回取り込んだ分析"], 1)
        self.assertEqual(self.go()["今回取り込んだ分析"], 0)
        self.assertEqual(mine.read_text(), "手書き")
        self.assertEqual((out / "2026-12-26_100000_分析_2.md").read_text(), "クラウド")


if __name__ == "__main__":
    unittest.main()
