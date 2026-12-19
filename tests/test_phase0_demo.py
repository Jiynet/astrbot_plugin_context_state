from __future__ import annotations

import copy
import functools
import sqlite3
from types import SimpleNamespace
from unittest.mock import MagicMock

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
from data.plugins.astrbot_plugin_context_state.main import ContextStatePlugin


class FakeDemoProvider:
    provider_config = {
        "id": "phase0-demo",
        "modalities": ["text", "tool_use"],
        "max_context_tokens": 4096,
    }

    def __init__(self) -> None:
        self.calls = []

    def get_model(self) -> str:
        return "phase0-demo-model"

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
            completion_text="好的，已了解你的当前状态。",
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
    private: bool = True,
) -> AstrMessageEvent:
    message = AstrBotMessage()
    message.type = MessageType.FRIEND_MESSAGE if private else MessageType.GROUP_MESSAGE
    message.self_id = "bot-1"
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
            description="Phase 0 demo platform",
        ),
        "session-1",
    )
    event.is_at_or_wake_command = private
    return event


@pytest_asyncio.fixture
async def demo_plugin(tmp_path):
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
    config = {"agent": {"runtime": "astrbot"}}
    context = MagicMock()
    context.get_config.return_value = config
    db_path = tmp_path / "phase0_demo.sqlite3"
    plugin = ContextStatePlugin(context, database_path=db_path)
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
            db_path=db_path,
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


async def invoke_observer(event: AstrMessageEvent) -> None:
    handler = get_registered_handler("observe_demo_message")
    assert all(event_filter.filter(event, {}) for event_filter in handler.event_filters)
    async for _ in call_handler(event, handler.handler):
        pass


async def read_observations(db_path):
    with sqlite3.connect(db_path) as db:
        return db.execute(
            """
            SELECT subject_id, message_id, state
            FROM demo_observations
            ORDER BY id
            """
        ).fetchall()


@pytest.mark.asyncio
async def test_phase0_demo_persists_injects_and_preserves_model_reply(demo_plugin):
    event = make_event("我睡了", message_id="message-1")
    await invoke_observer(event)
    await invoke_observer(event)

    assert await read_observations(demo_plugin.db_path) == [
        ("lark-primary:user-1", "message-1", "sleeping")
    ]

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
    assert injected.text.startswith("<context_state_demo>")
    assert "Explicit user state: sleeping" in injected.text
    assert injected.text.endswith("</context_state_demo>")

    assembled = await request.assemble_context()
    assert [part["text"] for part in assembled["content"]] == [
        "我睡了",
        existing_context.text,
        injected.text,
    ]
    assert assembled["content"][2]["_no_save"] is True

    provider = FakeDemoProvider()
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
    response = responses[-1]
    assert response.role == "assistant"
    assert response.completion_text == "好的，已了解你的当前状态。"

    provider_call = provider.calls[0]
    assert provider_call["func_tool"] is tools
    assert provider_call["extra_user_content_parts"] == request.extra_user_content_parts
    assert provider_call["model"] == "demo-model"
    assert provider_call["session_id"] == event.unified_msg_origin
    assert provider_call["contexts"][0] == {
        "role": "system",
        "content": "Stable system prompt",
    }
    assert provider_call["contexts"][1]["content"] == "Earlier question"
    assert provider_call["contexts"][2]["content"] == "Earlier answer"
    provider_parts = provider_call["contexts"][3]["content"]
    assert [part["text"] for part in provider_parts] == [
        part["text"] for part in assembled["content"]
    ]
    assert all("_no_save" not in part for part in provider_parts)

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
async def test_phase0_demo_enforces_scope_runtime_and_persistence(demo_plugin):
    group_event = make_event("我睡了", message_id="group-message", private=False)
    observer = get_registered_handler("observe_demo_message")
    assert not observer.event_filters[0].filter(group_event, {})
    await demo_plugin.plugin.observe_demo_message(group_event)
    assert await read_observations(demo_plugin.db_path) == []

    event = make_event("我睡了", message_id="first")
    await invoke_observer(event)
    await demo_plugin.plugin.terminate()

    restarted = ContextStatePlugin(
        demo_plugin.context,
        database_path=demo_plugin.db_path,
    )
    await restarted.initialize()
    try:
        assert await restarted._latest_state("lark-primary:user-1") == "sleeping"
        wake_event = make_event("现在方便吗", message_id="next", sender_id="user-1")
        request = ProviderRequest(prompt=wake_event.message_str)
        await restarted.inject_demo_context(wake_event, request)
        assert len(request.extra_user_content_parts) == 1

        other_user = make_event(
            "现在方便吗",
            message_id="other-user",
            sender_id="user-2",
        )
        other_request = ProviderRequest(prompt=other_user.message_str)
        await restarted.inject_demo_context(other_user, other_request)
        assert other_request.extra_user_content_parts == []

        demo_plugin.config["agent"]["runtime"] = "dify"
        third_party_request = ProviderRequest(prompt=wake_event.message_str)
        await restarted.inject_demo_context(wake_event, third_party_request)
        assert third_party_request.extra_user_content_parts == []

        demo_plugin.config["agent"]["runtime"] = "astrbot"
        wakeup_event = make_event(
            "我醒了",
            message_id="wakeup",
            sender_id="user-1",
        )
        wakeup_event.event_kind = "agent_wakeup"
        await restarted.observe_demo_message(wakeup_event)
        wakeup_request = ProviderRequest(prompt=wakeup_event.message_str)
        await restarted.inject_demo_context(wakeup_event, wakeup_request)
        assert wakeup_request.extra_user_content_parts == []
        assert await read_observations(demo_plugin.db_path) == [
            ("lark-primary:user-1", "first", "sleeping")
        ]

        awake_event = make_event("我醒了", message_id="second")
        await restarted.observe_demo_message(awake_event)
        await restarted.terminate()

        final_plugin = ContextStatePlugin(
            demo_plugin.context,
            database_path=demo_plugin.db_path,
        )
        await final_plugin.initialize()
        try:
            assert await final_plugin._latest_state("lark-primary:user-1") == "awake"
            assert await read_observations(demo_plugin.db_path) == [
                ("lark-primary:user-1", "first", "sleeping"),
                ("lark-primary:user-1", "second", "awake"),
            ]
        finally:
            await final_plugin.terminate()
    finally:
        if restarted._db is not None:
            await restarted.terminate()
