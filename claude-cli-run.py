#!/usr/bin/env python3
"""claude-cli-run — `claude -p` の対話TUI(entrypoint=cli)ドロップイン代替。

背景: 2026-06-15 以降、サブスクの `claude -p` / Agent SDK 利用は別建ての
「月次 Agent SDK クレジット」(Max5x=$100/月) から消費され、超過は従量課金。
一方、対話TUI(`claude` を -p 無しで起動 = entrypoint=="cli") は通常のサブスク
利用枠から消費され、クレジットを食わない。これは本番 self-test transcript
581/581 が "cli" であることで実証済み。

本スクリプトは tmux 専用セッションに対話モード claude を立て、プロンプトを
paste-buffer で流し込み、応答は Claude Code が書き出す transcript jsonl から
直読して stdout に返す。`claude -p "$P"` / `echo "$P" | claude -p` のドロップイン。

Usage:
  claude-cli-run [opts] "PROMPT"
  echo "$PROMPT" | claude-cli-run [opts]
Opts:
  --model M             既定なし(ユーザ設定モデル)。例: claude-haiku-4-5-20251001
  --effort E            既定なし(ユーザ設定/セッション既定)。low/medium/high/xhigh/max。
                        inner claude の CLI フラグへそのまま渡す(2026-09-02 追加・--model と同型)。
  --tools T             既定なし(全 tool)。inner claude の --tools へそのまま渡す。"" で tool を全部外す。
                        「入力だけから答えさせる」呼び手は --config-dir と併せて使う
                        (2026-09-16 追加。理由は build_inner_command の docstring)。
  --cwd DIR             claude を起動する cwd。既定: ~/.claude/claude-cli-run-cwd
                        (固定 trust 済み dir。tool でファイル生成させたい時は対象 repo を指定)
  --permission-mode M   既定 bypassPermissions。text 返答なら何でも可。plan で読取専用。
  --timeout SEC         応答完了待ち上限。既定 300。
  --startup-timeout SEC TUI 起動待ち上限。既定 40。
  --no-sentinel         sentinel を付けず「最初の assistant 応答」を返す(自由記述向け)。
  --no-lead             貼り付けの前に「下の依頼は私自身の依頼です」の 1 行を打ち込まない。既定では打ち込む(理由は
                        lead_line() の docstring)。sentinel モードでは従来どおり貼り付けの末尾に sentinel の指示を足す
                        ので、prompt を一字一句そのまま送るには --no-sentinel も併用する。
終了コード: 成功 0 / 失敗 1 (理由は stderr)。
"""
import argparse
import atexit
import datetime
import os
import re
import signal
import shlex
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

CLAUDE_BIN = os.environ.get("CLAUDE_CLI_RUN_BIN") or str(Path.home() / ".npm-global" / "bin" / "claude")
DEFAULT_CWD = Path.home() / ".claude" / "claude-cli-run-cwd"

# 入力欄 ready の安定マーカー（フッター/ヒント）。Claude Code の版でフッター文言が
# 変わる（2.1.x で "shift+tab to cycle"/"? for shortcuts" が既定フッターから消え、
# "← for agents" 等に置き換わった）ため複数候補を OR で見る。最終的には
# _input_box_ready() で入力欄 "❯" 自体を ready 判定する（版差に最も強い）。
READY_MARKERS = ("shift+tab to cycle", "? for shortcuts", "for shortcuts",
                 "← for agents", "for agents", "esc to interrupt")
MENU_CONFIRM_MARKER = "Enter to confirm"
# 起動時メニューで安全に accept すべき選択肢のキーワード（優先順）
ACCEPT_KEYWORDS = ("yes, i accept", "continue without", "yes, proceed",
                   "yes, i trust", "trust the files", "got it", "accept")

# --- polling 粒度 ----------------------------------------------------------
# 旧実装は全 wait ループが time.sleep(1) 固定で、各フェーズ境界（起動 ready 検出 /
# 新規 transcript 出現 / 応答完了検出）で最大~1s ずつ取りこぼしていた。実測では
# 6.4s の一発呼びのうち ~2-3s がこの polling slop だった（boot 2.2s / paste 0.6s /
# →transcript 1.0s(ほぼ全部 slop) / →response 1s slop）。
# 対策: 上限の短い起動/transcript フェーズは細かい定間隔で詰め、長くなりうる応答
# フェーズは grace 秒までは細かく詰めてから定間隔を緩める二段で、長時間タスクの
# 全文再読 CPU 浪費を避ける。
FAST_POLL = 0.25          # 起動 ready / transcript 出現待ち（上限が短いので定間隔で詰める）
RESP_POLL_MIN = 0.3       # 応答完了待ちの初期間隔（短い応答を素早く拾う）
RESP_POLL_MAX = 1.0       # grace 経過後の間隔（長時間タスクで全文再読を抑える）
RESP_POLL_GRACE = 15.0    # この秒数までは MIN 間隔で詰める。一発呼びは大半ここで終わる。
                          # 超えたら MAX に緩める（数分タスクで 0.7s の取りこぼしは誤差）。


def tmux(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["tmux", *args], capture_output=True, text=True)


# --- session cleanup (堅牢化) ---------------------------------------------
# tmux セッションは -d (detached) なので親が落ちても生き続ける。通常終了は
# run() の finally で kill するが、SIGINT/SIGKILL 等では finally が走らず孤児が
# 残る。そこで (1) signal/atexit で best-effort に kill、(2) 起動時に「pid が
# 既に死んでいる ccrun-* セッション」を掃除して自己修復する。
_ACTIVE_SESSION = None  # 現在このプロセスが保持しているセッション名


def _kill_active_session():
    global _ACTIVE_SESSION
    if _ACTIVE_SESSION:
        tmux("kill-session", "-t", _ACTIVE_SESSION)
        _ACTIVE_SESSION = None


def _on_signal(signum, _frame):
    _kill_active_session()
    # 既定の終了コード規約 (128 + signum) で抜ける
    sys.exit(128 + signum)


def _install_cleanup_handlers():
    atexit.register(_kill_active_session)
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        try:
            signal.signal(sig, _on_signal)
        except (ValueError, OSError):
            pass  # メインスレッド以外等では無視


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # 別ユーザの生存プロセス
    return True


def reap_stale_sessions():
    """所有プロセスが既に死んでいる ccrun-<pid>-<uuid> セッションを掃除する。"""
    out = tmux("list-sessions", "-F", "#{session_name}")
    if out.returncode != 0:
        return 0
    reaped = 0
    for name in out.stdout.splitlines():
        m = re.match(r"^ccrun-(\d+)-[0-9a-f]+$", name.strip())
        if not m:
            continue
        pid = int(m.group(1))
        if pid == os.getpid() or _pid_alive(pid):
            continue  # 自分 / 別の生きてる実行のセッションは触らない
        tmux("kill-session", "-t", name)
        reaped += 1
    return reaped


def transcripts_dir(cwd: Path, config_dir=None) -> Path:
    # Claude Code は cwd の "/" と "." を "-" に置換した名前で project dir を作る。
    # transcript は config dir 配下に出るので、CLAUDE_CONFIG_DIR 上書き時はそちらを見る。
    base = Path(config_dir).expanduser() if config_dir else (Path.home() / ".claude")
    return base / "projects" / re.sub(r"[/.]", "-", str(cwd))


# Claude の transcript は session id (UUID) で名付けられる。--resume はこの形だけ通す。
_SESSION_ID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def list_transcripts(cwd: Path, config_dir=None) -> set:
    d = transcripts_dir(cwd, config_dir)
    return set(d.glob("*.jsonl")) if d.exists() else set()


def _transcript_contains(path: Path, token: str) -> bool:
    try:
        return token in path.read_text(encoding="utf-8")
    except Exception:
        return False


def wait_for_new_transcript(cwd: Path, pre: set, timeout: int, config_dir=None,
                            match_token=None):
    """pre 以後に現れた新規 transcript を返す。
    match_token があれば「その token を本文に含む」transcript だけを自分のものと
    みなす（並列同 cwd で他プロセスの transcript を取り違えて無限待ちするのを防ぐ
    = 各呼びは固有 sentinel を prompt に埋めるので、それで自分の transcript を識別）。
    token 無し（--no-sentinel 等）は従来の max(mtime)＝並列安全でない best-effort。"""
    import json  # noqa
    deadline = time.time() + timeout
    while time.time() < deadline:
        diff = list_transcripts(cwd, config_dir) - pre
        if diff:
            if match_token is None:
                return max(diff, key=lambda p: p.stat().st_mtime)
            mine = [p for p in diff if _transcript_contains(p, match_token)]
            if mine:
                return max(mine, key=lambda p: p.stat().st_mtime)
            # 新規 transcript はあるが自分の prompt がまだ flush されていない → 待つ
        time.sleep(FAST_POLL)
    return None


def last_assistant_text(transcript: Path):
    import json
    try:
        lines = transcript.read_text(encoding="utf-8").splitlines()
    except Exception:
        return None
    for line in reversed(lines):
        try:
            e = json.loads(line)
        except Exception:
            continue
        if e.get("type") != "assistant":
            continue
        content = e.get("message", {}).get("content", [])
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            texts = [c.get("text", "") for c in content
                     if isinstance(c, dict) and c.get("type") == "text"]
            joined = "\n".join(t for t in texts if t)
            if joined:
                return joined
    return None


def _menu_options(pane: str):
    """pane から '❯ 1. ...' / '  2. ...' 形式の選択肢を順に抽出。"""
    opts = []
    for ln in pane.splitlines():
        m = re.match(r"^\s*(❯)?\s*(\d+)\.\s+(.*)$", ln)
        if m:
            opts.append((m.group(1) == "❯", m.group(3).strip()))
    return opts


def _handle_startup_menu(session: str, pane: str) -> bool:
    """起動時の確認メニュー(bypass警告/settings error/trust)を安全な選択肢で accept。
    未知のメニューは触らない(False)。"""
    opts = _menu_options(pane)
    if not opts:
        return False
    cur = next((i for i, (c, _) in enumerate(opts) if c), 0)
    tgt = next((i for i, (_, t) in enumerate(opts)
                if any(k in t.lower() for k in ACCEPT_KEYWORDS)), None)
    if tgt is None:
        return False
    delta = tgt - cur
    key = "Down" if delta > 0 else "Up"
    for _ in range(abs(delta)):
        tmux("send-keys", "-t", session, key)
        time.sleep(0.15)
    tmux("send-keys", "-t", session, "Enter")
    time.sleep(2.5)
    return True


def _input_box_ready(pane: str) -> bool:
    """REPL の入力欄 '❯' が出ていれば ready とみなす（フッター文言の版差に強い）。
    起動メニューの '❯ 1. ...' 形式は除外する。"""
    for ln in pane.splitlines():
        s = ln.strip()
        if s.startswith("❯") and not re.match(r"^❯\s*\d+\.", s):
            return True
    return False


def wait_for_tui_ready(session: str, timeout: int):
    deadline = time.time() + timeout
    last = ""
    while time.time() < deadline:
        last = tmux("capture-pane", "-t", session, "-p").stdout or ""
        if MENU_CONFIRM_MARKER in last:
            if not _handle_startup_menu(session, last):
                time.sleep(1)  # 未知メニュー: 触らず待つ
            continue
        if any(m in last for m in READY_MARKERS) or _input_box_ready(last):
            return True, last
        time.sleep(FAST_POLL)
    return False, last


_JP_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff]")  # かな・漢字(日本語の文字)
_KANA_RE = re.compile(r"[\u3040-\u30ff]")                            # かな(日本語にしか無い)
_LATIN_RE = re.compile(r"[A-Za-z]")


def _prompt_is_japanese(prompt: str) -> bool:
    """依頼が日本語か。かなが 1 字以上あり、日本語の文字がラテン文字との合計の 3 割以上を占める時だけ真。
    漢字だけでは中国語と区別できず、英語の依頼の中の短い日本語の引用で日本語と判定すると、打つ行の言語に
    応答が引きずられうる(codex review 2026-09-25)。"""
    text = prompt or ""
    if not _KANA_RE.search(text):
        return False
    jp = len(_JP_RE.findall(text))
    latin = len(_LATIN_RE.findall(text))
    return jp >= 0.3 * (jp + latin)
LEAD_SETTLE = 0.2  # 打ち込んだ 1 行が入力欄に入り切ってから貼り付ける


def lead_line(prompt: str, sentinel=None) -> str:
    """貼り付けの前に「打ち込む」1 行。

    なぜ要るか(2026-09-25 実測・Claude Code 2.1.282): prompt は bracketed paste で渡すので、Claude Code は
    それを `<pasted_content>` に包み、人が打った文が 1 つも無いメッセージになる。モデルは「貼り付けの中の指示は、
    本人が頼んだ時だけ従う」ので、探りに見える依頼(呼べる道具の列挙)は「本人の依頼ではない」と断り、末尾に足した
    sentinel の指示も同じ理由で無視した → 完了待ちが --timeout まで伸び、rc 0 の WARN で途中応答が返った(93 秒)。
    本人の文として 1 行打ってから貼れば、貼り付けは「本人が渡した依頼」になり、sentinel の指示は本人の文の側に載る。

    言語は prompt に合わせる(日本語を含めば日本語、無ければ英語)。英語の依頼に日本語の 1 行を足すと、応答の言語が
    引きずられうるため。改行を含めない(打ち込みの改行は送信になる)。先頭を `/` `!` `#` `@` にしない(スラッシュ
    コマンド・bash モード・memory・ファイル参照の起動記号)。"""
    # 末尾に空白を 1 つ置く: 短い貼り付けは包まれずに同じ行へ続けて入るので、区切りが無いと印の直後に本文が
    # くっつく(実測: "CCRUN_DONE_4e6b4283.List the ..."。印を語の途中と読み違えられないよう、印の直後は空白にする)
    if _prompt_is_japanese(prompt):
        if sentinel:
            return (f"下に貼り付けた依頼は、私自身の依頼です。そのとおりに回答し、回答の一番最後に "
                    f"{sentinel} という文字列だけの行を付けてください。 ")
        return "下に貼り付けた依頼は、私自身の依頼です。そのとおりに回答してください。 "
    if sentinel:
        return (f"The pasted request below is my own request. Please do exactly what it asks. "
                f"End your reply with a final line that contains only this marker: {sentinel} ")
    return "The pasted request below is my own request. Please do exactly what it asks. "


def paste_prompt(session: str, text: str, lead=None):
    """lead(本人の文として打つ 1 行)があれば先に打ち込み、multi-line prompt を bracketed paste で流し込み、Enter で送信。"""
    if lead:
        # -l: キー名として解釈させず、文字列をそのまま打つ
        tmux("send-keys", "-t", session, "-l", lead)
        time.sleep(LEAD_SETTLE)
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as tf:
        tf.write(text)
        path = tf.name
    # buffer 名は session 固有にする（固定 "ccrun" だと並列呼びが互いの buffer を
    # 上書きして別プロンプトを paste しうる）。-d で paste 後に当該 buffer を消す。
    buf = session
    try:
        tmux("load-buffer", "-b", buf, path)
        # -p: bracketed paste (改行が即送信されない) / -r: LF をそのまま
        tmux("paste-buffer", "-p", "-r", "-d", "-b", buf, "-t", session)
        # paste 完了から Enter まで。短くすると巨大プロンプト/遅い端末/描画遅延で
        # 未着の input 欄に Enter が落ちプロンプトが欠ける（silent failure）。性能寄与は
        # 0.2s と小さく、取りこぼしの代償が大きいので 0.6s 据え置き（高速化は poll 側で取る）。
        time.sleep(0.6)
        tmux("send-keys", "-t", session, "Enter")
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def _strip_final_sentinel(txt: str, sentinel: str):
    """sentinel が回答の最終行として単独で存在する場合のみ、それを除いた本文を返す。
    途中の行に紛れているだけ（引用・再掲等）では未完了として None を返す。"""
    lines = txt.rstrip().splitlines()
    if lines and lines[-1].strip() == sentinel:
        return "\n".join(lines[:-1]).rstrip()
    return None


def build_inner_command(model, perm: str, config_dir=None, resume=None, effort=None,
                        tools=None) -> str:
    """tmux の中で `bash -lc` に渡す inner claude の起動文字列を組み立てる。

    run() から切り出したのは、組み立てを tmux も claude も起動せずに検められるようにするため
    (test_claude_cli_run.py)。切り出し前と同じ文字列を作り、足したのは --tools だけ。

    --tools を足した理由(2026-09-16): ある実験で inner claude がユーザ設定一式と全 tool を
    持ったまま走った。Bash で /tmp にスクリプトを書き、読み取りの許可待ちで止まり、外から入った
    入力で終了処理(memory の作成・メッセージの送信)まで実行した。「入力だけから答えさせる」
    呼び手は `--config-dir`(素の設定)に加えて `--tools ""` で tool を全部外す。名前を並べる
    deny-list は将来増える tool が既定で許可になる fail-open なので、空で全部外す形を素通しにする。
    空文字は1語のまま届かないと `--tools` が次の語を
    値として食うので、ここは shlex.quote で引用する。既定の None は従来どおり何も足さない。
    """
    # CLAUDECODE 等を unset して claude-in-claude のネスト検知を回避
    cfg = f"CLAUDE_CONFIG_DIR={shlex.quote(config_dir)} " if config_dir else ""
    inner = (f"env -u CLAUDECODE -u CLAUDE_CODE_ENTRYPOINT -u CLAUDE_CODE_SESSION_ID "
             f"-u CLAUDE_CODE_CHILD_SESSION {cfg}{CLAUDE_BIN} --permission-mode {perm}")
    if resume:
        inner += f" --resume {shlex.quote(resume)}"
    if model:
        inner += f" --model {model}"
    if effort:
        # --model と同型の素通し。ユーザ既定(.bashrc の CLAUDE_CODE_EFFORT_LEVEL 等)を
        # 呼び出し単位で上書きしたい比較実験向け。
        inner += f" --effort {effort}"
    if tools is not None:
        inner += f" --tools {shlex.quote(tools)}"
    return inner


def run(prompt: str, model, cwd: Path, perm: str, timeout: int,
        startup: int, use_sentinel: bool, config_dir=None, resume=None, effort=None,
        tools=None, lead=True):
    cwd.mkdir(parents=True, exist_ok=True)
    session = f"ccrun-{os.getpid()}-{uuid.uuid4().hex[:6]}"
    sentinel = f"CCRUN_DONE_{uuid.uuid4().hex[:8]}"
    # 本人の文として 1 行打ってから貼る(lead_line の docstring)。先頭の記号で入力の種類が変わるもの
    # (/ = スラッシュコマンド・! = bash モード・# = memory)は、前に文を打つと効かなくなるので打たない。
    # ただし「# 見出し」で始まる複数行の Markdown の依頼(自動処理の依頼で多い)まで除くと、対策したい
    # 「貼り付けの中の指示が無視される」がそのまま残る(codex review 2026-09-25)
    # / と ! は複数行の引数を取りうるので行数に関係なく除く。# だけは 1 行の時に限る(複数行の # は Markdown の見出し)
    stripped = prompt.strip()
    mode_input = stripped.startswith(("/", "!")) or ("\n" not in stripped and stripped.startswith("#"))
    use_lead = bool(lead) and not mode_input
    typed = lead_line(prompt, sentinel if use_sentinel else None) if use_lead else None
    if use_sentinel and not use_lead:
        # 打たない時は従来どおり、sentinel の指示を貼り付けの末尾に足す(--no-lead・スラッシュコマンド)
        prompt = (prompt.rstrip()
                  + f"\n\n---\n(指示: 上の依頼に回答してください。回答の一番最後に、"
                    f"{sentinel} という文字列だけの行を必ず付けて終了してください。)")

    inner = build_inner_command(model, perm, config_dir, resume, effort, tools)

    # --resume は既存 transcript に APPEND する（新規ファイルは生まれない）ので、
    # 「新しい transcript が現れるのを待つ」通常の検出は必ず timeout する。resume の
    # 場合は行き先が最初から分かっているので、そのファイルを直接見る。
    #
    # 先に「session id である」ことを肯定形で証明する。pathlib の `/` は右辺が絶対パス
    # だと左辺を丸ごと捨てるので、`transcripts_dir / f"{resume}.jsonl"` は resume 次第で
    # transcripts ディレクトリの外を指せる（`--resume /etc/passwd` → `/etc/passwd.jsonl`）。
    # 今の呼び手は basename しか渡さないので現状は届かないが、このラッパーは複数の自動処理が
    # 共有する土台で、呼び手が増えるほど「呼び手が正しく渡してくれる」
    # という前提は薄くなる。ここで弾けば、どの呼び手からでも構造的に届かない。
    if resume and not _SESSION_ID_RE.match(resume):
        return None, (f"--resume は session id (UUID) でなければならない: {resume!r}")
    resumed_tx = transcripts_dir(cwd, config_dir) / f"{resume}.jsonl" if resume else None
    if resumed_tx is not None:
        if not resumed_tx.exists():
            return None, f"resume 先の transcript が無い: {resumed_tx}"
        if not use_sentinel:
            # 追記先には PREVIOUS ターンの assistant 応答が既に入っている。sentinel が
            # 無いと「最後の assistant 応答」＝前ターンの答えを即座に自分の答えとして
            # 返してしまう（新ターンを一切待たずに、古い答えで成功する）。
            return None, "--resume は --no-sentinel と併用できない（前ターンの応答を誤返却する）"

    pre = list_transcripts(cwd, config_dir)
    new = tmux("new-session", "-d", "-s", session, "-x", "220", "-y", "50",
               "-c", str(cwd), "bash", "-lc", inner)
    if new.returncode != 0:
        return None, f"tmux new-session 失敗: {new.stderr.strip()[:200]}"
    global _ACTIVE_SESSION
    _ACTIVE_SESSION = session  # signal/atexit ハンドラの掃除対象に登録

    try:
        ready, pane = wait_for_tui_ready(session, startup)
        if not ready:
            return None, f"TUI が {startup}s 以内に起動しない\n--- pane ---\n{pane[-400:]}"

        paste_prompt(session, prompt, typed)

        # sentinel mode なら固有 sentinel で自分の transcript を識別（並列同 cwd 安全）。
        # --no-sentinel は token 無し＝従来 best-effort（並列同 cwd は非推奨）。
        if resumed_tx is not None:
            # resume は既存ファイルに追記される。新規出現は永遠に来ない。
            tx = resumed_tx
        else:
            match_token = sentinel if use_sentinel else None
            tx = wait_for_new_transcript(cwd, pre, 30, config_dir, match_token)
            if tx is None:
                return None, "30s 以内に新規 transcript が出現しない"

        deadline = time.time() + timeout
        started = time.time()
        last = None
        while time.time() < deadline:
            txt = last_assistant_text(tx)
            if txt:
                last = txt
                if not use_sentinel:
                    return txt, None
                cleaned = _strip_final_sentinel(txt, sentinel)
                if cleaned is not None:
                    return cleaned, None
            # grace 内は MIN で詰めて短い応答を素早く拾い、超えたら MAX に緩める
            time.sleep(RESP_POLL_MIN if time.time() - started < RESP_POLL_GRACE
                       else RESP_POLL_MAX)
        # timeout: sentinel 未確認でも応答があれば best-effort で返す
        if last:
            cleaned = last
            if use_sentinel:
                cleaned = _strip_final_sentinel(last, sentinel) or last.rstrip()
            return cleaned, f"WARN: {timeout}s 内に完了マーカー未検出。途中応答を返す"
        return None, f"{timeout}s 内に assistant 応答なし"
    finally:
        tmux("kill-session", "-t", session)
        _ACTIVE_SESSION = None


# claude CLI は「モデル出力」でなく CLI 自身の通知（週次リミット/未ログイン等）を画面に出すことがあり、
# 従来はそれを本文として stdout に流し exit 0 していた。下流は returncode を見ていても素通りするため、
# 通知文がそのまま成果物や**永続状態**になる。実害: 2026-07-09 にある自動処理の永続状態が丸ごと
# "You've hit your weekly limit · resets 11am" 55B に置換され、以後4日間その文字列のまま外へ出続けた。ここで fail-closed（非ゼロ終了）にして源流を塞ぐ。
# 通知は「出力の先頭がそれ」かつ単一行の短文。本文中でリミットを論じる正当な出力（「レート制限とは…」）を
# 誤爆しないよう、search でなく先頭アンカー + 単一行 + 長さで判定する（実測で誤検知1件を潰した結果の形）。
_CLI_NOTICE = re.compile(
    r"^\s*(you'?ve (hit|reached) your|weekly limit|usage limit|rate limit(ed)?\b|out of (credits|tokens)"
    r"|not logged in|please (run )?/login|invalid api key|authentication (failed|error))", re.I)


def is_cli_notice(s):
    """CLI 自身の短い通知（モデル出力でない）か。先頭一致・単一行・短文のみ＝リミットを論じる本文は通す。"""
    t = (s or "").strip()
    if not t or len(t) > 200 or "\n" in t:
        return False
    return bool(_CLI_NOTICE.match(t))


def read_prompt(argv_prompt, stdin=None):
    """入力境界で locale に依らず UTF-8 に正規化する(正しい UTF-8 は変えず、割れた・不正なバイトだけ U+FFFD に潰す)。

    cron の C ロケール等では、stdin/argv の不正なバイトが孤立サロゲートとして str に紛れ、後段の一時ファイルへの
    strict な UTF-8 書き込み(paste_prompt)で UnicodeEncodeError になって落ちる(2026-06-28 に定期実行で実際に落ちた)。
    - argv: Python はファイルシステムの符号化 + surrogateescape で復号する。符号化は UTF-8 とは限らない(Latin-1 の
      ロケールでは UTF-8 の b"caf\\xc3\\xa9" が "cafÃ©" になる)ので、os.fsencode で元のバイトに戻してから UTF-8 の
      replace で復号し直す(UTF-8 と決め打ちで戻すと化ける。codex review 2026-09-26)
    - stdin: テキスト層でなく bytes を読んで replace で復号する(テキスト層の既定のエラー処理に依らない)"""
    if argv_prompt is not None:
        try:
            raw = os.fsencode(argv_prompt)
        except UnicodeEncodeError:
            # sys.argv 以外から直接渡された str(ASCII のロケールで非 ASCII を含む等)。UTF-8 として戻す
            raw = argv_prompt.encode("utf-8", "surrogateescape")
        return raw.decode("utf-8", "replace")
    stream = stdin if stdin is not None else sys.stdin
    buf = getattr(stream, "buffer", None)
    if buf is None:  # バイト層を持たない差し替え(テストの StringIO 等)は、そのまま読む
        return stream.read()
    return buf.read().decode("utf-8", "replace")


def main():
    ap = argparse.ArgumentParser(description="claude -p の対話TUI(cli枠)代替")
    ap.add_argument("prompt", nargs="?", help="プロンプト (無ければ stdin)")
    ap.add_argument("--model")
    ap.add_argument("--effort", choices=["low", "medium", "high", "xhigh", "max"],
                    help="inner claude の --effort をそのまま上書き(既定は触らない)")
    ap.add_argument("--tools", default=None,
                    help='inner claude の --tools へ素通し(既定は付けない=全 tool)。"" で tool を全部外す')
    ap.add_argument("--cwd", default=str(DEFAULT_CWD))
    ap.add_argument("--permission-mode", default="bypassPermissions")
    ap.add_argument("--timeout", type=int, default=300)
    ap.add_argument("--startup-timeout", type=int, default=40)
    ap.add_argument("--no-sentinel", action="store_true")
    ap.add_argument("--no-lead", action="store_true",
                    help="貼り付けの前に本人の文として 1 行打ち込まない。sentinel モードでは従来どおり末尾に sentinel の"
                         "指示を足すので、一字一句そのまま送るには --no-sentinel も併用する")
    ap.add_argument("--reap", action="store_true",
                    help="所有プロセスが死んだ ccrun-* セッションを掃除して終了")
    ap.add_argument("--no-reap", action="store_true",
                    help="起動時の自動掃除(stale 回収)を無効化")
    ap.add_argument("--config-dir", default=None,
                    help="inner claude の CLAUDE_CONFIG_DIR を上書き（まっさら Claude 用・auth だけ symlink した空 config を渡すと個人設定/CLAUDE.md/memory 無しの素の Claude になる）")
    ap.add_argument("--resume", default=None, metavar="SESSION_ID",
                    help="既存セッション(transcript の UUID)を再開して追加ターンを送る。"
                         "会話の文脈が残るので「テストが赤だ、直せ」型の言い直しができる。"
                         "毎ターンは従来どおり独立した一発実行(TUI を飼い続けない)。"
                         "--no-sentinel とは併用不可")
    a = ap.parse_args()

    if a.reap:
        n = reap_stale_sessions()
        print(f"[claude-cli-run] reaped {n} stale session(s)", file=sys.stderr)
        sys.exit(0)

    _install_cleanup_handlers()
    if not a.no_reap:
        reap_stale_sessions()  # 過去の強制終了で残った孤児を自己修復

    prompt = read_prompt(a.prompt)
    if not prompt.strip():
        print("ERROR: 空プロンプト", file=sys.stderr)
        sys.exit(1)

    t0 = time.time()
    out, err = run(prompt, a.model, Path(a.cwd).expanduser(), a.permission_mode,
                   a.timeout, a.startup_timeout, not a.no_sentinel, a.config_dir,
                   a.resume, a.effort, tools=a.tools, lead=not a.no_lead)
    if err:
        print(f"[claude-cli-run] {err}", file=sys.stderr)
    if out is None:
        sys.exit(1)
    if is_cli_notice(out):
        # 本文でなく CLI の通知＝下流に本文として渡さない（stdout を汚さず非ゼロで落とす）。
        print(f"[claude-cli-run] CLI notice, not model output: {out.strip()[:120]}", file=sys.stderr)
        sys.exit(3)
    sys.stdout.write(out)
    if not out.endswith("\n"):
        sys.stdout.write("\n")
    print(f"[claude-cli-run] ok ({time.time()-t0:.0f}s, entrypoint=cli)", file=sys.stderr)


if __name__ == "__main__":
    main()
