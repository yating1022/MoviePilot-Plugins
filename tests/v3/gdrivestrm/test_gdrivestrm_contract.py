"""GDriveStrm 插件的静态契约检查（AST / package.v3.json）。"""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_PATH = REPO_ROOT / "plugins.v3" / "gdrivestrm" / "__init__.py"
PACKAGE_PATH = REPO_ROOT / "package.v3.json"
ICONS_DIR = REPO_ROOT / "icons"
ENVELOPE_KEYS = {"success", "message", "data"}
FORBIDDEN_IMPORT_PREFIXES = (
    "app.core",
    "app.helper",
    "app.utils",
    "app.db",
    "app.plugins",
)


def _tree() -> ast.Module:
    """解析插件源码。"""
    return ast.parse(PLUGIN_PATH.read_text(encoding="utf-8"))


def _class_node(tree: ast.Module, name: str) -> ast.ClassDef:
    """查找指定类定义。"""
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == name:
            return node
    raise AssertionError(f"class {name} not found")


def _method_node(class_node: ast.ClassDef, name: str) -> ast.FunctionDef:
    """查找类中的指定方法。"""
    for node in class_node.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    raise AssertionError(f"method {name} not found")


def _class_attr(class_node: ast.ClassDef, name: str) -> Optional[ast.AST]:
    """读取类级赋值。"""
    for node in class_node.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == name:
                    return node.value
    return None


def _dict_keys(node: ast.Dict) -> Set[str]:
    """读取字典字面量的字符串键。"""
    keys: Set[str] = set()
    for key in node.keys:
        if isinstance(key, ast.Constant) and isinstance(key.value, str):
            keys.add(key.value)
    return keys


def _return_dicts(func: ast.FunctionDef) -> Iterable[ast.Dict]:
    """遍历函数体内 return 的字典字面量。"""
    for node in ast.walk(func):
        if isinstance(node, ast.Return) and isinstance(node.value, ast.Dict):
            yield node.value


def test_plugin_directory_matches_class_name() -> None:
    """插件目录必须是类名的小写形式。"""
    class_node = _class_node(_tree(), "GDriveStrm")
    assert PLUGIN_PATH.parent.name == class_node.name.lower()


def test_plugin_identity_attributes() -> None:
    """插件标识、版本前缀符合约定。"""
    class_node = _class_node(_tree(), "GDriveStrm")
    version = _class_attr(class_node, "plugin_version")
    prefix = _class_attr(class_node, "plugin_config_prefix")
    assert isinstance(version, ast.Constant) and version.value == "1.3.1"
    assert isinstance(prefix, ast.Constant) and prefix.value == "gdrivestrm_"


def test_get_api_returns_exactly_three_keys() -> None:
    """每个页面端点都必须返回三键 envelope。"""
    class_node = _class_node(_tree(), "GDriveStrm")
    get_api = _method_node(class_node, "get_api")
    list_returns = [
        node.value for node in ast.walk(get_api)
        if isinstance(node, ast.Return) and isinstance(node.value, ast.List)
    ]
    assert list_returns, "get_api must return a list literal"
    endpoints: List[str] = []
    for element in list_returns[0].elts:
        assert isinstance(element, ast.Dict)
        for key, value in zip(element.keys, element.values):
            if isinstance(key, ast.Constant) and key.value == "endpoint":
                assert isinstance(value, ast.Attribute)
                endpoints.append(value.attr)
    assert endpoints, "get_api must declare at least one endpoint"
    for endpoint in endpoints:
        method = _method_node(class_node, endpoint)
        returns = list(_return_dicts(method))
        assert returns, f"{endpoint} must return a dict envelope"
        for node in returns:
            assert _dict_keys(node) == ENVELOPE_KEYS, (
                f"{endpoint} envelope keys must be {ENVELOPE_KEYS}, "
                f"got {_dict_keys(node)}"
            )


def test_database_models_are_declared() -> None:
    """必须声明插件自有表（STRM 与元数据）并交给宿主建表。"""
    tree = _tree()
    class_node = _class_node(tree, "GDriveStrm")
    get_models = _method_node(class_node, "get_database_models")
    list_returns = [
        node.value for node in ast.walk(get_models)
        if isinstance(node, ast.Return) and isinstance(node.value, ast.List)
    ]
    assert list_returns, "get_database_models must return a list literal"
    names = {
        element.id
        for element in list_returns[0].elts
        if isinstance(element, ast.Name)
    }
    assert names == {
        "StrmMeta",
        "StrmRecord",
        "MetadataMeta",
        "MetadataRecord",
    }

    for model_name, table_name in (
        ("StrmMeta", "strm_meta"),
        ("StrmRecord", "strm_record"),
        ("MetadataMeta", "metadata_meta"),
        ("MetadataRecord", "metadata_record"),
    ):
        model = _class_node(tree, model_name)
        base_names = {base.id for base in model.bases if isinstance(base, ast.Name)}
        assert "_PluginDBBase" in base_names, f"{model_name} must inherit plugin base"
        tablename = _class_attr(model, "__tablename__")
        assert isinstance(tablename, ast.Constant) and tablename.value == table_name


def test_event_handler_registered() -> None:
    """事件处理器必须订阅 PluginTriggered。"""
    class_node = _class_node(_tree(), "GDriveStrm")
    handler = _method_node(class_node, "on_plugin_triggered")
    decorators = [
        node for node in handler.decorator_list if isinstance(node, ast.Call)
    ]
    assert decorators, "on_plugin_triggered must have a decorator"
    text = ast.dump(decorators[0])
    assert "PluginTriggered" in text


def test_package_entry_matches_plugin() -> None:
    """package.v3.json 的版本、历史与图标必须一致。"""
    manifest = json.loads(PACKAGE_PATH.read_text(encoding="utf-8"))
    entry = manifest["GDriveStrm"]
    assert entry["version"] == "1.3.1"
    assert "v1.0.2" in entry["history"]
    assert (ICONS_DIR / entry["icon"]).exists()


def test_scope_prefixes_declared_in_config_and_form() -> None:
    """生效目录必须出现在配置归一化、表单控件与表单默认值中。"""
    class_node = _class_node(_tree(), "GDriveStrm")
    normalize = _method_node(class_node, "_normalize_config")
    assert any(
        "scope_prefixes" in _dict_keys(node)
        for node in _return_dicts(normalize)
    )
    form = _method_node(class_node, "get_form")
    # 表单控件必须真的绑定到 scope_prefixes（model），而非只在默认值里出现。
    models = {
        value.value
        for node in ast.walk(form)
        if isinstance(node, ast.Dict)
        for key, value in zip(node.keys, node.values)
        if isinstance(key, ast.Constant)
        and key.value == "model"
        and isinstance(value, ast.Constant)
        and isinstance(value.value, str)
    }
    assert "scope_prefixes" in models
    # 表单默认值字典也必须包含该键。
    assert any(
        isinstance(node, ast.Dict) and "scope_prefixes" in _dict_keys(node)
        for node in ast.walk(form)
    )


def test_metadata_config_declared_in_config_and_form() -> None:
    """元数据配置必须出现在归一化、表单控件与表单默认值中。"""
    class_node = _class_node(_tree(), "GDriveStrm")
    normalize = _method_node(class_node, "_normalize_config")
    keys = set()
    for node in _return_dicts(normalize):
        keys |= _dict_keys(node)
    for key in ("metadata_enabled", "metadata_extensions", "source_plugin_id"):
        assert key in keys, key

    form = _method_node(class_node, "get_form")
    models = {
        value.value
        for node in ast.walk(form)
        if isinstance(node, ast.Dict)
        for key, value in zip(node.keys, node.values)
        if isinstance(key, ast.Constant)
        and key.value == "model"
        and isinstance(value, ast.Constant)
        and isinstance(value.value, str)
    }
    for key in ("metadata_enabled", "metadata_extensions", "source_plugin_id"):
        assert key in models, key
    default_keys = set()
    for node in ast.walk(form):
        if isinstance(node, ast.Dict):
            default_keys |= _dict_keys(node)
    for key in ("metadata_enabled", "metadata_extensions", "source_plugin_id"):
        assert key in default_keys, key


def test_metadata_modules_have_no_forbidden_imports() -> None:
    """新增纯逻辑模块只使用标准库与包内相对导入。"""
    for name in ("metadata_mapper.py", "gdrive_download.py", "metadata_syncer.py"):
        path = PLUGIN_PATH.parent / name
        assert path.exists(), name
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                for prefix in FORBIDDEN_IMPORT_PREFIXES:
                    assert not node.module.startswith(prefix), node.module


def test_no_forbidden_imports() -> None:
    """插件只使用宿主公开入口。"""
    for node in ast.walk(_tree()):
        if isinstance(node, ast.ImportFrom) and node.module:
            for prefix in FORBIDDEN_IMPORT_PREFIXES:
                assert not node.module.startswith(prefix), node.module
