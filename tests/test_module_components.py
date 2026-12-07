"""Tests for linting views that use components from third-party modules."""

import io
import json
import subprocess
import sys
import zipfile

import pytest

from ignition_lint.perspective.linter import IgnitionPerspectiveLinter
from ignition_lint.schemas.generate import GenerateError, extract_components

MODULE_XML = """<?xml version="1.0" encoding="UTF-8"?>
<modules><module><name>{name}</name><version>{version}</version></module></modules>
"""

WIDGET_PROPS = {
    "type": "object",
    "properties": {"value": {"type": "string"}, "options": {"type": "array"}},
}


def _jar(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as jar:
        for name, data in files.items():
            jar.writestr(name, data)
    return buf.getvalue()


def _write_modl(path, jars, name="Acme UI", version="1.2.0"):
    with zipfile.ZipFile(path, "w") as modl:
        modl.writestr("module.xml", MODULE_XML.format(name=name, version=version))
        for jar_name, files in jars.items():
            modl.writestr(jar_name, _jar(files))
    return path


@pytest.fixture
def props_json_modl(tmp_path):
    """A module laid out like Forge UI Kit: components/<id>/props.json."""
    return _write_modl(
        tmp_path / "Acme-UI.modl",
        {
            "common.jar": {
                "schemas/components/acme.ui.widget/props.json": json.dumps(
                    WIDGET_PROPS
                ),
                "schemas/components/acme.ui.toast/props.json": json.dumps(
                    {"type": "object", "properties": {"notification": {}}}
                ),
                "Hook.class": b"\xca\xfe",
            }
        },
    )


@pytest.fixture
def components_json_file(tmp_path):
    path = tmp_path / "acme.components.json"
    path.write_text(
        json.dumps({"components": [{"id": "acme.ui.widget", "schema": WIDGET_PROPS}]})
    )
    return path


def _widget(props=None, **extra):
    component = {
        "type": "acme.ui.widget",
        "meta": {"name": "OrderPicker"},
        "props": props if props is not None else {"value": "PO-1"},
    }
    component.update(extra)
    return component


def _lint(tmp_path, root, modules=None):
    path = tmp_path / "view.json"
    path.write_text(json.dumps({"custom": {}, "params": {}, "props": {}, "root": root}))
    linter = IgnitionPerspectiveLinter(module_paths=modules)
    linter.lint_file(str(path))
    return linter


def _codes(linter, code):
    return [i for i in linter.issues if i.code == code]


def _flex(*children):
    return {
        "type": "ia.container.flex",
        "meta": {"name": "Root"},
        "props": {"direction": "column"},
        "children": list(children),
    }


class TestExtractPropsJsonLayout:
    def test_reads_components_props_json_from_a_modl(self, props_json_modl):
        found = extract_components([props_json_modl])
        assert found.components == {
            "acme.ui.widget": {"value", "options"},
            "acme.ui.toast": {"notification"},
        }
        assert found.modules == {"Acme UI": "1.2.0"}

    def test_reads_a_standalone_components_json_file(self, components_json_file):
        found = extract_components([components_json_file])
        assert found.components == {"acme.ui.widget": {"value", "options"}}

    def test_finds_standalone_components_json_in_a_folder(self, components_json_file):
        found = extract_components([components_json_file.parent])
        assert "acme.ui.widget" in found.components

    def test_props_json_that_is_not_an_object_is_an_error(self, tmp_path):
        modl = _write_modl(
            tmp_path / "Bad.modl",
            {"common.jar": {"schemas/components/acme.ui.bad/props.json": "[]"}},
        )
        with pytest.raises(GenerateError, match="expected a JSON object"):
            extract_components([modl])


class TestModuleComponentsInViews:
    def test_without_the_module_a_module_child_is_an_unknown_type(self, tmp_path):
        linter = _lint(tmp_path, _flex(_widget()))
        unknown = _codes(linter, "UNKNOWN_COMPONENT_TYPE")
        assert [i.component_type for i in unknown] == ["acme.ui.widget"]
        assert "--module" in unknown[0].suggestion
        assert _codes(linter, "SCHEMA_VALIDATION") == []

    def test_with_the_module_a_module_child_passes(self, tmp_path, props_json_modl):
        linter = _lint(tmp_path, _flex(_widget()), modules=[props_json_modl])
        assert _codes(linter, "UNKNOWN_COMPONENT_TYPE") == []
        assert _codes(linter, "SCHEMA_VALIDATION") == []
        assert "acme.ui.widget" in linter.component_stats["component_types"]

    def test_standalone_components_json_works_as_a_module(
        self, tmp_path, components_json_file
    ):
        linter = _lint(tmp_path, _flex(_widget()), modules=[components_json_file])
        assert _codes(linter, "UNKNOWN_COMPONENT_TYPE") == []

    def test_module_component_props_are_checked(self, tmp_path, props_json_modl):
        linter = _lint(
            tmp_path,
            _flex(_widget({"value": "PO-1", "valu": "typo"})),
            modules=[props_json_modl],
        )
        unknown_props = _codes(linter, "UNKNOWN_PROP")
        assert [i.message for i in unknown_props] == [
            "Unknown property 'valu' in component"
        ]
        assert unknown_props[0].component_type == "acme.ui.widget"

    def test_module_component_structure_is_still_validated(
        self, tmp_path, props_json_modl
    ):
        linter = _lint(
            tmp_path, _widget(position={"grow": -1}), modules=[props_json_modl]
        )
        errors = _codes(linter, "SCHEMA_VALIDATION")
        assert len(errors) == 1
        assert errors[0].component_type == "acme.ui.widget"

    def test_module_component_event_scripts_are_linted(self, tmp_path, props_json_modl):
        widget = _widget(
            events={
                "component": {
                    "onChange": {
                        "type": "script",
                        "scope": "G",
                        "config": {"script": "\tx = (\n"},
                    }
                }
            }
        )
        linter = _lint(tmp_path, _flex(widget), modules=[props_json_modl])
        errors = _codes(linter, "JYTHON_SYNTAX_ERROR")
        assert [i.component_type for i in errors] == ["acme.ui.widget"]

    def test_a_type_the_module_lacks_is_still_unknown(self, tmp_path, props_json_modl):
        linter = _lint(
            tmp_path,
            _flex({"type": "acme.ui.widgte", "meta": {"name": "Typo"}}),
            modules=[props_json_modl],
        )
        unknown = _codes(linter, "UNKNOWN_COMPONENT_TYPE")
        assert [i.component_type for i in unknown] == ["acme.ui.widgte"]

    def test_a_module_with_no_components_is_an_error(self, tmp_path):
        modl = _write_modl(tmp_path / "Empty.modl", {"common.jar": {"A.class": b""}})
        with pytest.raises(GenerateError, match="No Perspective component"):
            IgnitionPerspectiveLinter(module_paths=[modl])


class TestModuleOption:
    def _run(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "ignition_lint.cli", *args],
            capture_output=True,
            text=True,
        )

    def _project(self, tmp_path):
        views = tmp_path / "project" / "com.inductiveautomation.perspective" / "views"
        view_dir = views / "Station"
        view_dir.mkdir(parents=True)
        (view_dir / "view.json").write_text(
            json.dumps(
                {"custom": {}, "params": {}, "props": {}, "root": _flex(_widget())}
            )
        )
        return tmp_path / "project"

    def _codes(self, result):
        return {i["code"] for i in json.loads(result.stdout)["issues"]}

    def test_module_option_accepts_module_components(self, tmp_path, props_json_modl):
        project = self._project(tmp_path)
        args = ["--project", str(project), "--report-format", "json"]
        assert "UNKNOWN_COMPONENT_TYPE" in self._codes(self._run(*args))
        with_module = self._run(*args, "--module", str(props_json_modl))
        assert "UNKNOWN_COMPONENT_TYPE" not in self._codes(with_module)

    def test_module_option_rejects_a_path_without_components(self, tmp_path):
        project = self._project(tmp_path)
        result = self._run(
            "--project", str(project), "--module", str(tmp_path / "missing.modl")
        )
        assert result.returncode == 1
        assert "--module" in result.stderr
