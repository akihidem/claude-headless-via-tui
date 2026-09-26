#!/usr/bin/env python3
"""L0: claude-cli-run.py の inner コマンド組み立て(とくに --tools の素通し)を検める。

中心リスクは「隔離したつもりで隔離になっていない」こと。`--tools ""` は空文字を値に取るので、
shell 文字列へ組み立てる時に引用が落ちると空の語が消え、claude 側で `--tools` が次の語を値として
食うか起動に失敗する。どちらも呼び手からは「tool なしで走った」ように見えうる。ここでは組み立てた
文字列を shlex で割り戻し(tmux の `bash -lc` と同じ規則)、空文字が1語として残ることを実物で見る。

既定(None)の文字列が切り出し前と同じであること(既存の呼び手を
変えていないこと)と、CLI の --tools が run() まで落ちずに届くことも固定する。
tmux も claude も起動しない。

実行: python3 -m pytest -q test_claude_cli_run.py
"""
import importlib.util
import io
import os
import re
import shlex
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_SCRIPT = Path(__file__).with_name("claude-cli-run.py")
_spec = importlib.util.spec_from_file_location("claude_cli_run", _SCRIPT)
ccr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ccr)

UUID = "0f5c1a2b-3c4d-4e5f-8a9b-0c1d2e3f4a5b"


def words(inner):
    """tmux が `bash -lc` で実行する文字列を、shell と同じ規則で語に割る。"""
    return shlex.split(inner)


class BuildInnerCommandTest(unittest.TestCase):
    def test_default_adds_no_tools_flag(self):
        self.assertNotIn("--tools", words(ccr.build_inner_command(None, "plan")))

    def test_empty_tools_survives_as_one_empty_word(self):
        w = words(ccr.build_inner_command(None, "default", tools=""))
        i = w.index("--tools")
        self.assertLess(i + 1, len(w), "--tools の値が語として残っていない")
        self.assertEqual(w[i + 1], "", "空文字が1語で届かないと --tools が次の語を食う")

    def test_named_tools_pass_verbatim(self):
        w = words(ccr.build_inner_command(None, "default", tools="Read,Grep"))
        self.assertEqual(w[w.index("--tools") + 1], "Read,Grep")

    def test_existing_flags_are_unchanged_when_tools_is_absent(self):
        w = words(ccr.build_inner_command("sonnet", "plan", config_dir="/x/blank cfg",
                                          resume=UUID, effort="max"))
        self.assertIn("CLAUDE_CONFIG_DIR=/x/blank cfg", w)
        self.assertEqual(w[w.index("--permission-mode") + 1], "plan")
        self.assertEqual(w[w.index("--model") + 1], "sonnet")
        self.assertEqual(w[w.index("--effort") + 1], "max")
        self.assertEqual(w[w.index("--resume") + 1], UUID)
        self.assertNotIn("--tools", w)

    def test_default_string_is_the_pre_refactor_form(self):
        # 切り出し前の run() が組み立てていた文字列そのもの(既存の呼び手の起動を変えていない証拠)。
        expected = ("env -u CLAUDECODE -u CLAUDE_CODE_ENTRYPOINT -u CLAUDE_CODE_SESSION_ID "
                    "-u CLAUDE_CODE_CHILD_SESSION " + ccr.CLAUDE_BIN
                    + " --permission-mode plan --model haiku")
        self.assertEqual(ccr.build_inner_command("haiku", "plan"), expected)


class MainForwardsToolsTest(unittest.TestCase):
    """CLI で受けた --tools が run() に届くこと(argparse で受けて使わない経路を塞ぐ)。"""

    def _main_with(self, argv):
        seen = {}

        def fake_run(*args, **kwargs):
            seen["args"], seen["kwargs"] = args, kwargs
            return "ok", None

        with mock.patch.object(ccr, "run", fake_run), \
                mock.patch.object(ccr, "_install_cleanup_handlers", lambda: None), \
                mock.patch.object(sys, "argv", ["claude-cli-run.py", "--no-reap", *argv]), \
                mock.patch.object(sys, "stdout", io.StringIO()), \
                mock.patch.object(sys, "stderr", io.StringIO()):
            ccr.main()
        return seen

    def test_empty_tools_reaches_run(self):
        self.assertEqual(self._main_with(["--tools", "", "hello"])["kwargs"].get("tools"), "")

    def test_absent_tools_reaches_run_as_none(self):
        self.assertIsNone(self._main_with(["hello"])["kwargs"].get("tools"))


class ReadPromptTest(unittest.TestCase):
    """入力境界の UTF-8 正規化。C ロケールの cron で不正なバイトが孤立サロゲートに化け、一時ファイルへの strict な
    書き込みで落ちた(2026-06-28)。正しい UTF-8 は変えず、壊れたバイトだけ U+FFFD にする。"""

    class _Stdin:
        def __init__(self, data: bytes):
            self.buffer = io.BytesIO(data)

    def test_stdin_invalid_bytes_become_replacement_chars(self):
        got = ccr.read_prompt(None, self._Stdin(b"abc\xff\xfe def"))
        self.assertEqual(got, "abc\ufffd\ufffd def")
        got.encode("utf-8")  # 後段の strict な書き込みで落ちない

    def test_stdin_valid_utf8_is_unchanged(self):
        self.assertEqual(ccr.read_prompt(None, self._Stdin("和竿の釣行記".encode("utf-8"))), "和竿の釣行記")

    def test_argv_surrogates_are_normalized(self):
        raw = b"caf\xe9 ok".decode("utf-8", "surrogateescape")  # Python が不正な argv を復号した形
        got = ccr.read_prompt(raw)
        self.assertEqual(got, "caf\ufffd ok")
        got.encode("utf-8")

    def test_argv_is_restored_with_the_filesystem_encoding(self):
        # Latin-1 のロケールで Python が復号した argv(UTF-8 の "café" が "cafÃ©" になる)を、元のバイトに戻して読む
        latin1_fsencode = lambda s: s.encode("latin-1", "surrogateescape")  # noqa: E731
        with mock.patch.object(ccr.os, "fsencode", latin1_fsencode):
            self.assertEqual(ccr.read_prompt(b"caf\xc3\xa9".decode("latin-1")), "café")
            self.assertEqual(ccr.read_prompt(b"bad \xff".decode("latin-1")), "bad \ufffd", "不正な UTF-8 は置換")

    def test_argv_under_ascii_c_locale_subprocess(self):
        # UTF-8 モードを切った C ロケール(= 符号化は ascii + surrogateescape)の本物の Python で argv を渡す
        import subprocess
        code = ("import importlib.util,sys;"
                "spec=importlib.util.spec_from_file_location('m', sys.argv[1]);"
                "m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);"
                "sys.stdout.buffer.write(m.read_prompt(sys.argv[2]).encode('utf-8'))")
        env = {"LC_ALL": "C", "LANG": "C", "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0", "PATH": "/usr/bin:/bin"}
        r = subprocess.run([sys.executable, "-c", code, str(_SCRIPT), "和竿".encode("utf-8") + b" \xff"],
                           capture_output=True, env=env, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr.decode("utf-8", "replace"))
        self.assertEqual(r.stdout.decode("utf-8"), "和竿 \ufffd")

    def test_argv_valid_text_is_unchanged(self):
        # 本物の argv と同じ形で渡す(ロケールの符号化で復号した str)。直接の str だと ASCII のロケールで再現にならない
        self.assertEqual(ccr.read_prompt(os.fsdecode("和竿 summary".encode("utf-8"))), "和竿 summary")

    def test_direct_str_that_the_locale_cannot_encode_does_not_crash(self):
        def ascii_fsencode(s):
            return s.encode("ascii", "surrogateescape")
        with mock.patch.object(ccr.os, "fsencode", ascii_fsencode):
            self.assertEqual(ccr.read_prompt("和竿 summary"), "和竿 summary")

    def test_paste_file_write_survives_bad_input(self):
        text = ccr.read_prompt(None, self._Stdin(b"\x80\x81 broken"))
        with tempfile.NamedTemporaryFile("w", encoding="utf-8") as tf:
            tf.write(text)  # paste_prompt と同じ strict な書き込み


class LeadLineTest(unittest.TestCase):
    """貼り付けの前に打つ 1 行(lead_line)。貼り付けは <pasted_content> に包まれ、本人の文が無いと中の指示が
    無視されうる(2026-09-25 実測)ので、本人の文として 1 行打つ。その 1 行の形の床。"""

    def test_japanese_prompt_gets_japanese_lead_with_sentinel(self):
        line = ccr.lead_line("和竿の釣行記を要約して", "CCRUN_DONE_abcd1234")
        self.assertIn("私自身の依頼", line)
        self.assertIn("CCRUN_DONE_abcd1234", line)

    def test_english_prompt_gets_english_lead(self):
        line = ccr.lead_line("Summarize this changelog", "CCRUN_DONE_abcd1234")
        self.assertIn("my own request", line)
        self.assertIn("CCRUN_DONE_abcd1234", line)
        self.assertIsNone(ccr._JP_RE.search(line), "英語の依頼に日本語を足さない(応答の言語を引きずらない)")

    def test_language_is_decided_by_kana_and_share(self):
        cases = {
            "要約して": True,                                          # 短い日本語(かなあり)
            "和竿の釣行記を IG 用にして TG に送って": True,               # 英字まじりの日本語
            "Summarize this changelog": False,
            "Translate the phrase 「ありがとう」 into French and explain its nuance in detail.": False,  # 英語の中の短い引用
            "请把这段话翻译成英文": False,                                # 中国語(かな無し)
        }
        for prompt, want in cases.items():
            with self.subTest(prompt):
                self.assertIs(ccr._prompt_is_japanese(prompt), want)
                line = ccr.lead_line(prompt, None)
                self.assertEqual(bool(ccr._JP_RE.search(line)), want)

    def test_no_sentinel_lead_has_no_marker(self):
        for p in ("要約して", "summarize"):
            self.assertNotIn("CCRUN_DONE", ccr.lead_line(p, None))

    def test_lead_is_one_line_and_starts_safely(self):
        for p in ("和竿", "text"):
            for s in (None, "CCRUN_DONE_x"):
                line = ccr.lead_line(p, s)
                self.assertNotIn("\n", line, "打ち込みの改行は送信になる")
                self.assertNotIn(line[0], "/!#@", "起動記号で始めない")
                self.assertTrue(line.endswith(" "), "短い貼り付けは同じ行に続くので、区切りの空白で終える")
                if s:
                    self.assertRegex(line, re.escape(s) + r"\s", "印の直後は空白(本文や句点をくっつけない)")


class RunTypesThenPastesTest(unittest.TestCase):
    """run() が「本人の文を打つ → 貼る → Enter」の順で送り、sentinel の指示を打った行の側に載せること。
    tmux と transcript は差し替える(何も起動しない)。"""

    def _run(self, prompt, use_sentinel=True, lead=True):
        calls, pasted = [], []

        def fake_tmux(*args):
            calls.append(args)
            if args[0] == "load-buffer":
                pasted.append(Path(args[-1]).read_text(encoding="utf-8"))
            return mock.Mock(returncode=0, stdout="", stderr="")

        def fake_last(_tx):
            typed = " ".join(a[-1] for a in calls if a[:1] == ("send-keys",) and "-l" in a)
            body = " ".join(pasted)
            m = ccr.re.search(r"CCRUN_DONE_[0-9a-f]{8}", typed + " " + body)
            return "answer\n" + m.group(0) if m else "answer"

        with mock.patch.object(ccr, "tmux", fake_tmux), \
                mock.patch.object(ccr, "wait_for_tui_ready", lambda s, t: (True, "")), \
                mock.patch.object(ccr, "wait_for_new_transcript", lambda *a, **k: Path("/nonexistent.jsonl")), \
                mock.patch.object(ccr, "last_assistant_text", fake_last), \
                mock.patch.object(ccr.time, "sleep", lambda s: None):
            out, err = ccr.run(prompt, None, Path("/tmp"), "default", 5, 5, use_sentinel, lead=lead)
        order = [a[0] + (" -l" if "-l" in a else "") + (" Enter" if a[-1:] == ("Enter",) else "")
                 for a in calls if a[0] in ("send-keys", "load-buffer", "paste-buffer")]
        typed = [a[-1] for a in calls if a[:1] == ("send-keys",) and "-l" in a]
        return out, err, order, typed, pasted

    def test_types_lead_then_pastes_then_enter(self):
        out, err, order, typed, pasted = self._run("和竿の釣行記を要約して")
        self.assertEqual(order, ["send-keys -l", "load-buffer", "paste-buffer", "send-keys Enter"])
        self.assertEqual(len(typed), 1)
        self.assertRegex(typed[0], r"CCRUN_DONE_[0-9a-f]{8}", "sentinel の指示は本人の文の側に載る")
        self.assertEqual(pasted, ["和竿の釣行記を要約して"], "貼り付けは依頼そのもの(末尾に指示を足さない)")
        self.assertEqual((out, err), ("answer", None))

    def test_no_lead_keeps_the_old_appended_instruction(self):
        out, err, order, typed, pasted = self._run("和竿の釣行記を要約して", lead=False)
        self.assertEqual(typed, [])
        self.assertEqual(order, ["load-buffer", "paste-buffer", "send-keys Enter"])
        self.assertRegex(pasted[0], r"CCRUN_DONE_[0-9a-f]{8}", "打たない時は従来どおり貼り付けの末尾に指示")
        self.assertEqual((out, err), ("answer", None))

    def test_multiline_markdown_heading_prompt_gets_the_lead(self):
        prompt = "# レビュー依頼\n以下のコードを読んで、欠陥を重要度順に挙げてください。"
        _, _, order, typed, pasted = self._run(prompt)
        self.assertEqual(len(typed), 1, "見出しで始まる複数行の依頼にも本人の文を打つ")
        self.assertRegex(typed[0], r"CCRUN_DONE_[0-9a-f]{8}")
        self.assertEqual(pasted, [prompt], "sentinel の指示を貼り付けの中に戻さない")

    def test_mode_prefixed_input_is_not_prefixed(self):
        for prompt in ("/compact", "!git status", "# remember this",
                       "/my-command 引数1\n引数2", "!for f in *; do\n  echo $f\ndone"):
            with self.subTest(prompt):
                _, _, _, typed, pasted = self._run(prompt, use_sentinel=False)
                self.assertEqual(typed, [], "先頭の記号で入力の種類が変わるものの前に文を打つと効かなくなる")
                self.assertEqual(pasted, [prompt])

    def test_no_sentinel_types_plain_lead_and_pastes_verbatim(self):
        out, _, _, typed, pasted = self._run("Write a haiku", use_sentinel=False)
        self.assertEqual(len(typed), 1)
        self.assertNotIn("CCRUN_DONE", typed[0])
        self.assertEqual(pasted, ["Write a haiku"])
        self.assertEqual(out, "answer")


class MainForwardsLeadTest(MainForwardsToolsTest):
    def test_default_lead_is_on(self):
        self.assertIs(self._main_with(["hello"])["kwargs"].get("lead"), True)

    def test_no_lead_reaches_run(self):
        self.assertIs(self._main_with(["--no-lead", "hello"])["kwargs"].get("lead"), False)


if __name__ == "__main__":
    unittest.main()
