#!/bin/bash
# ボイスメモ係をMacに入れる。何度実行しても安全。
#   bash install.sh [--vault <Obsidianの保管庫>] [--inbox <非公開リポジトリのURL>]
# 入れるもの: ~/voice-memo-flow/ と ~/Library/LaunchAgents/local.voice-memo-flow.plist だけ
set -euo pipefail
[ "$(uname)" = Darwin ] || { echo "Mac専用です"; exit 1; }

HERE="$(cd "$(dirname "$0")" && pwd)"
BASE="$HOME/voice-memo-flow"
APP="$BASE/ボイスメモ係.app"
LABEL=local.voice-memo-flow
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
VAULT="" INBOX=""
while [ $# -gt 0 ]; do
  case "$1" in
    --vault) VAULT="$2"; shift 2 ;;
    --inbox) INBOX="$2"; shift 2 ;;
    *) echo "不明な指定: $1"; exit 1 ;;
  esac
done

if [ -z "$VAULT" ]; then
  found=()
  for d in "$HOME/Library/Mobile Documents/iCloud~md~obsidian/Documents/"*/; do
    [ -d "${d}01_Input" ] && found+=("${d%/}")
  done
  [ "${#found[@]}" -eq 1 ] || { echo "保管庫を1つに決められません。--vault で指定してください"; exit 1; }
  VAULT="${found[0]}"
fi
[ -d "$VAULT/01_Input" ] || { echo "01_Input がありません: $VAULT"; exit 1; }

mkdir -p "$BASE" "$HOME/Library/LaunchAgents"
chmod 700 "$BASE"
[ "$HERE" = "$BASE" ] || cp "$HERE/voice_memo_flow.py" "$BASE/voice_memo_flow.py"

PY="$(command -v python3)"
VAULT="$VAULT" INBOX="$INBOX" "$PY" - "$BASE/config.json" <<'PYEOF'
import json, os, sys, time
p = sys.argv[1]
c = json.load(open(p, encoding="utf-8")) if os.path.exists(p) else {}
c["vault"] = os.environ["VAULT"]
if os.environ["INBOX"]:
    c["inbox_repo"] = os.environ["INBOX"]
c.setdefault("transcriber", "~/scripts/transcribe.sh")
c.setdefault("since", time.time())   # これより前の録音には触らない
with os.fdopen(os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
    json.dump(c, f, ensure_ascii=False, indent=2)
PYEOF

# フルディスクアクセスを、このアプリ1つだけに渡すための入れ物。
# 作り直すと許可が外れるので、あれば触らない。
if [ ! -d "$APP" ]; then
  osacompile -o "$APP" \
    -e 'on run' \
    -e 'set b to (POSIX path of (path to home folder)) & "voice-memo-flow/"' \
    -e "do shell script \"export PATH=/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin LANG=ja_JP.UTF-8; '$PY' \" & quoted form of (b & \"voice_memo_flow.py\") & \" run >> \" & quoted form of (b & \"log.txt\") & \" 2>&1 || true\"" \
    -e 'end run'
  plutil -replace LSUIElement -bool true "$APP/Contents/Info.plist"
  plutil -replace CFBundleIdentifier -string "$LABEL" "$APP/Contents/Info.plist"
  codesign --force --deep --sign - "$APP"
fi
EXE="$APP/Contents/MacOS/$(plutil -extract CFBundleExecutable raw "$APP/Contents/Info.plist")"

cat > "$PLIST" <<XML
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array><string>$EXE</string></array>
  <key>RunAtLoad</key><true/>
  <key>StartInterval</key><integer>180</integer>
</dict></plist>
XML
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"

echo "入りました。あと1つだけ:"
echo "  開いた画面の「フルディスクアクセス」で「＋」→ $APP を追加してオン"
open "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles"
open -R "$APP"
echo "結果の確認: python3 ~/voice-memo-flow/voice_memo_flow.py status"
