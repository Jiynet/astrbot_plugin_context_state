from __future__ import annotations

import copy
import functools
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import pytest_asyncio

from astrbot.api.agents import TextPart
from astrbot.core.agent.hooks import BaseAgentRunHooks
from astrbot.core.agent.message import Message, dump_messages
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.astr_agent_runtime.runner import AgentRunner
from astrbot.core.message.components import Plain
from astrbot.core.pipeline.context_utils import call_event_hook, call_handler
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.platform_metadata import PlatformMetadata
from astrbot.core.provider.entities import LLMResponse, ProviderRequest
from astrbot.core.star.star import star_map
from astrbot.core.star.star_handler import (
    EventType,
    star_handlers_registry,
)
from data.plugins.astrbot_plugin_context_state.adapters.astrbot.identity import (
    COMMAND_HANDLED_EXTRA_KEY,
    resolve_event_identity,
)
from data.plugins.astrbot_plugin_context_state.main import ContextStatePlugin


class MutableClock:
    def __init__(self, current: datetime) -> None:
        self.current = current

    def now(self) -> datetime:
        return self.current


class FakeProvider:
    provider_config = {
        "id": "context-state-test",
        "modalities": ["text", "tool_use"],
        "max_context_tokens": 4096,
    }

    def __init__(self) -> None:
        self.calls = []

    def get_model(self) -> str:
        return "context-state-model"

    async def text_chat(self, **kwargs):
        self.calls.append(
            {
                "contexts": copy.deepcopy(kwargs["contexts"]),
                "func_tool": kwargs["func_tool"],
                "extra_user_content_parts": kwargs["extra_user_content_parts"],
                "model": kwargs["model"],
                "session_id": kwargs["session_id"],
            }
        )
        return LLMResponse(
            role="assistant",
            completion_text="好的，我已了解你的状态。",
        )

    async def text_chat_stream(self, **kwargs):
        response = await self.text_chat(**kwargs)
        yield response


def make_event(
    text: str = "我睡了",
    *,
    message_id: str = "message-1",
    platform_id: str = "lark-primary",
    sender_id: str = "user-1",
    self_id: str = "bot-1",
    private: bool = True,
) -> AstrMessageEvent:
    message = AstrBotMessage()
    message.type = MessageType.FRIEND_MESSAGE if private else MessageType.GROUP_MESSAGE
    message.self_id = self_id
    message.session_id = "session-1"
    message.message_id = message_id
    message.sender = MessageMember(user_id=sender_id, nickname="Test User")
    message.group_id = "" if private else "group-1"
    message.message = [Plain(text=text)]
    message.message_str = text

    event = AstrMessageEvent(
        text,
        message,
        PlatformMetadata(
            id=platform_id,
            name="lark",
            description="Phase 3 test platform",
        ),
        "session-1",
    )
    event.is_at_or_wake_command = private
    return event


@pytest_asyncio.fixture
async def adapter_plugin(tmp_path):
    module_name = ContextStatePlugin.__module__
    original_metadata = star_map[module_name]
    metadata = copy.copy(original_metadata)
    metadata.name = "astrbot_plugin_context_state"
    metadata.author = "Jiynet"
    metadata.module_path = module_name
    metadata.activated = True
    star_map[module_name] = metadata

    original_handlers = list(star_handlers_registry)
    related_handlers = [
        handler
        for handler in original_handlers
        if handler.handler_module_path == module_name
    ]
    config = {
        "enabled": True,
        "max_context_chars": 1200,
        "timezone": "Asia/Shanghai",
        "agent": {"runtime": "astrbot"},
    }
    context = MagicMock()
    context.get_config.return_value = config
    clock = MutableClock(datetime(2026, 12, 21, 15, 30, tzinfo=UTC))
    db_path = tmp_path / "context_state.sqlite3"
    plugin = ContextStatePlugin(
        context,
        config=config,
        database_path=db_path,
        clock=clock,
    )
    metadata.star_cls = plugin
    await plugin.initialize()

    star_handlers_registry.clear()
    for original in related_handlers:
        handler = copy.copy(original)
        raw_handler = (
            original.handler.func
            if isinstance(original.handler, functools.partial)
            else original.handler
        )
        handler.handler = functools.partial(raw_handler, plugin)
        star_handlers_registry.append(handler)

    try:
        yield SimpleNamespace(
            plugin=plugin,
            context=context,
            config=config,
            clock=clock,
            db_path=db_path,
            module_name=module_name,
        )
    finally:
        await plugin.terminate()
        star_handlers_registry.clear()
        for handler in original_handlers:
            star_handlers_registry.append(handler)
        star_map[module_name] = original_metadata


def get_registered_handler(name: str):
    return next(
        handler for handler in star_handlers_registry if handler.handler_name == name
    )


def test_event_idempotency_key_includes_encoded_bot_account():
    first = resolve_event_identity(
        make_event(
            "我睡了",
            message_id="message:shared",
            self_id="bot:one",
        )
    )
    second = resolve_event_identity(
        make_event(
            "我睡了",
            message_id="message:shared",
            self_id="bot:two",
        )
    )
    fallback = resolve_event_identity(
        make_event(
            "我睡了",
            message_id="message:shared",
            self_id="",
        )
    )

    assert first is not None
    assert second is not None
    assert fallback is not None
    assert first.subject_id == second.subject_id
    assert first.bot_id == "bot:one"
    assert first.idempotency_key == "lark-primary:bot%3Aone:message%3Ashared"
    assert second.idempotency_key == "lark-primary:bot%3Atwo:message%3Ashared"
    assert fallback.idempotency_key == "lark-primary:message%3Ashared"
    assert first.idempotency_key != second.idempotency_key


def matching_message_handlers(event: AstrMessageEvent, config: dict):
    module_name = ContextStatePlugin.__module__
    return [
        handler
        for handler in star_handlers_registry.get_handlers_by_event_type(
            EventType.AdapterMessageEvent,
        )
        if handler.handler_module_path == module_name
        and all(
            event_filter.filter(event, config) for event_filter in handler.event_filters
        )
    ]


async def invoke_observer(
    event: AstrMessageEvent,
    config: dict | None = None,
) -> None:
    handler = get_registered_handler("observe_message")
    assert all(
        event_filter.filter(event, config or {})
        for event_filter in handler.event_filters
    )
    async for _ in call_handler(event, handler.handler):
        pass


async def invoke_message_handlers(
    event: AstrMessageEvent,
    config: dict,
):
    handlers = matching_message_handlers(event, config)
    for handler in handlers:
        async for _ in call_handler(event, handler.handler):
            pass
    return handlers


def scalar(path: Path, sql: str) -> object:
    with sqlite3.connect(path) as connection:
        row = connection.execute(sql).fetchone()
    return row[0] if row else None


@pytest.mark.asyncio
async def test_private_message_observes_injects_and_preserves_model_request(
    adapter_plugin,
):
    event = make_event("我睡了", message_id="message-1")
    await invoke_observer(event, adapter_plugin.config)
    await invoke_observer(event, adapter_plugin.config)

    assert scalar(adapter_plugin.db_path, "SELECT COUNT(*) FROM observations") == 1
    assert scalar(adapter_plugin.db_path, "SELECT COUNT(*) FROM state_facts") == 1
    assert scalar(adapter_plugin.db_path, "SELECT COUNT(*) FROM state_audits") == 1

    existing_context = TextPart(
        text="<other_plugin_context>\nkeep this content\n</other_plugin_context>"
    )
    original_contexts = [
        {"role": "user", "content": "Earlier question"},
        {"role": "assistant", "content": "Earlier answer"},
    ]
    tools = object()
    request = ProviderRequest(
        prompt=event.message_str,
        session_id=event.unified_msg_origin,
        contexts=copy.deepcopy(original_contexts),
        system_prompt="Stable system prompt",
        func_tool=tools,
        model="demo-model",
        extra_user_content_parts=[existing_context],
    )

    stopped = await call_event_hook(
        event,
        EventType.OnLLMRequestEvent,
        request,
    )

    assert stopped is False
    assert request.prompt == "我睡了"
    assert request.system_prompt == "Stable system prompt"
    assert request.contexts == original_contexts
    assert request.func_tool is tools
    assert request.model == "demo-model"
    assert request.extra_user_content_parts[0] is existing_context
    assert len(request.extra_user_content_parts) == 2

    injected = request.extra_user_content_parts[1]
    assert isinstance(injected, TextPart)
    assert injected._no_save is True
    assert "[Temporal Context]" in injected.text
    assert "Observed State:" in injected.text
    assert "State: sleeping" in injected.text
    assert "Basis: explicit_user_fact" in injected.text
    assert "Expiration basis: default_ttl" in injected.text
    assert "Wake-up time: unknown" in injected.text
    assert "Timezone: Asia/Shanghai" in injected.text
    assert "我睡了" not in injected.text

    await call_event_hook(event, EventType.OnLLMRequestEvent, request)
    assert len(request.extra_user_content_parts) == 2
    telemetry = adapter_plugin.plugin._telemetry
    assert telemetry is not None
    assert telemetry.counters["observation.accepted"] == 1
    assert telemetry.counters["observation.duplicate"] == 1
    assert telemetry.counters["context.injected"] == 1
    assert telemetry.counters["context.skipped"] >= 1

    assembled = await request.assemble_context()
    assert [part["text"] for part in assembled["content"]] == [
        "我睡了",
        existing_context.text,
        injected.text,
    ]

    provider = FakeProvider()
    runner = AgentRunner()
    await runner.reset(
        provider=provider,
        request=request,
        run_context=ContextWrapper(
            context=SimpleNamespace(
                event=event,
                send_to_user=True,
                _output_turn=None,
            )
        ),
        tool_executor=MagicMock(),
        agent_hooks=BaseAgentRunHooks(),
        streaming=False,
    )
    runner._message_parts = []
    runner._message_indices = {}
    responses = [
        response async for response in runner._iter_llm_responses_with_fallback()
    ]

    assert len(provider.calls) == 1
    assert responses[-1].completion_text == "好的，我已了解你的状态。"
    assert (
        provider.calls[0]["extra_user_content_parts"]
        == request.extra_user_content_parts
    )
    provider_contexts = provider.calls[0]["contexts"]
    assert provider_contexts[0] == {
        "role": "system",
        "content": "Stable system prompt",
    }
    assert provider_contexts[1]["content"] == "Earlier question"
    assert provider_contexts[2]["content"] == "Earlier answer"
    provider_parts = provider_contexts[3]["content"]
    assert [part["text"] for part in provider_parts] == [
        part["text"] for part in assembled["content"]
    ]

    restored_history = dump_messages([Message.model_validate(assembled)])
    assert restored_history == [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "我睡了"},
                {"type": "text", "text": existing_context.text},
            ],
        }
    ]


@pytest.mark.asyncio
async def test_scope_identity_runtime_and_unrelated_message_guards(adapter_plugin):
    group_event = make_event("我睡了", message_id="group-1", private=False)
    await adapter_plugin.plugin.observe_message(group_event)
    assert scalar(adapter_plugin.db_path, "SELECT COUNT(*) FROM observations") == 0

    wakeup_event = make_event("我醒了", message_id="wakeup-1")
    wakeup_event.event_kind = "agent_wakeup"
    await adapter_plugin.plugin.observe_message(wakeup_event)
    wakeup_request = ProviderRequest(prompt=wakeup_event.message_str)
    await adapter_plugin.plugin.inject_context(wakeup_event, wakeup_request)
    assert wakeup_request.extra_user_content_parts == []
    assert scalar(adapter_plugin.db_path, "SELECT COUNT(*) FROM observations") == 0

    first_user = make_event("我睡了", message_id="user-1-sleep")
    await invoke_observer(first_user, adapter_plugin.config)
    second_user = make_event(
        "我现在是什么状态",
        message_id="user-2-status",
        sender_id="user-2",
    )
    second_request = ProviderRequest(prompt=second_user.message_str)
    await adapter_plugin.plugin.inject_context(second_user, second_request)
    assert len(second_request.extra_user_content_parts) == 1
    assert "State Status:" in second_request.extra_user_content_parts[0].text
    assert "State: unknown" in second_request.extra_user_content_parts[0].text
    assert "sleeping" not in second_request.extra_user_content_parts[0].text

    unrelated = make_event("你好", message_id="unrelated")
    unrelated_request = ProviderRequest(prompt=unrelated.message_str)
    await adapter_plugin.plugin.inject_context(unrelated, unrelated_request)
    assert unrelated_request.extra_user_content_parts == []

    adapter_plugin.config["agent"]["runtime"] = "dify"
    third_party_event = make_event("现在方便聊天吗", message_id="dify-1")
    third_party_request = ProviderRequest(prompt=third_party_event.message_str)
    await adapter_plugin.plugin.inject_context(third_party_event, third_party_request)
    assert third_party_request.extra_user_content_parts == []
    assert scalar(adapter_plugin.db_path, "SELECT COUNT(*) FROM observations") == 1


@pytest.mark.asyncio
async def test_status_command_is_priority_ordered_read_only_and_skips_observer(
    adapter_plugin,
):
    status_event = make_event("状态", message_id="status-1")
    handlers = await invoke_message_handlers(status_event, adapter_plugin.config)
    assert [handler.handler_name for handler in handlers][:2] == [
        "status_command",
        "observe_message",
    ]
    assert status_event.get_extra(COMMAND_HANDLED_EXTRA_KEY) is True
    result = status_event.get_result()
    assert result is not None
    assert "当前状态：unknown" in result.get_plain_text()
    assert scalar(adapter_plugin.db_path, "SELECT COUNT(*) FROM observations") == 0

    state_event = make_event("我睡了", message_id="sleep-1")
    await invoke_observer(state_event, adapter_plugin.config)
    status_event_two = make_event("状态", message_id="status-2")
    await invoke_message_handlers(status_event_two, adapter_plugin.config)
    result_two = status_event_two.get_result()
    assert result_two is not None
    text = result_two.get_plain_text()
    assert "当前状态：sleeping" in text
    assert "依据：用户明确表达" in text
    assert "时区：Asia/Shanghai" in text
    assert "有效期至：" in text
    assert scalar(adapter_plugin.db_path, "SELECT COUNT(*) FROM observations") == 1


@pytest.mark.asyncio
async def test_processor_and_renderer_failures_degrade_without_blocking_chat(
    adapter_plugin,
):
    adapter_plugin.config["timezone"] = "Not/AZone"
    event = make_event("我睡了", message_id="invalid-timezone")
    await adapter_plugin.plugin.observe_message(event)
    assert scalar(adapter_plugin.db_path, "SELECT COUNT(*) FROM observations") == 1
    assert (
        scalar(
            adapter_plugin.db_path,
            "SELECT processing_status FROM observations",
        )
        == "pending"
    )
    assert scalar(adapter_plugin.db_path, "SELECT COUNT(*) FROM state_facts") == 0

    request = ProviderRequest(prompt="现在方便聊天吗")
    await adapter_plugin.plugin.inject_context(
        make_event("现在方便聊天吗", message_id="invalid-timezone-request"),
        request,
    )
    assert request.extra_user_content_parts == []

    adapter_plugin.config["timezone"] = "Asia/Shanghai"
    second_event = make_event("我醒了", message_id="valid-after-failure")
    await invoke_observer(second_event, adapter_plugin.config)
    provider = adapter_plugin.plugin._context_provider
    assert provider is not None
    with patch.object(
        provider._renderer,
        "render",
        side_effect=RuntimeError("renderer failed"),
    ):
        request_two = ProviderRequest(prompt="现在方便聊天吗")
        await adapter_plugin.plugin.inject_context(second_event, request_two)
    assert request_two.extra_user_content_parts == []

    with patch.object(
        provider._policy,
        "decide",
        side_effect=RuntimeError("policy failed"),
    ):
        request_three = ProviderRequest(prompt="现在方便聊天吗")
        await adapter_plugin.plugin.inject_context(second_event, request_three)
    assert request_three.extra_user_content_parts == []

    engine = adapter_plugin.plugin._engine
    assert engine is not None
    await engine.close()
    request_four = ProviderRequest(prompt="现在方便聊天吗")
    await adapter_plugin.plugin.inject_context(second_event, request_four)
    assert request_four.extra_user_content_parts == []


@pytest.mark.asyncio
async def test_restart_preserves_state_and_resumes_injection(adapter_plugin):
    event = make_event("我睡了", message_id="restart-sleep")
    await invoke_observer(event, adapter_plugin.config)
    await adapter_plugin.plugin.terminate()

    restarted = ContextStatePlugin(
        adapter_plugin.context,
        config=adapter_plugin.config,
        database_path=adapter_plugin.db_path,
        clock=adapter_plugin.clock,
    )
    await restarted.initialize()
    try:
        request = ProviderRequest(prompt="现在方便聊天吗")
        await restarted.inject_context(
            make_event("现在方便聊天吗", message_id="after-restart"),
            request,
        )
        assert len(request.extra_user_content_parts) == 1
        assert (
            "State: sleeping"
            in request.extra_user_content_parts[0].text
        )
    finally:
        await restarted.terminate()


@pytest.mark.asyncio
async def test_initialization_failure_disables_plugin_without_raising(tmp_path):
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("content", encoding="utf-8")
    config = {
        "enabled": True,
        "max_context_chars": 1200,
        "timezone": "UTC",
        "agent": {"runtime": "astrbot"},
    }
    context = MagicMock()
    context.get_config.return_value = config
    plugin = ContextStatePlugin(
        context,
        config=config,
        database_path=blocker / "state.sqlite3",
    )
    await plugin.initialize()

    event = make_event("我睡了", message_id="failed-init")
    await plugin.observe_message(event)
    request = ProviderRequest(prompt="现在方便聊天吗")
    await plugin.inject_context(make_event("现在方便聊天吗"), request)
    assert request.extra_user_content_parts == []
    await plugin.terminate()


@pytest.mark.asyncio
async def test_disabled_config_avoids_storage_and_reports_unavailable(tmp_path):
    db_path = tmp_path / "disabled.sqlite3"
    config = {
        "enabled": False,
        "max_context_chars": 1200,
        "timezone": "UTC",
        "agent": {"runtime": "astrbot"},
    }
    context = MagicMock()
    context.get_config.return_value = config
    plugin = ContextStatePlugin(
        context,
        config=config,
        database_path=db_path,
    )
    await plugin.initialize()

    event = make_event("状态", message_id="disabled-status")
    results = [result async for result in plugin.status_command(event)]
    request = ProviderRequest(prompt="现在方便聊天吗")
    await plugin.observe_message(make_event("我睡了", message_id="disabled-observe"))
    await plugin.inject_context(
        make_event("现在方便聊天吗", message_id="disabled-inject"),
        request,
    )

    assert plugin._engine is None
    assert db_path.exists() is False
    assert request.extra_user_content_parts == []
    assert len(results) == 1
    assert "未启用" in results[0].get_plain_text()
    await plugin.terminate()


@pytest.mark.asyncio
async def test_baseline_proposal_confirm_reject_commands(adapter_plugin):
    proposal = make_event("以后改成 9 点上班", message_id="baseline-1")
    await invoke_observer(proposal, adapter_plugin.config)

    status_event = make_event("状态", message_id="status-before-confirm")
    await invoke_message_handlers(status_event, adapter_plugin.config)
    before_text = status_event.get_result().get_plain_text()
    assert "待确认长期作息" in before_text
    assert "周一至周五 09:00-18:00" in before_text
    assert "/状态 确认" in before_text

    confirm_event = make_event("状态 确认", message_id="confirm-1")
    await invoke_message_handlers(confirm_event, adapter_plugin.config)
    confirm_text = confirm_event.get_result().get_plain_text()
    assert "已确认长期作息第 1 版" in confirm_text

    adapter_plugin.clock.current = datetime(2026, 12, 22, 2, 0, tzinfo=UTC)
    status_after = make_event("状态", message_id="status-after-confirm")
    await invoke_message_handlers(status_after, adapter_plugin.config)
    after_text = status_after.get_result().get_plain_text()
    assert "预期状态：scheduled_work" in after_text
    assert "work=scheduled" in after_text
    assert "长期基线推导" in after_text
    assert "不确定性：" in after_text

    second_proposal = make_event("以后改成 10 点上班", message_id="baseline-2")
    await invoke_observer(second_proposal, adapter_plugin.config)
    reject_event = make_event("状态 拒绝", message_id="reject-1")
    await invoke_message_handlers(reject_event, adapter_plugin.config)
    assert "已拒绝" in reject_event.get_result().get_plain_text()
    assert (
        scalar(adapter_plugin.db_path, "SELECT COUNT(*) FROM state_baselines")
        == 1
    )


@pytest.mark.asyncio
async def test_correction_history_revoke_and_timezone_commands(adapter_plugin):
    sleep_event = make_event("我睡了", message_id="sleep-correction-1")
    await invoke_observer(sleep_event, adapter_plugin.config)

    correction_event = make_event("状态 修正 清醒", message_id="correct-1")
    await invoke_message_handlers(correction_event, adapter_plugin.config)
    assert "已应用状态修正" in correction_event.get_result().get_plain_text()

    status_event = make_event("状态", message_id="status-corrected")
    await invoke_message_handlers(status_event, adapter_plugin.config)
    corrected_text = status_event.get_result().get_plain_text()
    assert "当前状态：awake" in corrected_text
    assert "依据：用户主动修正" in corrected_text

    history_event = make_event("状态 历史", message_id="history-1")
    await invoke_message_handlers(history_event, adapter_plugin.config)
    history_text = history_event.get_result().get_plain_text()
    assert "最近状态历史" in history_text
    assert "修正状态事实" in history_text

    timezone_event = make_event("状态 时区 Asia/Tokyo", message_id="timezone-1")
    await invoke_message_handlers(timezone_event, adapter_plugin.config)
    assert "已保存时区：Asia/Tokyo" in timezone_event.get_result().get_plain_text()
    timezone_status = make_event("状态", message_id="status-timezone")
    await invoke_message_handlers(timezone_status, adapter_plugin.config)
    assert "时区：Asia/Tokyo" in timezone_status.get_result().get_plain_text()

    revoke_event = make_event("状态 修正 撤销", message_id="revoke-1")
    await invoke_message_handlers(revoke_event, adapter_plugin.config)
    assert "已应用状态修正" in revoke_event.get_result().get_plain_text()
    revoked_status = make_event("状态", message_id="status-revoked")
    await invoke_message_handlers(revoked_status, adapter_plugin.config)
    assert "当前状态：unknown" in revoked_status.get_result().get_plain_text()
    assert scalar(adapter_plugin.db_path, "SELECT COUNT(*) FROM observations") == 1


def test_config_schema_contains_only_phase3_configuration():
    schema_path = Path(__file__).resolve().parents[1] / "config.schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))

    assert set(schema) == {"enabled", "max_context_chars"}
    assert schema["enabled"]["type"] == "bool"
    assert schema["enabled"]["default"] is True
    assert schema["max_context_chars"]["type"] == "int"
    assert schema["max_context_chars"]["default"] == 1200
