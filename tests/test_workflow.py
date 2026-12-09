import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr
from datetime import timedelta
from io import StringIO
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import httpx
from mcp.shared.exceptions import McpError
from mcp.types import CallToolResult, ErrorData, TextContent

from travel_agent import (
    Agent,
    ContextCompactor,
    DeepSeek,
    MCP_STORE,
    MCP_TRACE,
    MCPTools,
    MemoryRecord,
    MemoryStore,
    ModelError,
    Offer,
    Railway,
    ROLLINGGO_HOTEL_MCP,
    Route,
    Store,
    TOOL_PREVIEW_LIMIT,
    Trip,
    WeatherQuery,
    Workflow,
    add_ground,
    amap_route,
    apply_fares,
    choose,
    demo_offers,
    dispatch,
    get_weather,
    match_intent,
    now,
    open_server,
    parse_row,
    prompt_user,
    rail_datetime,
    render_plan,
    rollinggo_failure,
    read_json,
    read_jsonl,
    route_points,
    write_json,
)


class TransportTests(unittest.TestCase):
    def test_intent_rules_only_accept_complete_unambiguous_queries(self):
        tomorrow = (now().date() + timedelta(days=1)).isoformat()
        matching = {
            "鄂州这几天天气怎么样？": ("get_weather", {"city": "鄂州"}),
            "请帮我查一下上海明天的天气": ("get_weather", {"city": "上海", "day": tomorrow}),
            "明天湖北省 鄂州市天气": ("get_weather", {"city": "湖北省 鄂州市", "day": tomorrow}),
            "朝阳，辽宁的天气": ("get_weather", {"city": "朝阳,辽宁"}),
            "查看已确认行程": ("query_memory", {"scope": "trips"}),
            "查看我的差旅偏好。": ("query_memory", {"scope": "preferences"}),
        }
        for query, expected in matching.items():
            with self.subTest(query=query):
                self.assertEqual(match_intent(query), expected)
        for query in (
            "别查鄂州天气", "鄂州天气，再查一下酒店", "鄂州和上海天气怎么样", "朝阳天气", "吉林天气",
            "明天改到下午", "明天上海后天天气", "昆山天气", "上海2026-02-30的天气",
            "不要查看已确认行程", "查看我的差旅偏好并找酒店", "明天从北京去上海出差，帮我安排行程",
        ):
            with self.subTest(query=query):
                self.assertIsNone(match_intent(query))

    def test_rollinggo_reports_missing_mcp_route(self):
        response = httpx.Response(404, request=httpx.Request("POST", ROLLINGGO_HOTEL_MCP))
        error = httpx.HTTPStatusError("not found", request=response.request, response=response)
        self.assertIn("HTTP 404", rollinggo_failure(error))
        terminated = McpError(ErrorData(code=32600, message="Session terminated"))
        self.assertIn("HTTP 404", rollinggo_failure(ExceptionGroup("task", [terminated])))

    def test_partial_fares_are_not_compared_as_total_costs(self):
        out_day = now().date() + timedelta(days=7)
        back_day = out_day + timedelta(days=2)
        outbound = demo_offers("北京", "上海", out_day, 1)["offers"]
        returns = demo_offers("上海", "北京", back_day, 1)["offers"]
        outbound[0]["price_cny"], outbound[1]["price_cny"] = None, 661
        returns[0]["price_cny"] = 598
        trip = Trip(origin="北京", destination="上海", departure_date=out_day, return_date=back_day,
                    budget_cny=3000)
        options, _ = choose(
            {"outbound_rail": {"offers": outbound}, "return_rail": {"offers": returns[:1]}},
            trip, {},
        )
        self.assertEqual(options[0]["label"], "交通报价较低，住宿待核实")
        self.assertEqual(options[0]["transport_total_cny"], 1259)
        self.assertFalse(options[0]["prices_complete"])
        self.assertTrue(all("换乘" not in option["label"] for option in options))
        output = render_plan({
            "trip": trip.model_dump(mode="json"), "demo": False, "run_id": "test",
            "options": options, "exceptions": {},
        })
        self.assertIn("暂无法确认总费用是否在预算内", output)

    def test_keeps_station_specific_queries_inside_requested_endpoints(self):
        railway = Railway(None)
        railway.stations = {"SHH": "上海", "AOH": "上海虹桥", "EGH": "金山北"}
        railway.cities = {code: "上海" for code in railway.stations}
        self.assertEqual(railway.station_scope("上海虹桥"), ("AOH", {"AOH"}))
        self.assertEqual(railway.station_scope("上海站"), ("SHH", {"SHH"}))
        self.assertEqual(railway.station_scope("上海市"), ("SHH", {"SHH", "AOH", "EGH"}))
        self.assertEqual(railway.station_scope("SHH"), ("SHH", {"SHH"}))

    def test_parses_overnight_and_waitlist(self):
        fields = [""] * 40
        fields[3], fields[6], fields[7] = "D1", "AAA", "BBB"
        fields[8], fields[9], fields[10], fields[11] = "23:00", "01:15", "02:15", "Y"
        fields[30], fields[31], fields[32] = "2", "候补", "无"
        day = now().date()
        rows = parse_row(fields, day, {"AAA": "甲站", "BBB": "乙站"}, 2, now())
        values = {item["fare"]: Offer.model_validate(item) for item in rows}
        self.assertEqual(values["二等座"].arrival.date(), day + timedelta(days=1))
        self.assertEqual(values["二等座"].seats, 2)
        self.assertEqual(values["一等座"].available, "waitlist")
        self.assertEqual(values["商务座"].available, "sold_out")
        apply_fares(rows, {"O": "¥55.50", "M": "78.50"}, 2)
        self.assertEqual(next(item for item in rows if item["fare"] == "二等座")["price_cny"], 111)
        self.assertIn("sold_out", [item["available"] for item in parse_row(fields, day, {}, 3, now())])

    def test_door_to_door_rejects_known_impossible_connection(self):
        day = now().date() + timedelta(days=2)
        payload = demo_offers("杭州", "广州", day, 1)
        offer = Offer.model_validate(payload["offers"][0])
        trip = Trip(origin="杭州", destination="广州", origin_address="实验室", venue="会场",
                    departure_date=day, arrival_by=rail_datetime(day, "13:40"), round_trip=False)
        first, second = route_points(offer, trip, "outbound")
        routes = {
            first: Route(minutes=35, source="测试地图"),
            second: Route(minutes=35, source="测试地图"),
        }
        self.assertIsNone(add_ground(offer, "outbound", trip, routes))
        self.assertIn("需核实", add_ground(offer, "outbound", trip, {})["timing"])
        trip.arrival_by = rail_datetime(day, "14:30")
        result = add_ground(offer, "outbound", trip, routes)
        self.assertEqual(result["leave_at"][11:16], "06:50")
        self.assertEqual(result["arrive_at"][11:16], "13:55")

        forecasts = {("杭州", day.isoformat()): {"weather_code": 61},
                     ("广州", day.isoformat()): {"weather_code": 95}}
        adjusted = add_ground(offer, "outbound", trip, routes, forecasts)
        self.assertEqual(adjusted["leave_at"][11:16], "06:35")
        self.assertEqual(adjusted["arrive_at"][11:16], "14:25")
        self.assertEqual(adjusted["minutes"], result["minutes"] + 45)
        trip.arrival_by = rail_datetime(day, "14:10")
        self.assertIsNone(add_ground(offer, "outbound", trip, routes, forecasts))


class LocalFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_memory_extraction_and_model_recall_reuse_records_across_sessions(self):
        candidate = {"name": "出差酒店偏好", "type": "user", "scope": "persistent", "description": "长期优先选全季",
                     "body": "用户今后出差优先住全季酒店。"}

        class Model:
            async def respond(self, messages, tools=None, **kwargs):
                system = messages[0]["content"]
                if "从对话里提取" in system:
                    return {"content": json.dumps([
                        candidate, candidate, {**candidate, "name": "临时偏好", "scope": "current_task"},
                        {**candidate, "name": "本次酒店", "body": "本次预算两百元。"},
                    ], ensure_ascii=False)}
                if "选择与用户当前请求相关" in system:
                    if "出差酒店偏好" not in messages[-1]["content"]:
                        raise AssertionError(messages)
                    return {"content": "[0]"}
                if messages[-1]["content"] == "下次出差考虑什么酒店？" and candidate["body"] not in system:
                    raise AssertionError(messages)
                return {"content": "已记录。"}

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            first = Store(root, "用户甲", "first")
            agent = Agent(first, None, Model(), False)
            self.assertEqual(await agent.ask("我平时出差优先住全季酒店。"), "已记录。")
            records = MemoryStore(first).records()
            self.assertEqual([item.body for item in records.values()], [candidate["body"]])
            self.assertIn("出差酒店偏好", (first.memory / "MEMORY.md").read_text(encoding="utf-8"))
            second = Store(root, "用户甲", "second")
            reopened = Agent(second, None, Model(), False)
            self.assertEqual(await reopened.ask("下次出差考虑什么酒店？"), "已记录。")
            self.assertEqual(MemoryStore(second).records(), records)
            self.assertEqual(MemoryStore(Store(root, "用户乙", "default")).records(), {})

    async def test_memory_consolidation_validates_records_and_keeps_typed_preferences(self):
        class Model:
            content = "[]"

            async def respond(self, messages, **kwargs):
                return {"content": self.content}

        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary), "local", "default")
            store.save_preference("酒店品牌", "全季", "replace")
            memory = MemoryStore(store)
            saved = memory.save_candidates([
                MemoryRecord(name=f"记忆 {i}", type="project", scope="persistent", description=f"项目描述 {i}", body=f"长期事实 {i}")
                for i in range(10)
            ])
            self.assertEqual(saved, 10)
            before = memory.records()
            model = Model()
            await memory.consolidate(model)
            self.assertEqual(memory.records(), before)
            model.content = '[{"name":"整理后的记忆","description":"统一事实","type":"project","body":"一个合并后的事实。"}]'
            await memory.consolidate(model)
            self.assertEqual(len(memory.records()), 2)
            self.assertEqual(store.preferences(), {"酒店品牌": ["全季"]})

    async def test_context_pipeline_archives_before_snipping_and_preserves_tool_pairs(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary), "local", "default")
            context = ContextCompactor(store)
            messages = []
            for i in range(11):
                messages.extend([
                    {"role": "user", "content": f"请求 {i}"},
                    {"role": "assistant", "content": None, "tool_calls": [{"id": f"a{i}"}, {"id": f"b{i}"}]},
                    {"role": "tool", "tool_call_id": f"a{i}", "content": f"首个结果 {i}", "result_id": f"aa{i}"},
                    {"role": "tool", "tool_call_id": f"b{i}", "content": f"次个结果 {i}", "result_id": f"bb{i}"},
                    {"role": "assistant", "content": f"回复 {i}"},
                ])
            messages.pop()
            compacted = context.snip(messages)
            self.assertLess(len(compacted), len(messages))
            self.assertEqual(read_jsonl(next(store.context_archives.glob("*.jsonl"))), messages)
            for i, message in enumerate(compacted):
                if calls := message.get("tool_calls"):
                    self.assertEqual([row["tool_call_id"] for row in compacted[i + 1:i + 3]], [call["id"] for call in calls])
            self.assertIn({"role": "user", "content": "请求 10"}, compacted)

    async def test_context_size_pipeline_shrinks_older_results_and_summarizes_if_still_large(self):
        class Model:
            summaries = 0

            async def respond(self, messages, **kwargs):
                self.summaries += 1
                return {"content": "保留会议时间和总预算。"}

        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary), "local", "default")
            context = ContextCompactor(store)
            model = Model()
            messages = [{"role": "user", "content": "请继续核对行程"}]
            for i in range(6):
                messages.extend([
                    {"role": "assistant", "content": None, "tool_calls": [{"id": str(i)}]},
                    {"role": "tool", "tool_call_id": str(i), "content": "结果" * 6000, "result_id": f"ref{i}"},
                ])
            shrink = await context.prepare(model, messages, "请继续核对行程", "系统背景")
            self.assertEqual(model.summaries, 0)
            tool_messages = [message for message in shrink if message["role"] == "tool"]
            self.assertEqual(json.loads(tool_messages[0]["content"])["result_id"], "ref0")
            self.assertEqual(tool_messages[-1]["content"], "结果" * 6000)
            long_history = [{"role": "user", "content": "旧任务" * 20_000},
                            {"role": "assistant", "content": "已处理。"},
                            {"role": "user", "content": "还有什么待办？"}]
            compacted = await context.prepare(model, long_history, "还有什么待办？", "系统背景")
            self.assertEqual(model.summaries, 1)
            self.assertEqual(compacted[-1]["content"], "还有什么待办？")
            self.assertIn("保留会议时间和总预算", compacted[0]["content"])
            self.assertEqual(read_jsonl(next(store.context_archives.glob("*.jsonl"))), long_history)

    async def test_model_compact_tool_executes_the_whole_tool_batch_before_archive(self):
        class Model:
            rounds = 0

            async def respond(self, messages, tools=None, **kwargs):
                if tools:
                    self.rounds += 1
                    if self.rounds == 1:
                        return {"tool_calls": [
                            {"id": "compact-1", "function": {"name": "compact", "arguments": "{}"}},
                            {"id": "memory-1", "function": {"name": "query_memory", "arguments": '{"scope":"all"}'}},
                        ]}
                    if not any("请查询记忆并压缩会话" in item["content"] for item in messages):
                        raise AssertionError(messages)
                    return {"content": "已整理。"}
                summary = "会话已归档。" if "归纳" in messages[0]["content"] else "[]"
                return {"content": summary}

        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary), "local", "default")
            agent = Agent(store, None, Model(), False)
            self.assertEqual(await agent.ask("请查询记忆并压缩会话"), "已整理。")
            archive = read_jsonl(next(store.context_archives.glob("*.jsonl")))
            self.assertEqual([item["tool_call_id"] for item in archive if item["role"] == "tool"], ["compact-1", "memory-1"])
            self.assertEqual(agent.model.rounds, 2)

    async def test_deepseek_context_limit_retries_after_archiving(self):
        model_requests = []

        def model(request):
            payload = json.loads(request.content)
            if "tools" not in payload:
                body = "此前用户的行程信息。" if "归纳" in payload["messages"][0]["content"] else "[]"
                return httpx.Response(200, json={"choices": [{"message": {"content": body}}]})
            model_requests.append(payload["messages"])
            if len(model_requests) == 1:
                return httpx.Response(400, json={"error": {"code": "context_length_exceeded"}})
            return httpx.Response(200, json={"choices": [{"message": {"content": "已继续处理。"}}]})

        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary), "local", "default")
            for i in range(6):
                store.turn(f"用户消息 {i}", f"答复 {i}")
            async with httpx.AsyncClient(transport=httpx.MockTransport(model)) as http:
                agent = Agent(store, None, DeepSeek(http, "mock-credential"), False)
                self.assertEqual(await agent.ask("请继续按原预算安排行程"), "已继续处理。")
            self.assertEqual(len(model_requests), 2)
            self.assertTrue(any("此前用户的行程信息" in item.get("content", "") for item in model_requests[1]))
            self.assertEqual(model_requests[1][-1]["content"], "请继续按原预算安排行程")
            self.assertEqual(len(list(store.context_archives.glob("*.jsonl"))), 1)
            self.assertEqual(read_json(store.context_file)["through"], 7)

    async def test_rule_dispatches_once_and_uses_deepseek_only_to_summarize(self):
        requests = []

        def model(request):
            payload = json.loads(request.content)
            requests.append(payload)
            self.assertNotIn("tools", payload)
            facts = json.loads(payload["messages"][-1]["content"])
            if "对话" in facts:
                return httpx.Response(200, json={"choices": [{"message": {"content": "[]"}}]})
            self.assertEqual(facts["问题"], "鄂州这几天天气怎么样")
            self.assertEqual(facts["查询结果"]["city"], "鄂州")
            self.assertEqual(len(facts["查询结果"]["forecast"]), 3)
            return httpx.Response(200, json={"choices": [{"message": {"content": "鄂州的预报已查到。"}}]})

        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary), "local", "default")
            async with (
                open_server(True) as server,
                MCPTools(server) as tools,
                httpx.AsyncClient(transport=httpx.MockTransport(model)) as http,
            ):
                agent = Agent(store, tools, DeepSeek(http, "mock-credential"), False)
                self.assertEqual(await agent.ask("鄂州这几天天气怎么样"), "鄂州的预报已查到。")
            self.assertEqual(len(requests), 2)
            records = [read_json(path) for path in store.tool_results.glob("*.json")]
            self.assertEqual([(entry["origin"], entry["name"]) for entry in records], [("rule", "get_weather")])
            turns = read_jsonl(store.session / "transcript.jsonl")
            self.assertEqual(turns[0]["tools"], [{"id": records[0]["id"], "name": "get_weather"}])

    async def test_named_users_keep_separate_memory_summaries_and_tool_results(self):
        class Model:
            async def respond(self, messages, **kwargs):
                return {"content": "甲的旧对话摘要"}

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with patch("builtins.input", side_effect=["../外部", "  张三  "]), redirect_stderr(StringIO()) as stderr:
                name = prompt_user()
            self.assertEqual(name, "张三")
            self.assertIn("用户名须为", stderr.getvalue())
            alice = Store(root / "data", name, "default")
            bob = Store(root / "data", "李四", "default")
            self.assertEqual(alice.root.name, "张三")
            self.assertEqual(bob.root.name, "李四")
            alice.save_preference("酒店品牌", "全季", "replace")
            for _ in range(18):
                alice.turn("上海", "已记录")
            first = Agent(alice, None, Model(), False, workspace=root)
            self.assertIn("已保存", await first.compact_session())
            summary = read_json(alice.session / "summary.json")
            self.assertEqual(summary["text"], "甲的旧对话摘要")
            self.assertEqual(len(read_jsonl(Path(summary["archive"]))), 36)
            self.assertEqual(bob.context(), ("", []))
            self.assertEqual(bob.preferences(), {})
            result, result_id = await first.invoke("query_memory", {"scope": "preferences"})
            self.assertEqual(result["preferences"], {"酒店品牌": ["全季"]})
            second = Agent(bob, None, None, True, workspace=root)
            result, _ = await second.invoke("read_tool_result", {"id": result_id})
            self.assertEqual(result["status"], "error")
            result, _ = await second.invoke("read_file", {"path": "data/张三/memory/MEMORY.md"})
            self.assertEqual(result["status"], "error")

    async def test_mcp_trace_shows_name_status_and_duration_without_credentials(self):
        class Supplier:
            async def call_tool(self, name, params):
                return CallToolResult(content=[TextContent(type="text", text=json.dumps({
                    "status": "ok", "result_text": "x" * 2500,
                }))])

        client = MCPTools("https://example.invalid/?key=hidden-key", "hidden-token", label="高德")
        client.session = Supplier()
        client.tools = {"maps_geo"}
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary)
            store = Store(path, "张三", "default")
            setting = MCP_TRACE.set(True)
            recording = MCP_STORE.set(store)
            try:
                with redirect_stderr(StringIO()) as stderr:
                    await client.call("maps_geo", address="hidden-address")
                    await client.call("maps_unknown")
            finally:
                MCP_STORE.reset(recording)
                MCP_TRACE.reset(setting)
            trace = stderr.getvalue()
            self.assertIn("[MCP 高德] → maps_geo", trace)
            self.assertRegex(trace, r"\[MCP 高德\] ← maps_geo · ok · \d+ ms")
            self.assertIn("maps_unknown · unavailable", trace)
            self.assertNotIn("hidden-", trace)
            self.assertNotIn("result_text", trace)
            records = {record["name"]: record for file in store.tool_results.glob("*.json")
                       if (record := read_json(file))}
            self.assertEqual(set(records), {"maps_geo", "maps_unknown"})
            self.assertEqual(records["maps_geo"]["origin"], "mcp")
            self.assertEqual(records["maps_geo"]["provider"], "高德")
            self.assertEqual(len(records["maps_geo"]["result"]["result_text"]), 2500)
            self.assertNotIn("hidden-key", json.dumps(records))
            self.assertFalse(Store(path, "李四", "default").tool_results.exists())
            agent = Agent(store, None, None, True)
            preview = await dispatch(agent, f"/tool-result {records['maps_geo']['id']}")
            self.assertLessEqual(len(preview), TOOL_PREVIEW_LIMIT)

    async def test_file_tools_run_through_hooks_and_archive_errors_and_results(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store = Store(root / "data", "local", "default")
            agent = Agent(store, None, None, True, workspace=root, tool_output="preview")
            calls = []
            agent.hooks.register_hook("PostToolUse", lambda call, result: calls.append((call.name, call.id, result)))
            with redirect_stderr(StringIO()) as stderr:
                await dispatch(agent, '/tool write_file {"path":"notes/test.md","content":"# 差旅\\n原文\\n"}')
                result, _ = await agent.invoke("edit_file", {"path": "notes/test.md", "old_text": "原文\n", "new_text": " 修改后\n"})
                self.assertEqual(result["status"], "ok")
                result, result_id = await agent.invoke("read_file", {"path": "notes/test.md", "limit": 5})
                self.assertEqual(result["content"], "# 差旅\n")
                self.assertEqual(result["next_offset"], 5)
                for path in (".ENV.local", "../outside.txt"):
                    rejected, _ = await agent.invoke("read_file", {"path": path})
                    self.assertEqual(rejected["status"], "error")
                blocked, _ = await agent.invoke("write_file", {"path": "notes/test.md", "content": "覆盖"})
                self.assertEqual(blocked["status"], "error")
            self.assertIn(f"[工具 read_file · {result_id}]", stderr.getvalue())
            record = json.loads(await dispatch(agent, f"/tool-result {result_id}"))
            self.assertEqual((record["name"], record["result"]), ("read_file", result))
            self.assertEqual(len(calls), 6)
            self.assertEqual(len(list(store.tool_results.glob("*.json"))), 6)
            self.assertEqual((root / "notes/test.md").read_text(encoding="utf-8"), "# 差旅\n 修改后\n")

    async def test_large_tool_result_is_recoverable_after_context_compaction(self):
        class Source:
            async def call(self, name, **params):
                return {"status": "ok", "city": "杭州", "description": "天气" * 18_000}

        class Model:
            requests = 0
            reference = None

            async def respond(self, messages, tools=None, **kwargs):
                if tools is None:
                    return {"content": "[]"}
                self.requests += 1
                if self.requests == 1:
                    return {"tool_calls": [{"id": "query", "function": {
                        "name": "get_weather", "arguments": '{"city":"杭州"}',
                    }}]}
                if self.requests == 2:
                    self.reference = json.loads(messages[-1]["content"])
                return {"content": "已查询。"}

        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary), "local", "default")
            model = Model()
            agent = Agent(store, Source(), model, False)
            events = []
            agent.hooks.register_hook("UserPromptSubmit", lambda query: events.append(query))
            agent.hooks.register_hook("Stop", lambda query, reply: events.append(reply))
            query = "查一下杭州天气，再说说是否适合安排室外活动"
            with redirect_stderr(StringIO()) as stderr:
                self.assertEqual(await agent.ask(query), "已查询。")
            self.assertEqual(stderr.getvalue(), "")
            self.assertEqual(events, [query, "已查询。"])
            self.assertTrue(model.reference["output_truncated"])
            result_id = model.reference["result_id"]
            self.assertLessEqual(len(model.reference["preview"]), 2000)
            saved = read_json(store.tool_results / f"{result_id}.json")
            self.assertEqual(saved["result"]["description"], "天气" * 18_000)
            self.assertEqual(read_jsonl(store.session / "transcript.jsonl")[0]["tools"],
                             [{"name": "get_weather", "id": result_id}])
            page, _ = await agent.invoke("read_tool_result", {"id": result_id, "limit": 600})
            self.assertEqual(page["status"], "ok")
            self.assertEqual(page["next_offset"], 600)
            await dispatch(agent, "/tools full")
            with redirect_stderr(StringIO()) as stderr:
                preview = await dispatch(agent, '/tool get_weather {"city":"杭州"}')
            self.assertLessEqual(len(preview), TOOL_PREVIEW_LIMIT)
            self.assertLessEqual(len(stderr.getvalue().split("\n", 1)[1].rstrip("\n")), TOOL_PREVIEW_LIMIT)

    async def test_amap_resolves_official_geocode_and_place_detail(self):
        cases = []

        class Supplier:
            async def call_tool(self, name, params):
                cases.append((name, params))
                if name == "maps_geo":
                    if params["address"] == "上海虹桥站":
                        payload = {"return": [{"location": "121.32,31.19", "level": "兴趣点"}]}
                    else:
                        payload = {"return": []}
                elif name == "maps_text_search":
                    payload = {"pois": [{"name": "国家会展中心(上海)", "id": "EXPO"}]}
                elif name == "maps_search_detail":
                    payload = {"name": "国家会展中心(上海)", "city": "上海市", "location": "121.29,31.19"}
                else:
                    expected = {"origin": "121.32,31.19", "destination": "121.29,31.19"}
                    if params != expected:
                        raise AssertionError(params)
                    payload = {"route": {"paths": [
                        {"duration": "900", "steps": [{"road": "较慢路线"}]},
                        {"cost": {"duration": "601"}, "steps": [{"road_name": "崧泽大道"}]},
                    ]}}
                return CallToolResult(content=[TextContent(type="text", text=json.dumps(payload))])

        tools = MCPTools("https://example.invalid")
        tools.session = Supplier()
        tools.tools = {"maps_geo", "maps_text_search", "maps_search_detail", "maps_direction_driving"}

        async def enter(_):
            return tools

        with patch("travel_agent.amap_configured_url", return_value="https://example.invalid"), patch.object(MCPTools, "__aenter__", enter):
            route = await amap_route("上海", "上海虹桥站", "国家会展中心（上海）")
        self.assertEqual(route["status"], "ok", route)
        self.assertEqual(route["minutes"], 11)
        self.assertEqual(route["roads"], ["崧泽大道"])
        directions = urlsplit(route["url"])
        self.assertEqual(directions.netloc, "uri.amap.com")
        self.assertEqual(parse_qs(directions.query)["to"], ["121.29,31.19,国家会展中心（上海）"])
        self.assertIn(("maps_text_search", {"city": "上海", "keywords": "国家会展中心"}), cases)
        self.assertIn(("maps_search_detail", {"id": "EXPO"}), cases)

    async def test_amap_reports_provider_error_without_raw_message(self):
        class Supplier:
            async def call_tool(self, name, params):
                return CallToolResult(isError=True, content=[
                    TextContent(type="text", text="Geocoding failed: INVALID_USER_KEY"),
                ])

        async def enter(client):
            client.session = Supplier()
            client.tools = {"maps_geo"}
            return client

        with patch("travel_agent.amap_configured_url", return_value="https://example.invalid"), patch.object(MCPTools, "__aenter__", enter):
            route = await amap_route("上海", "上海虹桥站", "国家会展中心（上海）")
        self.assertEqual(route["status"], "unavailable")
        self.assertIn("10001", route["message"])
        self.assertNotIn("Geocoding failed", route["message"])

    async def test_weather_queries_a_specific_day_and_respects_forecast_window(self):
        day = now().date()
        tomorrow = day + timedelta(days=1)

        def weather_data(request):
            if request.url.host == "geocoding-api.open-meteo.com":
                self.assertEqual(request.url.params["name"], "上海")
                return httpx.Response(200, json={"results": [
                    {"name": "上海", "admin1": "上海市", "feature_code": "PPLA", "latitude": 31.2, "longitude": 121.5},
                ]})
            self.assertEqual(request.url.params["timezone"], "Asia/Shanghai")
            self.assertEqual(request.url.params["forecast_days"], "2")
            return httpx.Response(200, json={"daily": {
                "time": [day.isoformat(), tomorrow.isoformat()], "weather_code": [0, 95],
                "temperature_2m_min": [8, 7], "temperature_2m_max": [12, 10],
                "precipitation_probability_max": [0, 90], "wind_gusts_10m_max": [20, 60],
            }})

        async with httpx.AsyncClient(transport=httpx.MockTransport(weather_data)) as http:
            result = await get_weather(http, WeatherQuery(city="上海市", day=tomorrow), False)
            self.assertEqual(result["status"], "ok")
            self.assertEqual([(item["date"], item["description"]) for item in result["forecast"]],
                             [(tomorrow.isoformat(), "雷暴")])
            unavailable = await get_weather(http, WeatherQuery(city="上海", day=day + timedelta(days=16)), False)
            self.assertEqual(unavailable["status"], "unavailable")
            self.assertEqual(unavailable["forecast"], [])

    async def test_weather_retries_city_names_with_the_municipal_suffix(self):
        day = now().date()
        queries = []

        def weather_data(request):
            if request.url.host == "geocoding-api.open-meteo.com":
                query = request.url.params["name"]
                queries.append(query)
                if query == "鄂州":
                    return httpx.Response(200, json={})
                self.assertEqual(query, "鄂州市")
                return httpx.Response(200, json={"results": [
                    {"name": "鄂州市", "admin1": "湖南", "feature_code": "PPLA2", "latitude": 28.1, "longitude": 109.1},
                    {"name": "鄂州市某社区", "admin1": "湖北", "latitude": 28.0, "longitude": 109.0},
                    {"name": "鄂州市", "admin1": "湖北", "feature_code": "PPLA2", "latitude": 30.39607, "longitude": 114.88655},
                ]})
            self.assertEqual(request.url.params["latitude"], "30.39607")
            self.assertEqual(request.url.params["longitude"], "114.88655")
            return httpx.Response(200, json={"daily": {
                "time": [day.isoformat()], "weather_code": [0], "temperature_2m_min": [8],
                "temperature_2m_max": [12], "precipitation_probability_max": [0], "wind_gusts_10m_max": [20],
            }})

        async with httpx.AsyncClient(transport=httpx.MockTransport(weather_data)) as http:
            for city in ("鄂州", "鄂州市", "鄂州， 湖北省", "湖北省 鄂州市"):
                result = await get_weather(http, WeatherQuery(city=city, day=day), False)
                self.assertEqual(result["status"], "ok", result)
                self.assertEqual(result["location"], "鄂州市")
        self.assertEqual(queries, ["鄂州", "鄂州市"] * 4)

    async def test_weather_rejects_counties_districts_and_mismatched_provinces_before_geocoding(self):
        def unexpected_query(request):
            raise AssertionError(f"天气校验后仍请求了网络：{request.url}")

        async with httpx.AsyncClient(transport=httpx.MockTransport(unexpected_query)) as http:
            for city in ("昆山", "昆山市", "仙桃市", "神农架林区", "朝阳区", "北京朝阳", "湖北省鄂州市华容区",
                         "朝阳， 北京", "鄂州，湖南", "广东省", "东京"):
                result = await get_weather(http, WeatherQuery(city=city), False)
                self.assertEqual(result["status"], "unavailable", city)
                self.assertIn("地级市及以上", result["message"])
            for city, province in (("朝阳，辽宁", "辽宁省"), ("北京", "北京市"), ("吉林省 吉林市", "吉林省")):
                result = await get_weather(http, WeatherQuery(city=city), True)
                self.assertEqual(result["status"], "ok", city)
                self.assertEqual(result["province"], province)

    async def test_rollinggo_hotel_works_with_legacy_flight_keys_present(self):
        day = now().date() + timedelta(days=7)
        check_in, check_out = day.isoformat(), (day + timedelta(days=2)).isoformat()
        calls = []

        class Supplier:
            def __init__(self, url, token, *, label):
                self.url, self.token = url, token

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return None

            async def call(self, tool, **args):
                calls.append((self.url, self.token, tool, args))
                if tool == "searchHotels":
                    return {"success": True, "hotelList": [{
                        "hotelId": 123, "name": "上海会议中心酒店", "address": "上海测试路1号",
                        "price": {"lowestPrice": 1, "currency": "CNY"},
                    }]}
                if tool == "getHotelDetail":
                    return {
                        "success": True, "checkIn": check_in, "checkOut": check_out,
                        "roomRatePlans": [
                            {"roomNameCn": "大床房", "averagePrice": 320, "currency": "CNY",
                             "isOnRequest": False, "mealAmount": 1, "cancelPolicy": "可免费取消"},
                            {"roomNameCn": "待确认房型", "averagePrice": 9, "currency": "CNY", "isOnRequest": True},
                        ],
                    }
                raise AssertionError(tool)

        cleared = {"ROLLINGGO_API_KEY": "test-only", "VARIFLIGHT_API_KEY": "unused", "SKYSCANNER_API_KEY": "unused"}
        with patch.dict(os.environ, cleared, clear=True), patch("travel_agent.MCPTools", Supplier):
            async with open_server(False) as server, MCPTools(server) as tools:
                self.assertNotIn("search_flights", tools.tools)
                hotels = await tools.call("search_hotels", city="上海", venue="会场",
                                          check_in=check_in, check_out=check_out, travelers=3, rooms=2)
        self.assertEqual(hotels["hotels"][0]["room"], "大床房")
        self.assertEqual(hotels["hotels"][0]["total_cny"], 1280)
        self.assertTrue(hotels["hotels"][0]["tax_included"])
        self.assertEqual({call[0] for call in calls}, {ROLLINGGO_HOTEL_MCP})
        self.assertTrue(all(call[1] == "test-only" for call in calls))
        self.assertEqual(calls[-1][3]["occupancyParam"], {"roomCount": 2, "adultCount": 2})

    async def test_meeting_duration_does_not_decide_return_or_arrival_time(self):
        outbound = now().date() + timedelta(days=7)
        fabricated = outbound + timedelta(days=2)

        def model(request):
            args = json.dumps({"trip": {
                "origin": "北京", "destination": "上海", "departure_date": outbound.isoformat(),
                "arrival_by": f"{outbound.isoformat()}T21:00:00", "return_date": fabricated.isoformat(),
                "check_out": fabricated.isoformat(), "budget_cny": 3000, "arrival_flexible": True,
            }})
            return httpx.Response(200, json={"choices": [{"message": {"content": None, "tool_calls": [{
                "id": "plan", "type": "function", "function": {"name": "plan_trip", "arguments": args},
            }]}}]})

        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary), "local", "meeting")
            async with httpx.AsyncClient(transport=httpx.MockTransport(model)) as http:
                agent = Agent(store, None, DeepSeek(http, "mock-credential"), False)
                reply = await agent.ask(f"{outbound.month}月{outbound.day}日去上海开会两天，从北京出发，预算3000")
                self.assertIn("会议所在的日期和开始时间", reply)
                self.assertIn("返程日期", reply)
                self.assertNotIn("方案 1", reply)
                draft = store.session_state()["draft"]
                self.assertEqual(draft["budget_cny"], 3000)
                self.assertIsNone(draft["arrival_by"])
                self.assertIsNone(draft["return_date"])
                self.assertIsNone(draft["check_out"])
                self.assertFalse(draft["arrival_flexible"])
                self.assertFalse(store.runs.exists())

    async def test_deepseek_tool_call_uses_structured_result(self):
        requests = []

        def model(request):
            data = json.loads(request.content)
            if "tools" not in data:
                return httpx.Response(200, json={"choices": [{"message": {"content": "[]"}}]})
            requests.append(data)
            self.assertNotIn("search_policy", {item["function"]["name"] for item in data["tools"]})
            if len(requests) == 1:
                message = {"role": "assistant", "content": None, "tool_calls": [{
                    "id": "test", "type": "function", "function": {
                        "name": "get_weather", "arguments": '{"city":"杭州"}',
                    },
                }]}
            else:
                self.assertEqual(data["messages"][-1]["tool_call_id"], "test")
                self.assertEqual(json.loads(data["messages"][-1]["content"])["city"], "杭州")
                message = {"role": "assistant", "content": "杭州多云。"}
            self.assertEqual(data["thinking"], {"type": "disabled"})
            return httpx.Response(200, json={"choices": [{"message": message}]})

        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary), "local", "demo")
            async with (
                open_server(True) as server,
                MCPTools(server) as tools,
                httpx.AsyncClient(transport=httpx.MockTransport(model)) as http,
            ):
                agent = Agent(store, tools, DeepSeek(http, "mock-credential"), False)
                self.assertEqual(await agent.ask("杭州天气怎么样，今天适合在室外活动吗？"), "杭州多云。")
                self.assertEqual(len(requests), 2)

    async def test_follow_up_after_reopen_and_resumable_inventory(self):
        day = now().date() + timedelta(days=2)
        back = day + timedelta(days=2)
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary), "local", "demo")
            async with open_server(True) as server, MCPTools(server) as tools:
                agent = Agent(store, tools, None, True)
                question = await agent.ask(f"{day.isoformat()}从杭州去广州，帮我安排行程")
                self.assertIn("返程日期", question)
                self.assertEqual(store.session_state()["draft"]["destination"], "广州")
                old_state = store.session_state()
                old_state["draft"].update(organization="模板单位", policy_url="https://example.invalid/old")
                store.save_session(old_state)
            async with open_server(True) as server, MCPTools(server) as tools:
                agent = Agent(store, tools, None, True)
                self.assertNotIn("search_web", tools.tools)
                self.assertNotIn("search_policy", tools.tools)
                question = await agent.ask(f"{back.isoformat()}回来")
                self.assertIn("住宿希望靠近哪里", question)
                self.assertFalse(store.runs.exists())
                answer = await agent.ask("广州会展中心附近")
                self.assertIn("模拟数据", answer)
                self.assertIn("方案 1", answer)
                self.assertIn("返程", answer)
                self.assertIn("行程天气", answer)
                self.assertIn("到站后直达 广州高铁站", answer)
                self.assertIn("广州会展中心", store.session_state()["draft"]["hotel_area"])
                run_id = store.session_state()["last_run"]
                directory = store.run_dir(run_id)
                entries = read_jsonl(directory / "journal.jsonl")
                before = len(entries)
                tool_records = [read_json(path) for path in store.tool_results.glob("*.json")]
                self.assertTrue(any(record["origin"] == "workflow" and record["run_id"] == run_id
                                    for record in tool_records))
                self.assertEqual({entry["kind"] for entry in entries}, {"rail", "hotels", "route", "weather"})
                self.assertEqual([entry["kind"] for entry in entries].count("rail"), 2)
                self.assertEqual([entry["kind"] for entry in entries].count("weather"), 2)
                old_run = read_json(directory / "run.json")
                old_run["trip"].update(organization="模板单位", policy_url="https://example.invalid/old")
                write_json(directory / "run.json", old_run)
                result = await agent.workflow.run(run_id)
                self.assertEqual(len(read_jsonl(directory / "journal.jsonl")), before)
                self.assertEqual(result["run_id"], run_id)
                self.assertNotIn("organization", result["trip"])
                self.assertNotIn("policy_url", result["trip"])
                self.assertTrue(all(option["outbound"]["offer"]["mode"] == "rail" for option in result["options"]))
                await agent.workflow.run(run_id, refresh=True)
                refreshed = read_jsonl(directory / "journal.jsonl")[before:]
                self.assertTrue(refreshed)
                self.assertEqual([entry["kind"] for entry in refreshed].count("weather"), 2)
                self.assertEqual(len(read_jsonl(store.session / "transcript.jsonl")), 3)
                with self.assertRaisesRegex(ValueError, "模拟方案"):
                    agent.workflow.confirm(run_id, 1)

    async def test_station_to_hotel_is_separate_from_the_meeting_transfer(self):
        day = now().date() + timedelta(days=2)
        back = day + timedelta(days=2)
        trip = Trip(origin="北京", destination="上海", departure_date=day, return_date=back,
                    venue="会议中心", hotel_area="虹桥商务区", arrival_by=rail_datetime(day, "21:00"))
        calls = []

        class Sources:
            async def call(self, tool, **args):
                calls.append((tool, args))
                if tool == "search_rail":
                    payload = demo_offers(args["origin"], args["destination"],
                                          type(day).fromisoformat(args["day"]), args["travelers"])
                    if args["destination"] == "上海":
                        for offer in payload["offers"]:
                            offer["destination"] = "上海虹桥"
                    return payload
                if tool == "search_hotels":
                    from travel_agent import demo_hotels
                    return demo_hotels("上海", day, back, 1)
                if tool == "ground_route" and args["origin"] == "上海虹桥站" and args["destination"] == "上海会展中心附近":
                    return {"status": "ok", "minutes": 23, "source": "测试地图驾车路线"}
                if tool == "ground_route" and args["destination"] == "会议中心":
                    return {"status": "ok", "minutes": 41, "source": "测试地图驾车路线"}
                return {"status": "unavailable", "message": "暂缺数据"}

        self.assertFalse(trip.missing(now().date()))
        no_anchor = trip.model_copy(update={"venue": None, "hotel_area": "上海市"})
        self.assertTrue(any("住宿希望靠近哪里" in item for item in no_anchor.missing(now().date())))
        self.assertFalse(no_anchor.model_copy(update={"hotel_area_flexible": True}).missing(now().date()))
        with tempfile.TemporaryDirectory() as temporary:
            workflow = Workflow(Store(Path(temporary), "local", "default"), Sources(), False)
            run_id = workflow.create(trip)
            output = await workflow.run(run_id)
            self.assertEqual(next(args for tool, args in calls if tool == "search_hotels")["venue"], "虹桥商务区")
            option = output["options"][0]
            self.assertEqual(option["outbound"]["onward_points"], ["上海虹桥站", "会议中心"])
            self.assertEqual(option["outbound"]["onward"]["minutes"], 41)
            self.assertEqual(option["station_to_hotel"]["minutes"], 23)
            self.assertIn("到站后直达 上海虹桥站", render_plan(output))

            for option in output["options"]:
                option["station_to_hotel"] = None
            self.assertIn("暂无可核实的路线和用时", render_plan(output))

    async def test_confirm_is_idempotent_and_partial_inventory_preserves_rail(self):
        day = now().date() + timedelta(days=2)
        trip = Trip(origin="杭州", destination="上海", departure_date=day, round_trip=False,
                    origin_address="起点", venue="会议中心", transport="any", lodging=False)

        class Sources:
            async def call(self, tool, **args):
                if tool == "search_rail":
                    return demo_offers(args["origin"], args["destination"],
                                       type(day).fromisoformat(args["day"]), args["travelers"])
                return {"status": "unavailable", "message": "暂缺数据"}

        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary), "local", "default")
            workflow = Workflow(store, Sources(), False)
            run_id = workflow.create(trip)
            result = await workflow.run(run_id)
            self.assertEqual(result["status"], "partial")
            self.assertTrue(result["options"])
            self.assertIn("接驳含估算，时间需核实", result["options"][0]["issues"])
            self.assertIn("上海天气暂不可用", render_plan(result))
            result["trip"].update(organization="模板单位", policy_url="https://example.invalid/old")
            write_json(store.run_dir(run_id) / "output.json", result)
            first = workflow.confirm(run_id, 1)
            self.assertNotIn("policy_url", first["trip"])
            self.assertEqual(workflow.confirm(run_id, 1), first)
            self.assertEqual(len(store.trip_history()), 1)
            self.assertEqual(read_json(store.run_dir(run_id) / "run.json")["status"], "partial")

    async def test_preference_deduplication_and_replacement(self):
        class OfflineModel:
            async def respond(self, messages, **kwargs):
                raise ModelError("测试关键词回退")

        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary), "local", "default")
            store.save_preference("酒店品牌", "汉庭", "replace")
            store.save_preference("酒店品牌", "如家", "append")
            self.assertEqual(store.save_preference("酒店品牌", "如家", "append"), ["汉庭", "如家"])
            self.assertIn("酒店品牌", (store.memory / "MEMORY.md").read_text(encoding="utf-8"))
            self.assertEqual(store.save_preference("酒店品牌", "全季", "replace"), ["全季"])
            recalled = await MemoryStore(store).recall(OfflineModel(), [{"role": "user", "content": "全季"}])
            self.assertEqual([(item["name"], item["body"]) for item in recalled], [("酒店品牌", "全季")])
