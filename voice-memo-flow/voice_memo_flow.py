#!/usr/bin/env python3
"""ボイスメモ → 文字起こし → クラウドで分析 → Obsidian。

標準ライブラリだけで動く。launchd から数分おきに `run` が呼ばれる。
  run        新しい録音を処理し、できあがった分析をObsidianへ取り込む
  status     最後に動いた結果を表示する
  set-token  クラウド分析の呼び出し先を登録する（トークンは画面に出ない）
録音ファイルと既存のノートは、変更も削除もしない。
"""
import argparse
import fcntl
import getpass
import json
import os
import re
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

HOME = Path.home()
BASE = Path(os.environ.get("VOICE_MEMO_FLOW_HOME", HOME / "voice-memo-flow"))
CONFIG, STATE, STATUS = BASE / "config.json", BASE / "state.json", BASE / "status.json"
RECORDINGS = HOME / "Library/Group Containers/group.com.apple.VoiceMemos.shared/Recordings"
BRANCH = "claude/voice-inbox"
CLOUD_DIR = "voice-inbox"
SETTLE_SECONDS = 60          # 録音中・同期中のファイルに触らない
PHONE_GRACE = 10 * 60        # iPhone側が先に送るのを待つ時間
MAX_TEXT = 60000             # APIの上限は65,536文字。見出しの分を空けておく
CONTAINERS = {b"moov", b"trak", b"mdia", b"udta"}


def load(path, default):
    try:
        return json.loads(path.read_text("utf-8"))
    except FileNotFoundError:
        return default


def save(path, data):
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


# ---------- 録音ファイルを読む ----------

def atoms(f, start, end):
    """MP4の箱を順に返す: (種類, 中身の開始, 中身の終わり)"""
    pos = start
    while pos + 8 <= end:
        f.seek(pos)
        size, kind = struct.unpack(">I4s", f.read(8))
        head = 8
        if size == 1:
            size, head = struct.unpack(">Q", f.read(8))[0], 16
        elif size == 0:
            size = end - pos
        if size < head or pos + size > end:
            return
        yield kind, pos + head, pos + size
        if kind in CONTAINERS:
            yield from atoms(f, pos + head, pos + size)
        pos += size


def transcript_text(data):
    """Appleの文字起こし(JSON)から文字だけを拾う。2種類の並びに対応。"""
    body = data.get("attributedString", data)
    runs = body.get("runs", []) if isinstance(body, dict) else body
    return "".join(r for r in runs if isinstance(r, str)).strip()


def inspect(path):
    """(長さ秒, Appleの文字起こし or "")。録音が書きかけなら長さは None。"""
    seconds, text = None, ""
    with open(path, "rb") as f:
        for kind, a, b in atoms(f, 0, os.fstat(f.fileno()).st_size):
            if kind not in (b"mvhd", b"tsrp"):
                continue
            f.seek(a)
            raw = f.read(b - a)
            if kind == b"mvhd":
                fmt, off = (">IQ", 20) if raw[0] == 1 else (">II", 12)
                scale, length = struct.unpack_from(fmt, raw, off)
                seconds = length / scale if scale else 0
            else:
                try:
                    text = transcript_text(json.loads(raw[raw.index(b"{"):].rstrip(b"\0")))
                except (ValueError, AttributeError):
                    text = ""
    return seconds, text


def started_at(path):
    m = re.match(r"(\d{8}) (\d{6})", path.name)
    if m:
        return datetime.strptime("".join(m.groups()), "%Y%m%d%H%M%S")
    st = path.stat()
    return datetime.fromtimestamp(getattr(st, "st_birthtime", st.st_mtime))


def run_transcriber(script, audio):
    """既存の transcribe.sh <音声> <出力先> を使う。出力先はフォルダ・ファイルの両方を試す。"""
    error = ""
    with tempfile.TemporaryDirectory() as d:
        for n, as_file in enumerate((False, True)):
            work = Path(d) / str(n)
            work.mkdir()
            target = work / "out.txt" if as_file else work
            r = subprocess.run(["/bin/bash", str(script), str(audio), str(target)],
                               stdin=subprocess.DEVNULL, capture_output=True, text=True,
                               errors="replace")
            for suffix in (".txt", ".md", ".srt", ".vtt"):
                for out in sorted(work.rglob("*" + suffix)):
                    text = out.read_text("utf-8", "replace").strip()
                    if text and r.returncode == 0:
                        return text
            error = (r.stderr or r.stdout or "出力なし").strip()[-300:]
    raise RuntimeError("transcribe.sh: " + error)


# ---------- 保存と送信 ----------

def write_new(folder, stem, body):
    """同じ名前があれば番号をつける。既存のノートは上書きしない。"""
    folder.mkdir(parents=True, exist_ok=True)
    for n in range(1, 1000):
        p = folder / (stem + ("" if n == 1 else "_%d" % n) + ".md")
        try:
            with open(p, "x", encoding="utf-8") as f:
                f.write(body)
            return p
        except FileExistsError:
            if p.read_text("utf-8", "replace") == body:
                return p
    raise RuntimeError("ファイル名が決まりません: " + stem)


def phone_sent(folder, start, seconds):
    """iPhone側が送信ずみなら、同じ時刻の控えがある（iCloud未取得の仮ファイルも名前で分かる）。"""
    lo = start - timedelta(minutes=2)
    hi = start + timedelta(seconds=seconds or 0, minutes=2)
    if not folder.is_dir():
        return False
    for p in folder.iterdir():
        m = re.search(r"(\d{4}-\d{2}-\d{2}_\d{4})_iPhone", p.name)
        if m and lo <= datetime.strptime(m.group(1), "%Y-%m-%d_%H%M") <= hi:
            return True
    return False


def fire(cfg, key, text):
    parts = [text[i:i + MAX_TEXT] for i in range(0, len(text), MAX_TEXT)]
    for n, part in enumerate(parts, 1):
        k = key if len(parts) == 1 else "%s-%dof%d" % (key, n, len(parts))
        req = urllib.request.Request(
            cfg["fire_url"],
            data=json.dumps({"text": "録音キー: %s\n録音元: Mac\n---\n%s" % (k, part)}).encode(),
            headers={"Authorization": "Bearer " + cfg["fire_token"],
                     "anthropic-version": "2023-06-01",
                     "anthropic-beta": "experimental-cc-routine-2026-04-01",
                     "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=60) as r:
            r.read()


def git(*args):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    r = subprocess.run(["git", "-C", str(BASE / "inbox.git"), *args], capture_output=True,
                       env=env, timeout=180)
    if r.returncode:
        raise RuntimeError("git: " + r.stderr.decode("utf-8", "replace").strip()[-300:])
    return r.stdout


def pull_analyses(cfg, state, out_dir):
    """非公開リポジトリにたまった分析を、まだ取り込んでいないものだけ写す。"""
    repo = cfg.get("inbox_repo")
    if not repo:
        return 0
    if not (BASE / "inbox.git").exists():
        subprocess.run(["git", "init", "--bare", "-q", str(BASE / "inbox.git")], check=True)
    ref = "refs/heads/" + BRANCH
    if not git("ls-remote", repo, ref).strip():
        return 0                      # まだ1件も分析されていない
    git("fetch", "-q", "--depth=1", repo, ref)
    names = git("ls-tree", "-r", "-z", "--name-only", "FETCH_HEAD", CLOUD_DIR + "/")
    done, count = state.setdefault("imported", []), 0
    for name in names.decode("utf-8").split("\0"):
        if name.endswith(".md") and name not in done:
            body = git("show", "FETCH_HEAD:" + name).decode("utf-8", "replace")
            write_new(out_dir, Path(name).stem, body)
            done.append(name)
            save(STATE, state)
            count += 1
    return count


# ---------- 本体 ----------

def process(cfg, state, path, folders):
    entry = state.setdefault("recordings", {}).setdefault(path.name, {})
    if entry.get("sent") or (entry.get("note") and not cfg.get("fire_token")):
        return None
    if time.time() - path.stat().st_mtime < SETTLE_SECONDS:
        return None
    seconds, apple = inspect(path)
    if seconds is None:
        return None
    start = started_at(path)
    key = start.strftime("%Y-%m-%d_%H%M%S")

    if not entry.get("note"):
        script, text, by = Path(cfg["transcriber"]).expanduser(), "", "transcribe.sh"
        problem = None
        if script.is_file():
            try:
                text = run_transcriber(script, path)
            except RuntimeError as e:
                problem = e
        if not text:
            text, by = apple, "Apple ボイスメモ"
        if not text:
            raise problem or RuntimeError("文字起こしがまだありません（ボイスメモで一度開くと作られます）")
        note = write_new(folders["raw"], key + "_ボイスメモ",
                         "---\n録音日時: %s\n長さ: %d分%02d秒\n文字起こし: %s\n元ファイル: \"%s\"\n---\n\n%s\n"
                         % (start.strftime("%Y-%m-%d %H:%M:%S"), seconds // 60, seconds % 60,
                            by, path.name, text))
        entry["note"] = str(note)
        save(STATE, state)
        if problem:
            entry["warning"] = str(problem)

    if cfg.get("fire_token"):
        if phone_sent(folders["phone"], start, seconds):
            entry["sent"] = "iPhone"
        elif time.time() - (start.timestamp() + seconds) >= PHONE_GRACE:
            body = Path(entry["note"]).read_text("utf-8").split("\n---\n", 1)[1].strip()
            fire(cfg, key, body)
            entry["sent"] = "Mac"
        save(STATE, state)
    return entry


def notify(message):
    if sys.platform == "darwin":
        subprocess.run(["osascript", "-e", "on run a", "-e",
                        'display notification (item 1 of a) with title "ボイスメモ係"',
                        "-e", "end run", message[:200]], capture_output=True)


def run():
    lock = open(BASE / "lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return 0
    cfg, state = load(CONFIG, None), load(STATE, {})
    if cfg is None:
        sys.exit("先に install.sh を実行してください")
    root = Path(cfg["vault"]) / "01_Input/voice-memo"
    folders = {"raw": root / "自動文字起こし", "phone": root / "自動文字起こし/iPhone",
               "analysis": root / "分析"}
    recordings = Path(cfg.get("recordings", RECORDINGS))
    errors, seen, imported = [], 0, 0

    try:
        files = sorted(p for p in recordings.iterdir() if p.suffix.lower() in (".m4a", ".qta"))
        Path(cfg["vault"], "01_Input").stat()
    except OSError as e:
        files = []
        errors.append("フォルダを読めません（フルディスクアクセスを確認）: %s" % e)
    for p in files:
        try:
            if started_at(p).timestamp() < cfg["since"]:
                continue
            seen += 1
            process(cfg, state, p, folders)
        except urllib.error.HTTPError as e:
            errors.append("%s: 分析の呼び出しが失敗 HTTP %d" % (p.name, e.code))
            if e.code in (401, 403, 404, 429):
                break                 # 残りも同じ結果になる
        except Exception as e:        # 1本の失敗で残りを止めない
            errors.append("%s: %s" % (p.name, e))
    try:
        imported = pull_analyses(cfg, state, folders["analysis"])
    except Exception as e:
        errors.append("分析の取り込み: %s" % e)

    old = load(STATUS, {}).get("errors", [])
    recs = state.get("recordings", {}).values()
    save(STATUS, {"最終実行": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "対象の録音": seen,
                  "文字起こし済み": sum(1 for r in recs if r.get("note")),
                  "分析へ送信済み": sum(1 for r in recs if r.get("sent")),
                  "今回取り込んだ分析": imported,
                  "分析の取り込み合計": len(state.get("imported", [])), "errors": errors})
    if errors and errors != old:
        notify(errors[0])
    return 1 if errors else 0


def set_token():
    cfg = load(CONFIG, {})
    url = input("API の URL: ").strip()
    if not re.fullmatch(r"https://api\.anthropic\.com/v1/claude_code/routines/[\w-]+/fire", url):
        sys.exit("URLの形が違います（…/routines/trig_…/fire）")
    token = getpass.getpass("トークン（画面には出ません）: ").strip()
    if not token:
        sys.exit("トークンが空です")
    cfg.update(fire_url=url, fire_token=token)
    save(CONFIG, cfg)
    print("登録しました")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("command", choices=["run", "status", "set-token"])
    cmd = ap.parse_args().command
    if cmd == "run":
        sys.exit(run())
    if cmd == "status":
        print(json.dumps(load(STATUS, {"状態": "まだ一度も動いていません"}),
                         ensure_ascii=False, indent=2))
    else:
        set_token()


if __name__ == "__main__":
    main()
