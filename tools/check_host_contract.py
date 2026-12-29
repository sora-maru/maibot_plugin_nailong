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
from unittest.mock import MagicMock


def package(name: str, path: Path) -> types.ModuleType:
    module = types.ModuleType(name)
    module.__path__ = [str(path)]
    sys.modules[name] = module
    return module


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
    assert sdk_dir.name == f"maibot-sdk-v{sdk_version}"
    assert host.name.endswith(source_version), (host, source_version)
    for version in ("1.4.8", "1.4.10", "1.5.0"):
        validator = validator_module.ManifestValidator(host_version=version, sdk_version=sdk_version, project_root=host)
        assert validator.validate(manifest), validator.errors
        assert not validator.errors and not validator.warnings, (validator.errors, validator.warnings)
    if source_version == "1.4.7":
        validator = validator_module.ManifestValidator(host_version=source_version, sdk_version=sdk_version, project_root=host)
        assert not validator.validate(manifest), "不应接受低于声明下限的 Host"
        assert len(validator.errors) == 1 and "1.4.8" in str(validator.errors), validator.errors
        return {"host": source_version, "sdk": sdk_version, "result": "按预期拒绝低于 1.4.8 的宿主"}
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
    assert len(components) == 7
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
    loader.purge_plugin_modules(parsed.id, str(root))
    assert not any(name == meta.module_name or name.startswith(meta.module_name + ".") for name in sys.modules)
    assert sys.path == before
    return {"host": source_version, "sdk": sdk_version, "components": len(components), "capabilities": 3,
            "result": "清单、隔离加载、WebUI、权限与 Runner 注册通过"}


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
        "maibot-host-v1.4.7", "maibot-host-v1.4.10", "battlenet-host-1.5.0",
    )]
    sdks = [args.sdk] if args.sdk else [args.work / f"maibot-sdk-v{version}" for version in ("2.23.0", "2.24.0")]
    for host in hosts:
        for sdk in sdks:
            env = dict(os.environ, PYTHONPATH=str(sdk.resolve()), MAIBOT_PLUGIN_SDK_PATH=str(sdk.resolve()),
                       PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8")
            subprocess.run([sys.executable, __file__, "--child", "--host", str(host)], env=env, check=True)
    print(f"契约检查通过：{len(hosts) * len(sdks)} 组；1.4.8 仅校验清单边界。")


if __name__ == "__main__":
    main()
