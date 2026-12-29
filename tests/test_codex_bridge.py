"""Contract tests. No real model requests, accounts or credentials."""

import json
import os
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

import codex_bridge as bridge


THREAD = "0199a213-81c0-7800-8aa1-bbab2a035a53"
URL = "https://t.me/example/88"
POSTS = {"posts": [{"url": URL, "text": "тест", "date": "2026-01-02"}]}
ITEM = dict(name="Осенний танец", character="Каэдэ", franchise="Тест", maker="Клён",
            scale="1/7", height_cm=26, nsfw=False, tags=[], url=URL, image="",
            vendor="Клён", status="preorder", condition="new", defects="",
            price=700, currency="CNY", rate=15, fee=1050, shipping=3050, deposit=3000,
            days=None, evidence="Расчёт из примера", date="2026-01-02")


def cli_response(data, thread=THREAD, completed=True, usage=None):
    rows = [
        dict(type="thread.started", thread_id=thread),
        dict(type="turn.started"),
        dict(type="item.completed", item=dict(type="agent_message", text="Подождите")),
        dict(type="item.completed", item=dict(type="agent_message", text=json.dumps(data))),
    ]
    if completed:
        event = dict(type="turn.completed")
        if usage is not None:
            event["usage"] = usage
        rows.append(event)
    return subprocess.CompletedProcess([], 0, stdout=b"\n".join(json.dumps(r).encode() for r in rows))


class CodexBridgeTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, TIRAZH_CODEX="1", TELEGRAM_SECRET="secret"))
        self.cli = self.enterContext(patch.object(bridge.subprocess, "run"))

    def test_opt_in_and_bad_thread_rejected_before_cli(self):
        with patch.dict(os.environ, TIRAZH_CODEX="0"):
            with self.assertRaisesRegex(RuntimeError, "отключён"):
                bridge.run("shop", {})
        for payload, thread in [({}, "--last"), ({"filters": {"api_hash": "secret"}}, None)]:
            with self.assertRaises(RuntimeError):
                bridge.run("expand", payload, thread)
        self.cli.assert_not_called()

    def test_feed_model_profile_and_reasoning_effort(self):
        self.cli.return_value=cli_response(dict(items=[],gaps=[]))
        with patch.dict(os.environ,FIGURES_HUB_FEED_MODEL='gpt-6.2-sol',FIGURES_HUB_FEED_EFFORT='high'):
            bridge.run('extract_feed',dict(posts=[],interests=[]))
            cmd=self.cli.call_args.args[0]
            self.assertEqual(cmd[cmd.index('--model')+1],'gpt-6.2-sol')
            self.assertIn('model_reasoning_effort="high"',cmd)
            bridge.run('discover',{})
            cmd=self.cli.call_args.args[0]
            self.assertEqual(cmd[cmd.index('--model')+1],'gpt-6.3-astra')

    def test_usage_from_cli_not_model_or_history(self):
        response = dict(items=[], gaps=[])
        readings = dict(input_tokens=2900, cached_input_tokens=1100, output_tokens=95,
                        reasoning_output_tokens=0, total_tokens=2995)
        self.cli.side_effect = [
            cli_response(response, usage=readings),
            cli_response(response, usage=dict(output_tokens=24, input_tokens=-2,
                                             cached_input_tokens=True, text="private")),
            cli_response(response)]
        self.assertEqual(bridge.run("discover", {})["usage"], readings)
        self.assertEqual(bridge.run("discover", {}, THREAD)["usage"], {"output_tokens": 24})
        self.assertIsNone(bridge.run("discover", {})["usage"])

    def test_usage_survives_rejected_response_and_subprocess_failure(self):
        readings = {"input_tokens": 17, "output_tokens": 5}
        raw = cli_response({"unexpected": "private"}, usage=readings)
        self.cli.side_effect = [raw, subprocess.CalledProcessError(1, "private", output=raw.stdout),
                                subprocess.TimeoutExpired("private", 180, output=raw.stdout + b'\n{')]
        for _ in range(3):
            with self.assertRaises(RuntimeError) as cm:
                bridge.run("discover", {})
            self.assertEqual(cm.exception.usage, readings)
            self.assertNotIn("private", str(cm.exception))

    def test_research_scope_fields(self):
        scope = dict(marketplaces=["example.org"], routes=["Почта"], known=["Модель"])
        for kind in ["discover", "extract"]:
            encoded = bridge._prompt(kind, {**scope, "unrelated":"private"}).decode()
            self.assertEqual(json.loads(encoded.split("Входные данные JSON:\n")[1]), scope)

    def test_shop_only_and_permissions(self):
        def inspect(cmd, **kw):
            schema = Path(cmd[cmd.index("--output-schema") + 1])
            self.assertEqual(schema.parent, kw["cwd"])
            self.assertEqual(set(json.loads(schema.read_text())["properties"]),
                             {"summary", "rules", "gaps"})
            self.assertIn("read-only", cmd)
            self.assertIn("shell_tool", cmd)
            self.assertIn("--ignore-user-config", cmd)
            self.assertIn('web_search="live"', cmd)
            self.assertNotIn("TELEGRAM_SECRET", kw["env"])
            self.assertNotIn(b"secret", kw["input"])
            self.assertNotIn("shopname", cmd)
            self.assertIn(b"shopname", kw["input"])
            return cli_response(dict(summary="Нет данных", rules=[], gaps=["ВК"]))

        self.cli.side_effect = inspect
        result = bridge.run("shop", {"name": "shopname", "sources": [{"url": URL, "x": "secret"}],
                                     "session": "secret"})
        self.assertEqual(result["gaps"], ["ВК"])
        self.assertFalse(self.cli.call_args.kwargs["cwd"].exists())

    def test_new_and_resumed_thread(self):
        self.cli.side_effect = [
            cli_response(dict(canonical="Каэдэ", aliases=["Kaede"], franchise="Тест")),
            cli_response(dict(items=[ITEM], gaps=["VK"])),
        ]
        expanded = bridge.run("expand", {"query": "Каэде"})
        self.assertEqual(expanded["aliases"], ["Kaede"])
        found = bridge.run("discover", {"query": "Каэдэ"}, expanded["thread_id"])
        self.assertEqual(found["items"][0]["price"], 700)
        self.assertEqual(self.cli.call_args.args[0][-3:], ["resume", THREAD, "-"])

    def test_extract_requires_an_actual_source_post(self):
        self.cli.return_value = cli_response(dict(items=[ITEM], gaps=[]))
        self.assertEqual(bridge.run("extract", POSTS)["items"], [ITEM])
        self.assertIn('web_search="disabled"', self.cli.call_args.args[0])
        with self.assertRaises(RuntimeError):
            bridge.run("extract", {"posts": []})

    def test_invalid_items_not_accepted(self):
        for change in [dict(price=-1), dict(date="2026-02-30"), dict(url="javascript:alert(1)"),
                       dict(url="https://127.0.0.1/"), dict(image="http://example.org/a.jpg"),
                       dict(status="proposed"), dict(rate=0), dict(nsfw="false")]:
            with self.subTest(change=change):
                self.cli.return_value = cli_response(dict(items=[ITEM | change], gaps=[]))
                with self.assertRaises(RuntimeError):
                    bridge.run("discover", {})

    def test_incomplete_or_wrong_thread_result_rejected(self):
        response = dict(items=[], gaps=[])
        for cli_result in [cli_response(response, completed=False),
                           cli_response(response, thread=THREAD[:-1]+"4")]:
            self.cli.return_value = cli_result
            with self.assertRaises(RuntimeError):
                bridge.run("discover", {}, THREAD)

    def test_no_raw_provider_trace_in_error(self):
        self.cli.side_effect = subprocess.TimeoutExpired("secret", 180)
        with self.assertRaisesRegex(RuntimeError, "180") as cm:
            bridge.run("expand", {"query": "secret"})
        self.assertNotIn("secret", str(cm.exception))
