from __future__ import annotations

import argparse
import ast
import asyncio
import contextlib
import importlib
import os
import subprocess
import json
import logging
import sys
import tomllib
import types
import typing
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from types import SimpleNamespace


def package(name: str, path: Path) -> types.ModuleType:
    module = types.ModuleType(name)
    module.__path__ = [str(path)]
    sys.modules[name] = module
    return module


def source_nodes(path: Path):
    return ast.parse(path.read_text(encoding="utf-8")).body


def execute(nodes, path, namespace):
    tree = ast.fix_missing_locations(ast.Module(body=nodes, type_ignores=[]))
    exec(compile(tree, str(path), "exec"), namespace)


async def check_commands(host: Path, version: str, plugin_id: str, meta, command) -> str:
    runtime = host / "src/plugin_runtime"
    source = host
    if not (source / "src/chat/message_receive/message.py").is_file():
        source = host.parent / f"pa-host-{version}"
        assert tomllib.loads((source / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"] == version
    message_path = source / "src/chat/message_receive/message.py"
    web_path = source / "src/webui/routers/plugin/webui_extensions.py"
    web = web_path.read_text(encoding="utf-8")
    assert "timeout_ms=10000" in web and "timeout=11" in web
    assert "MAX_FRAME_SIZE = 32 * 1024 * 1024" in (runtime / "transport/base.py").read_text(encoding="utf-8")
    package("src.plugin_runtime.host", runtime / "host")
    tooling = types.ModuleType("src.core.tooling")
    tooling.normalize_tool_description = MagicMock()
    sys.modules[tooling.__name__] = tooling
    reply = types.ModuleType("src.plugin_runtime.host.reply_extension_schema")
    reply.validate_parameter_schema = MagicMock()
    sys.modules[reply.__name__] = reply
    registry = importlib.import_module("src.plugin_runtime.host.component_registry").ComponentRegistry()
    assert registry.register_component(command.name, command.component_type, plugin_id, dict(command.metadata))
    supervisor = SimpleNamespace(component_registry=registry, invoke_plugin=AsyncMock(
        return_value=SimpleNamespace(payload={"success": True, "result": (True, "", 2)})))
    manager = SimpleNamespace(supervisors=[supervisor])
    timeout = importlib.import_module("src.plugin_runtime.host.component_timeout")
    namespace = {
        **vars(typing), "AtComponent": type("AtComponent", (SimpleNamespace,), {}),
        "TextComponent": type("TextComponent", (SimpleNamespace,), {}),
        "CommandInfo": SimpleNamespace, "CommandExecutor": typing.Callable,
        "resolve_component_rpc_timeout_ms": timeout.resolve_component_rpc_timeout_ms,
        "can_use_plugin": lambda *args, **kwargs: True, "is_local_operator": lambda *args: False,
        "PluginMessageUtils": SimpleNamespace(_session_message_to_dict=lambda message, **kwargs: {
            "session_id": message.session_id, "processed_plain_text": message.processed_plain_text,
        }),
    }
    command_text = next(node for node in source_nodes(message_path) if isinstance(node, ast.FunctionDef)
                        and node.name == "get_command_text")
    execute([command_text], message_path, namespace)
    query_path = runtime / "component_query.py"
    query_class = next(node for node in source_nodes(query_path) if isinstance(node, ast.ClassDef)
                       and node.name == "ComponentQueryService")
    methods = {"_iter_supervisors", "_build_command_info", "_build_command_executor", "find_command_by_text"}
    query_class.body = [node for node in query_class.body if isinstance(node, ast.FunctionDef) and node.name in methods]
    execute([query_class], query_path, namespace)
    query = namespace["ComponentQueryService"]()
    query._get_runtime_manager = lambda: manager
    assert command.metadata["aliases"] == []
    for text in ("奶龙", "奶龙状态", "奶龙 好可爱", "奶蛙 表情包", "随机表情 真多", "奶龙状态 怎么样",
                 "/奶蛙状态 开心", "/奶龙 开心\n继续", "/奶蛙 开心\u2028继续"):
        assert registry.find_command_by_text(text) is None, text
    at = namespace["AtComponent"](target_user_id="bot", target_user_cardname="机器人", target_user_nickname="")
    info = SimpleNamespace(user_info=SimpleNamespace(user_id="123"), group_info=SimpleNamespace(group_id="456"),
                           additional_config={})
    module = sys.modules[meta.module_name]
    for alias in ("奶龙", "奶蛙", "随机表情", "奶龙状态", "奶蛙状态"):
        status = alias.endswith("状态")
        keyword = None if status else "开心"
        body = alias if status else alias + " 开心"
        expected = {"prefix": "/", "status": alias if status else None,
                    "alias": None if status else alias, "keyword": keyword}
        for prefix in ("/", "@机器人 /", "@机器人 ", "@机器人 @机器人 "):
            mentions = [at] * prefix.count("@")
            payload = {"processed_plain_text": prefix + body, "account_id": "bot",
                       "raw_message": [{"type": "at", "data": vars(part)} for part in mentions]}
            result = await meta.instance.nailong_at_command(message=payload, hook_name="chat.receive.after_process")
            assert result["action"] == "continue"
            if mentions:
                payload = result["modified_kwargs"]["message"]
            else:
                assert "modified_kwargs" not in result
            assert payload["processed_plain_text"] == "/" + body
            message = SimpleNamespace(processed_plain_text=payload["processed_plain_text"],
                                      raw_message=SimpleNamespace(components=mentions), session_id="chat",
                                      account_id="bot", platform="qq", message_info=info)
            text = namespace["get_command_text"](message)
            assert text == "/" + body
            assert registry.find_command_by_text(text)[1] == expected
            executor, groups, command_info = query.find_command_by_text(text)
            assert command_info.name == "nailong" and groups == expected
            await executor(message=message, matched_groups=groups)
            call = supervisor.invoke_plugin.await_args.kwargs
            assert call["method"] == "plugin.invoke_command" and call["component_name"] == "nailong"
            args = call["args"]
            assert args["text"] == text and args["matched_groups"] == expected
            assert (args["stream_id"], args["group_id"], args["user_id"]) == ("chat", "456", "123")
            match = module._command_match(meta.instance.config.trigger, args["matched_groups"], args)
            assert match.groupdict() == expected
    message.processed_plain_text = "@机器人 /奶龙"
    message.raw_message.components = [at]
    assert namespace["get_command_text"](message) == "/奶龙"
    at.target_user_id = "other"
    assert registry.find_command_by_text(namespace["get_command_text"](message)) is None
    return source.name


def check_local_icon(host: Path, root: Path, manifest: dict) -> None:
    path = host / "src/webui/routers/plugin/icon_routes.py"
    constants = {"_LOCAL_ICON_SUFFIXES", "_MAX_ICON_BYTES"}
    functions = {"_get_local_icon_path", "_validate_local_icon_path"}
    nodes = [node for node in source_nodes(path) if (
        isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id in constants for target in node.targets)
    ) or (isinstance(node, ast.FunctionDef) and node.name in functions)]
    namespace = {**vars(typing), "Path": Path, "HTTPException": lambda **kwargs: ValueError(kwargs["detail"])}
    execute(nodes, path, namespace)
    relative = namespace["_get_local_icon_path"](manifest)
    assert relative == "assets/icon.png"
    namespace["_validate_local_icon_path"](relative)
    icon = (root / relative).resolve(strict=True)
    assert icon.is_relative_to(root) and icon.is_file() and icon.stat().st_size <= namespace["_MAX_ICON_BYTES"]


def check_contract(host: Path, root: Path) -> dict:
    if not __debug__:
        raise RuntimeError("契约检查不能关闭断言，请移除 -O。")
    sys.dont_write_bytecode = True
    source_version = tomllib.loads((host / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    for name in ("src", "src.common", "src.plugin_runtime", "src.plugin_runtime.runner", "src.plugin_runtime.protocol"):
        package(name, host.joinpath(*name.split(".")))
    logger = types.ModuleType("src.common.logger")
    logger.get_logger = logging.getLogger
    sys.modules[logger.__name__] = logger
    paths = types.ModuleType("src.common.paths")
    paths.get_instance_root = lambda: host
    paths.project_metadata_path = lambda *args: host / "pyproject.toml"
    paths.resolve_plugin_config_path = lambda path: Path(path) / "config.toml"
    sys.modules[paths.__name__] = paths
    diagnostic = types.ModuleType("src.common.startup_diagnostics")
    diagnostic.diagnostic_stage = lambda *args, **kwargs: contextlib.nullcontext()
    sys.modules[diagnostic.__name__] = diagnostic
    runtime = sys.modules["src.plugin_runtime"]
    runtime.detect_host_application_version = lambda *args: source_version
    runtime.ENV_LOCAL_PLUGIN_SDK_PATH = "MAIBOT_PLUGIN_SDK_PATH"
    validator_module = importlib.import_module("src.plugin_runtime.runner.manifest_validator")
    manifest = json.loads((root / "_manifest.json").read_text(encoding="utf-8"))
    sdk = importlib.import_module("maibot_sdk")
    sdk_dir = Path(os.environ["MAIBOT_PLUGIN_SDK_PATH"]).resolve()
    assert Path(sdk.__file__).resolve().is_relative_to(sdk_dir)
    sdk_version = sdk.__version__
    assert sdk_dir.name in {f"maibot-sdk-v{sdk_version}", f"nailong-sdk-{sdk_version}"}
    assert host.name.endswith(source_version), (host, source_version)
    for version in ("1.4.8", "1.4.10", "1.5.0", "1.5.1"):
        validator = validator_module.ManifestValidator(host_version=version, sdk_version=sdk_version, project_root=host)
        assert validator.validate(manifest), validator.errors
        assert not validator.errors and not validator.warnings, (validator.errors, validator.warnings)
    if source_version == "1.4.7":
        validator = validator_module.ManifestValidator(host_version=source_version, sdk_version=sdk_version, project_root=host)
        assert not validator.validate(manifest), "不应接受低于声明下限的 Host"
        assert len(validator.errors) == 1 and "1.4.8" in str(validator.errors), validator.errors
        return {"host": source_version, "sdk": sdk_version, "result": "按预期拒绝低于 1.4.8 的宿主"}
    if source_version == "1.5.1":
        check_local_icon(host, root, manifest)
    schema = importlib.import_module("src.plugin_runtime.webui_schema")
    extension = schema.load_webui_extension(str(root))
    assert extension and len(extension.pages) == 1
    loader_module = importlib.import_module("src.plugin_runtime.runner.plugin_loader")
    loader = loader_module.PluginLoader(host_version=source_version)
    parsed = validator_module.PluginManifest.model_validate(manifest)
    before = list(sys.path)
    meta = loader._load_single_plugin(parsed.id, root, parsed, root / "plugin.py")
    assert meta is not None and sys.path == before
    assert meta.instance.config_model.__module__ == f"{meta.module_name}.config"
    meta.instance.set_plugin_config({})
    components = meta.instance.get_components()
    by_name = {item["name"]: item for item in components}
    assert len(components) == len(by_name)
    assert by_name["nailong"]["type"] == "COMMAND"
    assert by_name["send_nailong_or_naiwa_meme"]["type"] == "TOOL"
    assert by_name["nailong_at_command"]["type"] == "HOOK_HANDLER"
    assert len(components) == 8
    assert set(manifest["capabilities"]) == {"send.text", "send.image", "send.emoji"}

    registry_path = host / "src/plugin_runtime/capabilities/registry.py"
    registry_source = registry_path.read_text(encoding="utf-8")
    register = next(node for node in ast.parse(registry_source).body
                    if isinstance(node, ast.FunctionDef) and node.name == "register_capability_impls")
    bindings = {name: MagicMock() for name in (
        "claim_upload", "internal_chat", "personality", "desktop_pet", "file_capability", "CapabilityImpl",
        "RuntimeCoreCapabilityMixin", "media", "market", "web", "render", "logger",
    )}
    exec(compile(ast.Module(body=[register], type_ignores=[]), str(registry_path), "exec"), bindings)
    supervisor = MagicMock()
    bindings[register.name](MagicMock(), supervisor)
    registered = {call.args[0] for call in supervisor.capability_service.register_capability.call_args_list}
    missing = set(manifest["capabilities"]) - registered
    assert not missing, missing

    envelope = importlib.import_module("src.plugin_runtime.protocol.envelope")
    buttons = importlib.import_module("src.plugin_runtime.desktop_pet_buttons")
    runner_path = host / "src/plugin_runtime/runner/runner_main.py"
    runner_tree = ast.parse(runner_path.read_text(encoding="utf-8"))
    runner_class = next(node for node in runner_tree.body if isinstance(node, ast.ClassDef) and node.name == "PluginRunner")
    selected = {"_build_plugin_registration_payload", "_get_plugin_default_config", "_get_plugin_config_schema"}
    methods = [node for node in runner_class.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in selected]
    isolated = ast.ClassDef(name="PluginRunner", bases=[], keywords=[], body=methods, decorator_list=[])
    namespace = {**vars(typing), **vars(envelope), "asyncio": asyncio, "PluginMeta": loader_module.PluginMeta,
                 "load_webui_extension": schema.load_webui_extension, "read_button_declarations": buttons.read_button_declarations,
                 "_ConfigAwarePlugin": typing.Any, "logger": logging.getLogger("contract")}
    exec(compile(ast.fix_missing_locations(ast.Module(body=[isolated], type_ignores=[])), str(runner_path), "exec"), namespace)
    runner = namespace["PluginRunner"]()
    registration = asyncio.run(runner._build_plugin_registration_payload(meta))
    assert len(registration.components) == len(components)
    assert registration.config_schema and not registration.config_error
    assert registration.default_config == meta.instance.get_default_config()
    assert set(registration.capabilities_required) == set(manifest["capabilities"])
    assert {item.name for item in registration.components} == set(by_name)
    assert registration.webui == extension
    page = registration.webui.pages[0]
    assert page.mode == "custom" and (root / page.entry).is_file()
    assert set(page.queries) == {"get_status"}
    assert set(page.actions) == {"refresh_index", "test_draw", "check_connectivity", "clear_cache"}
    for name, binding in {**page.queries, **page.actions}.items():
        assert binding.api == name
        component = by_name[name]
        assert component["type"] == "API" and component["metadata"]["public"] is False
    command = next(component for component in registration.components if component.name == "nailong")
    message_source = asyncio.run(check_commands(host, source_version, parsed.id, meta, command))
    loader.purge_plugin_modules(parsed.id, str(root))
    assert not any(name == meta.module_name or name.startswith(meta.module_name + ".") for name in sys.modules)
    assert sys.path == before
    return {"host": source_version, "sdk": sdk_version, "components": len(components), "capabilities": 3,
            "真实 Host 注册契约": "隔离加载、WebUI、权限与 Runner 注册通过",
            "运行链路": "结构化提及、正则、执行参数与插件解析通过", "消息及路由源码": message_source}


def main():
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description="使用本地 Host 与 SDK 源码检查插件契约")
    parser.add_argument("--work", type=Path, default=root.parents[1] / "work")
    parser.add_argument("--host", type=Path)
    parser.add_argument("--sdk", type=Path)
    parser.add_argument("--child", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.child:
        print(json.dumps(check_contract(args.host.resolve(), root), ensure_ascii=False), flush=True)
        return
    hosts = [args.host] if args.host else [args.work / name for name in (
        "maibot-host-v1.4.7", "maibot-host-v1.4.10", "battlenet-host-1.5.0", "nailong-host-1.5.1",
    )]
    sdks = [args.sdk] if args.sdk else [args.work / name for name in (
        "maibot-sdk-v2.23.0", "maibot-sdk-v2.24.0", "nailong-sdk-2.25.0",
    )]
    print("清单版本边界：1.4.7 应拒绝；1.4.8 仅校验清单。Host 1.5.x 官方要求 SDK >=2.24.0；"
          "搭配 2.23.0 仅作源码交叉检查，不代表官方支持。", flush=True)
    print("运行链路验证范围：真实 ComponentRegistry 和 ComponentQueryService 命令方法，模拟消息、权限和 RPC，"
          "不含在线 QQ 及完整宿主进程。", flush=True)
    for host in hosts:
        for sdk in sdks:
            env = dict(os.environ, PYTHONPATH=str(sdk.resolve()), MAIBOT_PLUGIN_SDK_PATH=str(sdk.resolve()),
                       PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8")
            subprocess.run([sys.executable, __file__, "--child", "--host", str(host)], env=env, check=True)
    print(f"契约检查通过：{len(hosts) * len(sdks)} 组；1.4.8 仅校验清单边界。")


if __name__ == "__main__":
    main()
