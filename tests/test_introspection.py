# Copyright (C) 2026 Synopsys, Inc. and ANSYS, Inc. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
#
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Tests for object discovery, property change previews, and script checks."""

import ast
import base64
import json
from pathlib import Path
import re
from types import SimpleNamespace
from unittest.mock import MagicMock
import xml.etree.ElementTree as ET

import pytest

from ansys.mechanical.mcp import introspection, tools
from ansys.mechanical.mcp.errors import InvalidArgumentsError, StalePreviewError
from tests.test_reliability_fixes import (
    Items,
    assert_ironpython_compatible,
    make_context,
    run_mechanical_script,
)

SCRIPT_BUILDERS = [
    introspection.find_objects_script,
    introspection.describe_object_script,
    introspection.search_api_script,
    introspection.preview_change_script,
    introspection.apply_change_script,
    introspection.check_script_script,
]


def connected(response):
    """Return a context whose Mechanical answers every script with ``response``."""
    mechanical = MagicMock()
    mechanical.run_python_script.return_value = (
        response if isinstance(response, str) else json.dumps(response)
    )
    return make_context(mechanical), mechanical


def sent_payload(mechanical) -> dict:
    """Decode the arguments embedded in the last script sent to Mechanical."""
    script = mechanical.run_python_script.call_args.args[0]
    encoded = re.search(r'_mcp_payload\("([A-Za-z0-9+/=]+)"\)', script).group(1)
    return json.loads(base64.b64decode(encoded))


def script_texts(module) -> list[str]:
    """Return the string literals of a module, with f-string fields replaced by ``X``."""
    tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
    fragments = {
        id(part)
        for node in ast.walk(tree)
        if isinstance(node, ast.JoinedStr)
        for part in node.values
    }
    texts = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) not in fragments:
                texts.append(node.value)
        elif isinstance(node, ast.JoinedStr):
            texts.append(
                "".join(
                    part.value if isinstance(part, ast.Constant) else "X" for part in node.values
                )
            )
    return texts


def dumps_calls(text: str) -> list[str]:
    """Return the full text of every ``json.dumps(...)`` call in ``text``."""
    calls = []
    for match in re.finditer(r"json\.dumps\(", text):
        depth, index = 0, match.end() - 1
        while index < len(text):
            depth += {"(": 1, ")": -1}.get(text[index], 0)
            if depth == 0:
                break
            index += 1
        calls.append(text[match.start() : index + 1])
    return calls


# ---------------------------------------------------------------------------
# Generated Mechanical scripts
# ---------------------------------------------------------------------------
@pytest.mark.unit
class TestGeneratedScripts:
    @pytest.mark.parametrize("builder", SCRIPT_BUILDERS)
    def test_scripts_are_ironpython_compatible_and_ascii(self, builder):
        script = builder({"value": "Lastfall \u00dc \u2713", "chains": [["Model"]]})
        assert_ironpython_compatible(script)
        assert script.isascii()

    @pytest.mark.parametrize("builder", SCRIPT_BUILDERS)
    def test_arguments_cannot_break_out_of_the_script(self, builder):
        hostile = '"); import os; os.remove("x"); ("'
        script = builder({"value": hostile, "source": hostile})
        assert hostile not in script
        assert "import os" not in script

    def test_every_mechanical_side_json_dumps_keeps_non_ascii_text(self):
        # IronPython 2.7 raises for non-ASCII text unless ensure_ascii=False.
        calls = [
            call
            for module in (tools, introspection)
            for text in script_texts(module)
            for call in dumps_calls(text)
        ]
        assert len(calls) >= 15
        offenders = [call for call in calls if "ensure_ascii=False" not in call]
        assert not offenders, offenders

    def test_payload_round_trips_unicode(self):
        args = {"value": "Pr\u00fcfung \u2713", "object_id": 7}
        assert json.loads(base64.b64decode(introspection._encode(args))) == args


# ---------------------------------------------------------------------------
# API name extraction
# ---------------------------------------------------------------------------
class XmlNode:
    def __init__(self, element):
        self.element = element

    @property
    def ChildNodes(self):  # noqa: N802
        children = []
        if self.element.text:
            children.append(SimpleNamespace(NodeType=3, Value=self.element.text))
        for element in self.element:
            children.append(XmlNode(element))
            if element.tail:
                children.append(SimpleNamespace(NodeType=3, Value=element.tail))
        return children

    @property
    def NodeType(self):  # noqa: N802
        return 1

    @property
    def Name(self):  # noqa: N802
        return self.element.tag

    def SelectSingleNode(self, tag):  # noqa: N802
        child = self.element.find(tag)
        return XmlNode(child) if child is not None else None

    def SelectNodes(self, tag):  # noqa: N802
        return [XmlNode(child) for child in self.element.findall(tag)]

    def GetAttribute(self, name):  # noqa: N802
        return self.element.get(name, "")


@pytest.mark.unit
class TestInstalledApiDocumentation:
    def read(self, summary="Solve the current analysis.", missing=False, failure=False):
        owner = SimpleNamespace(FullName="Ansys.Analysis", Assembly=object())
        boolean = SimpleNamespace(
            IsByRef=False,
            IsArray=False,
            IsGenericParameter=False,
            IsGenericType=False,
            FullName="System.Boolean",
        )
        method = SimpleNamespace(
            Name="Solve",
            DeclaringType=owner,
            GetParameters=lambda: [SimpleNamespace(ParameterType=boolean)],
        )
        reflected = SimpleNamespace(GetMethods=lambda: [method])
        xml = ET.fromstring(
            '<member><summary>%s</summary><param name="wait">Wait for completion.</param>'
            "<remarks>%s</remarks><example>analysis.Solve(True)\nprint(analysis.Name)</example></member>"
            % (summary, "x" * 4000)
        )
        namespace = {"_mcp_str": str}
        exec(introspection._API_DOCUMENTATION, namespace)

        def index(assembly):
            if failure:
                raise OSError("not available")
            return {
                "status": "missing" if missing else "available",
                "source": "Ansys.xml",
                "members": {}
                if missing
                else {"M:Ansys.Analysis.Solve(System.Boolean)": XmlNode(xml)},
            }

        namespace["_mcp_xml_index"] = index
        return namespace["_mcp_documentation"](reflected, "Solve", "method", full=True)

    def test_exact_overload_has_params_remarks_source_and_bounded_text(self):
        result = self.read()
        assert result["status"] == "available"
        entry = result["entries"][0]
        assert entry["member_id"] == "M:Ansys.Analysis.Solve(System.Boolean)"
        assert entry["parameters"] == [{"name": "wait", "description": "Wait for completion."}]
        assert len(entry["remarks"]) == 3000
        assert entry["truncated_fields"] == ["remarks"]
        assert entry["example"] == "analysis.Solve(True)\nprint(analysis.Name)"
        assert result["source"] == "Ansys.xml"

    def test_boilerplate_is_not_repeated_but_useful_parameters_remain(self):
        result = self.read(summary="Gets or sets the Solve.")
        assert "summary" not in result["entries"][0]
        assert result["entries"][0]["parameters"]

    def test_missing_docs_and_reader_errors_degrade_without_failure(self):
        assert self.read(missing=True)["status"] == "missing"
        assert self.read(failure=True)["status"] == "unavailable"

    def test_inline_references_and_example_structure_are_preserved(self):
        namespace = {"_mcp_str": str}
        exec(introspection._API_DOCUMENTATION, namespace)
        node = XmlNode(
            ET.fromstring(
                '<member><summary>Use <see cref="T:Ansys.Table"/> with '
                '<paramref name="source"/> or <see langword="null"/>.</summary>'
                "<example><code>analysis.Solve(True)\nprint(analysis.Name)</code>"
                '<para>Inspect <see cref="P:Ansys.Analysis.Status"/>.</para></example></member>'
            )
        )
        text, truncated = namespace["_mcp_doc_text"](node, "summary", 2000)
        assert text == "Use Ansys.Table with source or null."
        assert truncated is False
        text, _ = namespace["_mcp_doc_text"](node, "example", 4000)
        assert "analysis.Solve(True)\nprint(analysis.Name)" in text
        assert "\nInspect Ansys.Analysis.Status." in text


@pytest.mark.unit
class TestExtractApiChains:
    def parts(self, script):
        chains, error, _ = introspection.extract_api_chains(script)
        assert error is None
        return [chain["parts"] for chain in chains]

    def test_collects_chains_rooted_in_session_names(self):
        assert self.parts("Model.Mesh.ElementSize = Quantity('1 [mm]')") == [
            ["Model", "Mesh", "ElementSize"],
            ["Quantity"],
        ]

    def test_calls_and_subscripts_end_a_chain(self):
        assert self.parts("x = Model.Analyses[0].Solution\ny = Model.AddForce().Name") == [
            ["Model", "Analyses"],
            ["Model", "AddForce"],
        ]

    def test_names_defined_by_the_script_are_skipped(self):
        script = (
            "import os\nfrom json import dumps as d\nmesh = 1\n"
            "def f(a, *b, **c):\n    return a.X + b.Y + c.Z\n"
            "for i in range(2):\n    pass\n"
            "with open('f') as h:\n    pass\n"
            "try:\n    pass\nexcept Exception as e:\n    e.args\n"
            "q = [k.V for k in []]\ng = lambda w: w.T\n"
            "class C:\n    pass\n"
            "os.path.join(mesh.Q, d, C, h)\n"
        )
        assert self.parts(script) == [["range"], ["open"], ["Exception"]]

    def test_python2_statements_are_not_names(self):
        assert self.parts("print('a')\nexec('b')") == []

    def test_reports_line_and_column_and_deduplicates(self):
        chains, _, _ = introspection.extract_api_chains("a = 1\nb = Model.Mesh\nc = Model.Mesh")
        assert chains == [{"parts": ["Model", "Mesh"], "line": 2, "column": 5}]

    def test_star_import_is_reported(self):
        _, _, star = introspection.extract_api_chains("from os.path import *")
        assert star

    def test_python3_syntax_error_returns_no_chains(self):
        chains, error, _ = introspection.extract_api_chains("print 'hello'")
        assert chains == []
        assert error["line"] == 1

    def test_number_of_checked_chains_is_capped(self):
        limit = introspection.MAX_CHECKED_CHAINS
        ctx, mechanical = connected(
            {"success": True, "engine_syntax": {"valid": True}, "resolutions": []}
        )
        exact = "\n".join(f"x = Model.A{i}" for i in range(limit))
        result = json.loads(tools.check_script(ctx, script=exact))
        assert "note" not in result["api_check"]
        result = json.loads(tools.check_script(ctx, script=exact + "\ny = Model.B"))
        assert len(sent_payload(mechanical)["chains"]) == limit
        assert str(limit) in result["api_check"]["note"]


@pytest.mark.unit
def test_close_matches_prefers_case_insensitive_match():
    assert introspection.close_matches("force", ["Force", "Forces", "Torque"])[0] == "Force"
    assert introspection.close_matches("NumberOfStep", ["NumberOfSteps", "Name"]) == [
        "NumberOfSteps"
    ]
    assert introspection.close_matches("xyz", ["Force"]) == []


# ---------------------------------------------------------------------------
# Preview tokens
# ---------------------------------------------------------------------------
@pytest.mark.unit
class TestPreviewTokens:
    def test_token_is_single_use(self):
        store, session = {}, object()
        token = introspection.store_preview(store, session, 5, "Name", "a", "fp")
        assert introspection.take_preview(store, token, session, 5, "Name", "a")["fingerprint"]
        with pytest.raises(StalePreviewError):
            introspection.take_preview(store, token, session, 5, "Name", "a")

    def test_expired_token_is_rejected(self, monkeypatch):
        store, session = {}, object()
        token = introspection.store_preview(store, session, 5, "Name", "a", "fp")
        now = introspection.time.monotonic() + introspection.PREVIEW_TTL_SECONDS + 1
        monkeypatch.setattr(introspection.time, "monotonic", lambda: now)
        with pytest.raises(StalePreviewError, match="expired"):
            introspection.take_preview(store, token, session, 5, "Name", "a")

    def test_token_from_another_session_is_rejected(self):
        store = {}
        token = introspection.store_preview(store, object(), 5, "Name", "a", "fp")
        with pytest.raises(StalePreviewError, match="different Mechanical session"):
            introspection.take_preview(store, token, object(), 5, "Name", "a")

    @pytest.mark.asyncio
    async def test_disconnect_discards_pending_previews(self):
        mechanical = MagicMock()
        ctx = make_context(mechanical, owns=False)
        store = ctx.request_context.lifespan_context.change_previews
        introspection.store_preview(store, mechanical, 5, "Name", "a", "fp")
        await tools.disconnect_from_mechanical(ctx)
        assert store == {}

    @pytest.mark.parametrize(
        ("object_id", "name", "value"), [(6, "Name", "a"), (5, "Other", "a"), (5, "Name", "b")]
    )
    def test_token_for_another_change_is_rejected(self, object_id, name, value):
        store, session = {}, object()
        token = introspection.store_preview(store, session, 5, "Name", "a", "fp")
        with pytest.raises(InvalidArgumentsError):
            introspection.take_preview(store, token, session, object_id, name, value)

    def test_boolean_and_integer_values_are_different_changes(self):
        store, session = {}, object()
        token = introspection.store_preview(store, session, 5, "Flag", True, "fp")
        with pytest.raises(InvalidArgumentsError):
            introspection.take_preview(store, token, session, 5, "Flag", 1)

    def test_store_is_bounded(self):
        store, session = {}, object()
        tokens = [
            introspection.store_preview(store, session, i, "Name", "a", "fp")
            for i in range(introspection.MAX_PENDING_PREVIEWS + 3)
        ]
        assert len(store) == introspection.MAX_PENDING_PREVIEWS
        assert tokens[0] not in store
        assert tokens[-1] in store


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------
NEW_TOOLS = [
    (tools.find_objects, {}),
    (tools.describe_api, {"object_id": 1}),
    (tools.describe_api, {"query": "element size"}),
    (tools.preview_property_change, {"object_id": 1, "property_name": "Name", "value": "a"}),
    (
        tools.apply_property_change,
        {"object_id": 1, "property_name": "Name", "value": "a", "preview_token": "t"},
    ),
    (tools.check_script, {"script": "x = 1"}),
]


@pytest.mark.unit
class TestToolErrors:
    @pytest.mark.parametrize(("tool", "kwargs"), NEW_TOOLS)
    def test_fail_explicitly_when_disconnected(self, tool, kwargs):
        result = json.loads(tool(make_context(None), **kwargs))
        assert result["success"] is False
        assert result["error_code"] == "not_connected"

    @pytest.mark.parametrize(("tool", "kwargs"), NEW_TOOLS)
    def test_mechanical_failure_is_an_upstream_error(self, tool, kwargs):
        ctx, mechanical = connected("{}")
        mechanical.run_python_script.side_effect = RuntimeError("rpc failed")
        if tool is tools.apply_property_change:
            store = ctx.request_context.lifespan_context.change_previews
            kwargs = {
                **kwargs,
                "preview_token": introspection.store_preview(
                    store, mechanical, 1, "Name", "a", "fp"
                ),
            }
        result = json.loads(tool(ctx, **kwargs))
        assert result["error_code"] == "upstream_error"
        assert "rpc failed" in result["error"]

    @pytest.mark.parametrize("response", ["not json", "[1, 2]", ""])
    def test_unexpected_response_is_an_upstream_error(self, response):
        ctx, _ = connected(response)
        result = json.loads(tools.find_objects(ctx))
        assert result["error_code"] == "upstream_error"

    @pytest.mark.parametrize(
        ("kwargs", "message"),
        [({"limit": 0}, "limit"), ({"max_depth": -1}, "max_depth"), ({"offset": -1}, "offset")],
    )
    def test_find_objects_validates_arguments(self, kwargs, message):
        ctx, mechanical = connected("{}")
        result = json.loads(tools.find_objects(ctx, **kwargs))
        assert result["error_code"] == "invalid_arguments"
        assert message in result["error"]
        mechanical.run_python_script.assert_not_called()


@pytest.mark.unit
class TestFindAndDescribe:
    def test_fingerprint_serialization_is_batched(self, monkeypatch):
        lengths = []
        original = json.dumps

        def record(value, **kwargs):
            if isinstance(value, list):
                lengths.append(len(value))
            return original(value, **kwargs)

        monkeypatch.setattr(json, "dumps", record)
        objects = [
            SimpleNamespace(ObjectId=index, Name="NS%04d" % index, Children=[])
            for index in range(513)
        ]
        page = self.page(objects, name_contains="NS", limit=1)
        assert page["match_count"] == 513
        assert sum(lengths) == 513
        assert max(lengths) <= 128

    def page(self, objects, **kwargs):
        root = SimpleNamespace(ObjectId=0, Name="Project", Children=objects)
        namespace = {
            "ExtAPI": SimpleNamespace(DataModel=SimpleNamespace(Project=root)),
            "_mcp_summary": lambda obj: {
                "object_id": obj.ObjectId,
                "name": obj.Name,
                "category": "NamedSelection",
            },
            "_mcp_context": lambda: {},
            "json": json,
            "args": {"limit": 1000, **kwargs},
        }
        return run_mechanical_script(
            introspection._FIND_OBJECTS + "\n_mcp_find_objects(args)", namespace
        )

    def test_pages_cover_more_than_1000_filtered_objects_without_duplicates(self):
        objects = [
            SimpleNamespace(ObjectId=index, Name="NS%04d" % index, Children=[])
            for index in range(1, 2106)
        ]
        first = self.page(objects, name_contains="NS")
        second = self.page(objects, name_contains="NS", offset=first["next_offset"])
        last = self.page(objects, name_contains="NS", offset=second["next_offset"])
        ids = [obj["object_id"] for page in (first, second, last) for obj in page["objects"]]
        assert ids == list(range(1, 2106))
        assert last["next_offset"] is None
        assert not last["truncated"]
        assert first["match_count"] == 2105
        assert (
            first["result_fingerprint"]
            == second["result_fingerprint"]
            == last["result_fingerprint"]
        )
        beyond = self.page(objects, offset=9999)
        assert beyond["objects"] == [] and beyond["next_offset"] is None

    def test_same_count_object_changes_invalidate_fingerprint(self):
        objects = [SimpleNamespace(ObjectId=1, Name="Old", Children=[])]
        before = self.page(objects)
        objects[0] = SimpleNamespace(ObjectId=2, Name="New", Children=[])
        after = self.page(objects)
        assert before["match_count"] == after["match_count"]
        assert before["result_fingerprint"] != after["result_fingerprint"]

    def test_find_objects_sends_arguments(self):
        ctx, mechanical = connected({"success": True, "objects": []})
        tools.find_objects(ctx, name_contains="Kraft \u00fc", category="Force", limit=5)
        assert sent_payload(mechanical) == {
            "name_contains": "Kraft \u00fc",
            "category": "Force",
            "parent_id": None,
            "max_depth": None,
            "limit": 5,
            "offset": 0,
        }

    def test_unknown_category_returns_suggestions_only(self):
        ctx, _ = connected(
            {
                "success": False,
                "error_code": "invalid_arguments",
                "error": "Unknown object category Forc.",
                "details": {"candidates": ["Force", "FixedSupport", "Pressure"]},
            }
        )
        result = json.loads(tools.find_objects(ctx, category="Forc"))
        assert result["details"] == {"suggestions": ["Force"]}

    def test_describe_api_object_returns_mechanical_payload(self):
        payload = {"success": True, "object": {"object_id": 3}, "properties": []}
        ctx, mechanical = connected(payload)
        assert json.loads(tools.describe_api(ctx, object_id=3, details_only=False)) == payload
        assert sent_payload(mechanical) == {
            "object_id": 3,
            "details_only": False,
            "name_contains": None,
            "include_methods": False,
        }

    def test_describe_api_query_sends_search(self):
        payload = {"success": True, "matches": [], "types": []}
        ctx, mechanical = connected(payload)
        assert json.loads(tools.describe_api(ctx, query="fixed support", limit=5)) == payload
        assert sent_payload(mechanical) == {"query": "fixed support", "limit": 5}
        assert "_mcp_search_api" in mechanical.run_python_script.call_args.args[0]

    @pytest.mark.parametrize(
        ("kwargs", "message"),
        [
            ({}, "exactly one"),
            ({"object_id": 1, "query": "x"}, "exactly one"),
            ({"query": "  "}, "empty"),
            ({"query": "x", "limit": 0}, "limit"),
            ({"query": "x", "limit": 201}, "limit"),
        ],
    )
    def test_describe_api_validates_arguments(self, kwargs, message):
        ctx, mechanical = connected("{}")
        result = json.loads(tools.describe_api(ctx, **kwargs))
        assert result["error_code"] == "invalid_arguments"
        assert message in result["error"]
        mechanical.run_python_script.assert_not_called()


@pytest.mark.unit
def test_solve_analysis_rejects_negative_index():
    ctx, mechanical = connected("{}")
    result = json.loads(tools.solve_analysis(ctx, analysis_index=-1))
    assert result["success"] is False
    mechanical.run_python_script.assert_not_called()


@pytest.mark.unit
class TestPropertyChangeTools:
    PREVIEW = {
        "success": True,
        "target": {"object_id": 3, "property": "NumberOfSteps"},
        "current_value": 1,
        "proposed_value": 3,
        "validation": {"valid": True, "errors": [], "warnings": []},
        "no_change": False,
        "fingerprint": '["int", 1]',
    }

    def test_valid_preview_issues_a_token_and_hides_the_fingerprint(self):
        ctx, mechanical = connected(self.PREVIEW)
        result = json.loads(tools.preview_property_change(ctx, 3, "NumberOfSteps", 3))
        assert "fingerprint" not in result
        assert result["expires_in_seconds"] == introspection.PREVIEW_TTL_SECONDS
        assert "Nothing was changed" in result["note"]
        store = ctx.request_context.lifespan_context.change_previews
        assert store[result["preview_token"]]["fingerprint"] == '["int", 1]'
        assert sent_payload(mechanical) == {
            "object_id": 3,
            "property_name": "NumberOfSteps",
            "value": 3,
        }

    def test_invalid_preview_issues_no_token(self):
        invalid = {**self.PREVIEW, "validation": {"valid": False, "errors": ["bad"]}}
        ctx, _ = connected(invalid)
        result = json.loads(tools.preview_property_change(ctx, 3, "NumberOfSteps", -1))
        assert "preview_token" not in result
        assert ctx.request_context.lifespan_context.change_previews == {}

    def test_unknown_property_returns_suggestions(self):
        ctx, _ = connected(
            {
                "success": False,
                "error_code": "invalid_arguments",
                "error": "Object 3 has no API property NumberOfStep.",
                "details": {"candidates": ["NumberOfSteps", "Name"]},
            }
        )
        result = json.loads(tools.preview_property_change(ctx, 3, "NumberOfStep", 3))
        assert result["details"]["suggestions"] == ["NumberOfSteps"]

    def test_apply_sends_the_previewed_fingerprint(self):
        ctx, mechanical = connected(self.PREVIEW)
        token = json.loads(tools.preview_property_change(ctx, 3, "NumberOfSteps", 3))[
            "preview_token"
        ]
        mechanical.run_python_script.return_value = json.dumps({"success": True, "value": 3})
        result = json.loads(tools.apply_property_change(ctx, 3, "NumberOfSteps", 3, token))
        assert result == {"success": True, "value": 3}
        assert sent_payload(mechanical)["fingerprint"] == '["int", 1]'

    def test_apply_without_valid_token_does_not_touch_mechanical(self):
        ctx, mechanical = connected("{}")
        result = json.loads(tools.apply_property_change(ctx, 3, "NumberOfSteps", 3, "unknown"))
        assert result["error_code"] == "stale_preview"
        mechanical.run_python_script.assert_not_called()

    def test_apply_with_other_value_does_not_touch_mechanical(self):
        ctx, mechanical = connected(self.PREVIEW)
        token = json.loads(tools.preview_property_change(ctx, 3, "NumberOfSteps", 3))[
            "preview_token"
        ]
        mechanical.run_python_script.reset_mock()
        result = json.loads(tools.apply_property_change(ctx, 3, "NumberOfSteps", 4, token))
        assert result["error_code"] == "invalid_arguments"
        mechanical.run_python_script.assert_not_called()


@pytest.mark.unit
class TestCheckScript:
    def check(self, script, resolutions, engine_syntax=None, **kwargs):
        ctx, mechanical = connected(
            {
                "success": True,
                "engine_syntax": engine_syntax or {"valid": True},
                "resolutions": resolutions,
                "product_version": "2026 R1",
                "python_engine": "IronPython 2.7.4",
            }
        )
        result = json.loads(tools.check_script(ctx, script=script, **kwargs))
        return result, mechanical

    def test_valid_script(self):
        result, mechanical = self.check("x = Model.Mesh", [{"status": "ok"}])
        assert result["valid"] is True
        assert result["executed"] is False
        assert result["api_check"] == {
            "performed": True,
            "checked_count": 1,
            "problems": [],
            "unverified": [],
        }
        assert sent_payload(mechanical) == {
            "source": "x = Model.Mesh",
            "chains": [["Model", "Mesh"]],
        }

    def test_missing_member_is_an_error_with_suggestions(self):
        result, _ = self.check(
            "s = Model.Mesh.GetMeshStatistics()",
            [{"status": "missing", "index": 2, "candidates": ["GenerateMesh", "GetMeshStatus"]}],
        )
        assert result["valid"] is False
        assert result["api_check"]["problems"] == [
            {
                "line": 1,
                "column": 5,
                "severity": "error",
                "chain": "Model.Mesh.GetMeshStatistics",
                "message": "'Model.Mesh' has no member 'GetMeshStatistics'.",
                "suggestions": ["GetMeshStatus"],
            }
        ]

    def test_undefined_name_is_an_error(self):
        result, _ = self.check("a = MissingModel.Mesh", [{"status": "undefined", "index": 0}])
        assert result["valid"] is False
        assert result["api_check"]["problems"][0]["chain"] == "MissingModel"

    def test_undefined_name_is_a_warning_after_star_import(self):
        result, _ = self.check(
            "from os.path import *\nz = joinx('a')", [{"status": "undefined", "index": 0}]
        )
        assert result["valid"] is True
        assert result["api_check"]["problems"][0]["severity"] == "warning"

    def test_unverified_chain_is_reported_without_failing(self):
        result, _ = self.check(
            "x = Model.NamedSelections.Children",
            [{"status": "unverified", "index": 1, "reason": "value is None"}],
        )
        assert result["valid"] is True
        assert result["api_check"]["unverified"] == [
            {"line": 1, "column": 5, "chain": "Model.NamedSelections", "reason": "value is None"}
        ]

    def test_engine_only_syntax_error_is_explained(self):
        result, _ = self.check(
            "y = f'{1}'", [], engine_syntax={"valid": False, "message": "invalid syntax"}
        )
        assert result["valid"] is False
        assert result["python3_syntax"] == {"valid": True}
        assert "IronPython 2.7.4" in result["engine_syntax"]["note"]

    def test_python2_script_skips_the_api_check(self):
        result, mechanical = self.check("print 'hello'", [])
        assert result["valid"] is True
        assert result["python3_syntax"]["valid"] is False
        assert result["api_check"]["performed"] is False
        assert sent_payload(mechanical)["chains"] == []

    def test_reads_script_from_file(self, tmp_path):
        path = tmp_path / "script.py"
        path.write_text("x = Model", encoding="utf-8")
        result, mechanical = self.check(None, [{"status": "ok"}], file_path=str(path))
        assert result["valid"] is True
        assert sent_payload(mechanical)["source"] == "x = Model"

    def test_missing_file_is_invalid_arguments(self, tmp_path):
        ctx, mechanical = connected("{}")
        result = json.loads(tools.check_script(ctx, file_path=str(tmp_path / "missing.py")))
        assert result["error_code"] == "invalid_arguments"
        mechanical.run_python_script.assert_not_called()

    def test_only_python_files_are_read(self, tmp_path):
        secret = tmp_path / "secrets.env"
        secret.write_text("TOKEN=abc", encoding="utf-8")
        ctx, mechanical = connected("{}")
        result = json.loads(tools.check_script(ctx, file_path=str(secret)))
        assert result["error_code"] == "invalid_arguments"
        mechanical.run_python_script.assert_not_called()

    def test_requires_a_script(self):
        ctx, _ = connected("{}")
        assert json.loads(tools.check_script(ctx))["error_code"] == "invalid_arguments"


# ---------------------------------------------------------------------------
# Fixes to existing tools found while validating these tools
# ---------------------------------------------------------------------------
def _child(name, category):
    return SimpleNamespace(Name=name, DataModelObjectCategory=category)


@pytest.mark.unit
def test_model_info_does_not_list_analysis_settings_as_boundary_conditions():
    mechanical = MagicMock()
    mechanical.run_python_script.return_value = "{}"
    tools.get_model_info(make_context(mechanical))
    script = mechanical.run_python_script.call_args.args[0]

    analysis = SimpleNamespace(
        Name="Static Structural",
        AnalysisType="Static",
        Solution=SimpleNamespace(Status="SolveRequired"),
        Children=Items(
            [
                _child("Analysis Settings", "ANSYSAnalysisSettings"),
                _child("Lastfall \u00dc", "Force"),
                _child("Solution", "Solution"),
            ]
        ),
    )
    namespace = {
        "ExtAPI": SimpleNamespace(
            DataModel=SimpleNamespace(Project=SimpleNamespace(ProductVersion="2026 R1", Name="P")),
            Application=SimpleNamespace(ActiveUnitSystem="StandardMKS"),
        ),
        "Model": SimpleNamespace(
            Name="Model",
            Geometry=None,
            Mesh=None,
            Analyses=Items([analysis]),
            NamedSelections=None,
            Materials=SimpleNamespace(Children=Items([])),
        ),
        "DataModelObjectCategory": SimpleNamespace(Body="Body"),
    }
    info = json.loads(run_mechanical_script(script, namespace))
    assert info["boundary_conditions"] == [
        {"analysis_index": 0, "name": "Lastfall \u00dc", "type": "Force"}
    ]


@pytest.mark.unit
def test_mechanical_messages_keep_non_ascii_text():
    mechanical = MagicMock()
    message = SimpleNamespace(Severity="Warning", Source="Solver", Summary="Pr\u00fcfung \u2713")
    namespace = {"ExtAPI": SimpleNamespace(Application=SimpleNamespace(Messages=Items([message])))}
    mechanical.run_python_script.side_effect = lambda script: run_mechanical_script(
        script, dict(namespace)
    )
    result = json.loads(tools.get_mechanical_logs(make_context(mechanical), source="messages"))
    assert result["logs"] == "[Warning] Solver: Pr\u00fcfung \u2713"


# ---------------------------------------------------------------------------
# Version-aware Mechanical API search relevance benchmark & regression tests
# ---------------------------------------------------------------------------
# API type, member, and release-difference fixtures below are transcribed from
# the public MIT-licensed ``ansys-mechanical-stubs`` v242 (2024 R2) and v261
# (2026 R1) inventories, including high-similarity distractor members.
# (full_name, alias, properties, methods, enum_values)
_COMMON_API_SPECS = (
    # Mesh sizing & distractors
    (
        "Ansys.ACT.Automation.Mechanical.MeshControls.Mesh",
        None,
        (
            "ElementSize",
            "UseAdaptiveSizing",
            "InitialSizeSeed",
            "ProximitySizeSources",
            "ConnectionToleranceType",
            "Nodes",
            "Elements",
        ),
        ("AddSizing", "AddContactSizing", "AddDirectMorph", "GenerateMesh"),
        (),
    ),
    ("Ansys.ACT.Automation.Mechanical.MeshConnection", None, ("ToleranceType",), (), ()),
    (
        "Ansys.ACT.Automation.Mechanical.MeshControls.Sizing",
        None,
        (
            "Name",
            "Type",
            "State",
            "Active",
            "Images",
            "Comments",
            "Figures",
            "ElementSize",
            "LocalMinimumSize",
            "ProximitySizeSources",
        ),
        ("AddImage", "AddComment", "AddFigure", "GenerateMesh"),
        (),
    ),
    ("Ansys.ACT.Automation.Mechanical.MeshControls.ContactSizing", None, ("ElementSize",), (), ()),
    ("Ansys.ACT.Automation.Mechanical.MeshControls.Deviation", None, ("MeshSize",), (), ()),
    ("Ansys.ACT.Automation.Mechanical.MeshWorkflowStepGroup", None, ("MeshSize",), (), ()),
    ("Ansys.ACT.Automation.Mechanical.MeshWorkflowControl", None, ("Name",), (), ()),
    (
        "Ansys.ACT.Automation.Mechanical.MeshControls.Weld",
        None,
        ("EdgeMeshSize", "EdgeMeshSizeAssignment", "Thickness"),
        (),
        (),
    ),
    # Fixed supports & analysis distractors
    (
        "Ansys.ACT.Automation.Mechanical.Analysis",
        None,
        ("AnalysisType", "Solver", "SolverName", "SolveConfiguration", "SolverFilesDirectory"),
        (
            "AddFixedSupport",
            "AddForce",
            "AddLocalVonMisesStressConstraint",
            "AddGlobalVonMisesStressConstraint",
            "Solve",
        ),
        (),
    ),
    (
        "Ansys.ACT.Automation.Mechanical.GlobalVonMisesStressConstraint",
        None,
        ("StressType",),
        (),
        (),
    ),
    (
        "Ansys.ACT.Automation.Mechanical.BoundaryConditions.FixedSupport",
        None,
        ("Name", "State", "Images"),
        ("AddImage",),
        (),
    ),
    (
        "Ansys.Mechanical.DataModel.Enums.DataModelObjectCategory",
        None,
        (),
        (),
        (
            "Analysis",
            "Comment",
            "Figure",
            "FixedSupport",
            "Image",
            "EquivalentStress",
            "EquivalentElasticStrain",
        ),
    ),
    (
        "Ansys.Mechanical.DataModel.Enums.BoundaryConditionSelectionType",
        None,
        (),
        (),
        ("AllFixedSupports",),
    ),
    # Equivalent stress / strain & distractors
    (
        "Ansys.ACT.Automation.Mechanical.Solution",
        None,
        ("Status",),
        (
            "AddEquivalentStress",
            "AddEquivalentStressRS",
            "AddEquivalentStressPSD",
            "AddEquivalentElasticStrain",
            "AddEquivalentPlasticStrain",
            "AddTotalDeformation",
            "EvaluateAllResults",
        ),
        (),
    ),
    (
        "Ansys.ACT.Automation.Mechanical.Results.StressResults.EquivalentStress",
        None,
        ("Maximum", "Minimum"),
        (),
        (),
    ),
    (
        "Ansys.ACT.Automation.Mechanical.Results.ProbeResults.StressProbe",
        None,
        ("EquivalentStress", "MaximumEquivalentStress", "MinimumEquivalentStress"),
        (),
        (),
    ),
    (
        "Ansys.ACT.Automation.Mechanical.Results.ProbeResults.StrainProbe",
        None,
        ("EquivalentStrain", "MaximumEquivalentStrain", "MinimumEquivalentStrain"),
        (),
        (),
    ),
    (
        "Ansys.Mechanical.DataModel.Enums.ResultType",
        None,
        (),
        (),
        ("EquivalentStress", "EquivalentElasticStrain"),
    ),
    (
        "Ansys.Mechanical.DataModel.Enums.TopoConstraintStressType",
        None,
        (),
        (),
        ("VonMisesStress",),
    ),
    (
        "Ansys.Mechanical.DataModel.Enums.TopoObjectiveFormulation",
        None,
        (),
        (),
        ("VonMisesStress",),
    ),
    (
        "Ansys.Mechanical.DataModel.Enums.FatigueStressComponentType",
        None,
        (),
        (),
        ("FatigueToolComponent_X", "FatigueToolComponent_Y", "FatigueToolComponent_YZ"),
    ),
    # Image export & distractors
    (
        "Ansys.ACT.Common.Graphics.MechanicalGraphicsWrapper",
        "Graphics",
        ("ImageExportRescaleGraphOverlayPreference",),
        ("ExportImage", "ExportScreenToImage", "ExportViewportImage"),
        (),
    ),
    (
        "Ansys.Mechanical.DataModel.Enums.GraphicsImageExportFormat",
        None,
        (),
        (),
        ("PNG", "JPG", "BMP"),
    ),
    (
        "Ansys.ACT.Automation.Mechanical.Results.ResultTrackers.TotalMassAverageVelocityTracker",
        None,
        ("Images",),
        ("AddImage",),
        (),
    ),
    # Controls & singular-guard types
    (
        "Ansys.ACT.Automation.Mechanical.AnalysisSettings.ANSYSAnalysisSettings",
        None,
        ("LargeDeflection", "Stress"),
        (),
        (),
    ),
    (
        "Ansys.ACT.Automation.Mechanical.Project",
        None,
        ("SaveProjectAfterSolution",),
        ("Save", "SaveAs"),
        (),
    ),
    (
        "Ansys.ACT.Automation.Mechanical.Body",
        None,
        ("Mass", "Thickness", "VisibleProperties"),
        ("GenerateMesh", "GetVisiblePropertyNames"),
        (),
    ),
    ("Ansys.ACT.Automation.Mechanical.CircularCrossSection", None, ("Area",), (), ()),
    ("Ansys.ACT.Automation.Mechanical.Geometry", None, (), ("GetBodies", "GetBody"), ()),
    ("Ansys.ACT.Automation.Mechanical.Model", None, ("Analyses",), (), ()),
    ("Ansys.ACT.Automation.Mechanical.NastranExportOptions", None, (), ("TryAdd",), ()),
    ("Ansys.Core.Units.Quantity", "Quantity", (), ("TryParse",), ()),
    ("Ansys.ACT.Automation.Mechanical.BoundaryConditions.RotatingForce", None, ("Axis",), (), ()),
    ("Ansys.ACT.Automation.Mechanical.VirtualTopology", None, ("MaxEdgeLength",), (), ()),
    (
        "Ansys.ACT.Automation.Mechanical.Results.ProbeResults.DeformationProbe",
        None,
        ("TotalDeformation",),
        (),
        (),
    ),
    (
        "Ansys.ACT.Automation.Mechanical.Connections.ContactRegion",
        None,
        ("ContactFormulation", "BondedMaximumOffset"),
        (),
        (),
    ),
    ("Ansys.ACT.Interfaces.Mechanical.IMechanicalExtAPI", "ExtAPI", ("SelectionManager",), (), ()),
    (
        "Ansys.ACT.Interfaces.Common.ISelectionManager",
        "ExtAPI.SelectionManager",
        (),
        ("AddSelection", "ClearSelection"),
        (),
    ),
    ("Ansys.Mechanical.DataModel.Enums.ContactType", None, (), (), ("Bonded", "Frictional")),
    (
        "Ansys.Mechanical.DataModel.Enums.ResponseConstraintType",
        None,
        (),
        (),
        ("LocalVonMisesStressConstraint",),
    ),
    ("Ansys.Mechanical.DataModel.Enums.SolverType", None, (), (), ("Direct", "Iterative")),
)

# Real API additions observed between ansys-mechanical-stubs v242 and v261:
# full_name -> (properties, methods)
_V261_ADDITIONS = {
    "Ansys.ACT.Automation.Mechanical.MeshControls.Mesh": (
        ("MeshSizing",),
        ("GetMeshSizing", "GetAdvancedMeshSizingDefaults", "GenerateMeshOnBodies"),
    ),
    "Ansys.ACT.Automation.Mechanical.MeshWorkflowStepGroup": (
        ("ActiveSizingSettings",),
        ("IsSizingSettings",),
    ),
    "Ansys.ACT.Automation.Mechanical.MeshWorkflowControl": (("AutoQuad_MeshSize",), ()),
    "Ansys.ACT.Common.Graphics.MechanicalGraphicsWrapper": ((), ("ExportImageToClipboard",)),
}


class _StubClrType:
    """Minimal hashable stand-in for a reflected .NET ``System.Type``."""

    def __init__(self, full_name: str, is_enum: bool = False):
        self.FullName = full_name
        self.Name = full_name.rsplit(".", 1)[-1]
        self.IsEnum = is_enum
        self.IsGenericType = False


def _build_release_index(release: str) -> dict:
    """Build a release-specific ``_mcp_api_index`` dict from real stub metadata."""
    types = []
    entries = []
    aliases = {}
    additions = _V261_ADDITIONS if release == "261" else {}
    for full_name, alias, props, methods, enums in _COMMON_API_SPECS:
        short_name = full_name.rsplit(".", 1)[-1]
        clr_type = _StubClrType(full_name, is_enum=bool(enums))
        types.append(clr_type)
        if alias:
            aliases[full_name] = alias
        display = alias or short_name
        prefix = display.lower() + "."
        extra_props, extra_methods = additions.get(full_name, ((), ()))
        members = (
            [(m, "property") for m in props + extra_props]
            + [(m, "method") for m in methods + extra_methods]
            + [(m, "enum_value") for m in enums]
        )
        for member, kind in members:
            info = (
                SimpleNamespace(
                    CanWrite=True,
                    GetSetMethod=lambda: object(),
                    PropertyType=SimpleNamespace(Name="Object", IsGenericType=False),
                )
                if kind == "property"
                else None
            )
            entries.append((prefix + member.lower(), clr_type, member, kind, info))
    return {"types": types, "entries": entries, "aliases": aliases}


def _make_search_runner(release: str = "261"):
    """Run the production ``_mcp_search_api`` directly against a release index."""
    index = _build_release_index(release)
    doc_calls = []

    def fake_doc(clr_type, member=None, kind=None, info=None, full=False):
        doc_calls.append((clr_type.FullName, member, full))
        if member:
            return {
                "status": "available",
                "source": "Ansys.xml",
                "source_kind": "installed_xml",
                "entries": [{"member_id": f"M:{clr_type.FullName}.{member}", "summary": "Docs."}],
            }
        return {"status": "missing", "source": None, "source_kind": "installed_xml", "entries": []}

    namespace = {
        "_mcp_error": lambda code, message, details=None: {
            "success": False,
            "error_code": code,
            "error": message,
            "details": details or {},
        },
        "_mcp_context": lambda: {
            "product_version": "2026 R1" if release == "261" else "2024 R2",
            "python_engine": "IronPython 2.7.4",
        },
        "_mcp_writable": lambda info: bool(info and info.CanWrite),
        "_mcp_type_name": lambda clr_type: clr_type.Name,
    }
    exec(introspection._API_DOCUMENTATION + introspection._SEARCH_API, namespace)  # noqa: S102
    namespace["_mcp_api_index"] = lambda: index
    namespace["_mcp_documentation"] = fake_doc
    namespace["_mcp_signature"] = lambda clr_type, member, kind, info: (
        f"{member}()" if kind == "method" else f"{member}: {kind}"
    )

    def search(query: str, limit: int = 10) -> dict:
        return namespace["_mcp_search_api"]({"query": query, "limit": limit})

    return search, doc_calls, namespace


_COMMON_TOP_THREE_CASES = (
    # 1. Mesh sizing
    ("add mesh sizing", {"Mesh.AddSizing"}),
    ("mesh size", {"Mesh.ElementSize"}),
    ("mesh sizes", {"Mesh.ElementSize"}),
    ("mesh_size", {"Mesh.ElementSize"}),
    ("element size", {"Mesh.ElementSize", "Sizing.ElementSize"}),
    ("element sizes", {"Mesh.ElementSize", "Sizing.ElementSize"}),
    # 2. Fixed supports
    ("fixed support", {"Analysis.AddFixedSupport"}),
    ("fixed supports", {"Analysis.AddFixedSupport"}),
    ("add fixed supports", {"Analysis.AddFixedSupport"}),
    ("fixed-support", {"Analysis.AddFixedSupport"}),
    ("fixed_support", {"Analysis.AddFixedSupport"}),
    # 3. Equivalent stress
    ("equivalent stress", {"Solution.AddEquivalentStress"}),
    ("equivalent stresses", {"Solution.AddEquivalentStress"}),
    ("von mises stress", {"Solution.AddEquivalentStress"}),
    ("von-mises stress", {"Solution.AddEquivalentStress"}),
    ("vonmises stress", {"Solution.AddEquivalentStress"}),
    ("equivalent (von-mises) stress", {"Solution.AddEquivalentStress"}),
    # 4. Image export
    ("export image", {"Graphics.ExportImage"}),
    ("image export", {"Graphics.ExportImage"}),
    ("export images", {"Graphics.ExportImage"}),
    ("image exports", {"Graphics.ExportImage"}),
    ("save image", {"Graphics.ExportImage"}),
    ("save images", {"Graphics.ExportImage"}),
    ("screenshot", {"Graphics.ExportImage"}),
    ("export screenshot", {"Graphics.ExportImage"}),
    ("save screenshot", {"Graphics.ExportImage"}),
    ("export png", {"GraphicsImageExportFormat.PNG"}),
)

_RELEASE_TOP_THREE_CASES = (
    ("mesh sizing", {"242": {"Mesh.AddSizing"}, "261": {"Mesh.MeshSizing", "Mesh.AddSizing"}}),
    ("mesh sizings", {"242": {"Mesh.AddSizing"}, "261": {"Mesh.MeshSizing", "Mesh.AddSizing"}}),
)


@pytest.mark.unit
class TestSearchApiRelevance:
    @pytest.mark.parametrize("release", ["242", "261"])
    @pytest.mark.parametrize(("query", "expected"), _COMMON_TOP_THREE_CASES)
    def test_common_top_three_benchmark(self, release, query, expected):
        search, _, _ = _make_search_runner(release)
        result = search(query, limit=10)
        assert result["success"] is True
        top_three = [m["name"] for m in result["matches"][:3]]
        assert any(name in expected for name in top_three), (release, query, top_three)

    @pytest.mark.parametrize("release", ["242", "261"])
    @pytest.mark.parametrize(("query", "expected_by_release"), _RELEASE_TOP_THREE_CASES)
    def test_release_variant_top_three_benchmark(self, release, query, expected_by_release):
        search, _, _ = _make_search_runner(release)
        result = search(query, limit=10)
        assert result["success"] is True
        top_three = [m["name"] for m in result["matches"][:3]]
        assert any(name in expected_by_release[release] for name in top_three), (
            release,
            query,
            top_three,
        )

    @pytest.mark.parametrize(
        ("query", "expected_first"),
        [
            ("Mesh.AddSizing", "Mesh.AddSizing"),
            ("MESH.ADDSIZING", "Mesh.AddSizing"),
            ("Mesh.ElementSize", "Mesh.ElementSize"),
            ("Ansys.ACT.Automation.Mechanical.MeshControls.Mesh.AddSizing", "Mesh.AddSizing"),
            ("Analysis.AddFixedSupport", "Analysis.AddFixedSupport"),
            ("Analysis.AddFixedSupport()", "Analysis.AddFixedSupport"),
            (
                "Ansys.ACT.Automation.Mechanical.Analysis.AddFixedSupport",
                "Analysis.AddFixedSupport",
            ),
            ("Solution.AddEquivalentStress", "Solution.AddEquivalentStress"),
            ("Graphics.ExportImage", "Graphics.ExportImage"),
            (
                "Ansys.ACT.Common.Graphics.MechanicalGraphicsWrapper.ExportImage",
                "Graphics.ExportImage",
            ),
            ("Analysis.Solve", "Analysis.Solve"),
            ("Ansys.ACT.Automation.Mechanical.Analysis.Solve", "Analysis.Solve"),
            ("GraphicsImageExportFormat.PNG", "GraphicsImageExportFormat.PNG"),
            ("SolverType.Direct", "SolverType.Direct"),
            ("SelectionManager.AddSelection", "ExtAPI.SelectionManager.AddSelection"),
        ],
    )
    def test_exact_qualified_names_rank_first_and_load_full_docs(self, query, expected_first):
        search, doc_calls, _ = _make_search_runner("261")
        result = search(query, limit=5)
        assert result["matches"][0]["name"] == expected_first
        assert result["matches"][0]["documentation"]["status"] == "available"
        member_doc_calls = [call for call in doc_calls if call[1] is not None]
        assert member_doc_calls[0][2] is True

    @pytest.mark.parametrize(
        ("query", "expected_first", "distractor"),
        [
            (
                "MeshConnection.ToleranceType",
                "MeshConnection.ToleranceType",
                "Mesh.ConnectionToleranceType",
            ),
            (
                "Mesh.ConnectionToleranceType",
                "Mesh.ConnectionToleranceType",
                "MeshConnection.ToleranceType",
            ),
            (
                "FatigueStressComponentType.FatigueToolComponent_Y",
                "FatigueStressComponentType.FatigueToolComponent_Y",
                "FatigueStressComponentType.FatigueToolComponent_X",
            ),
            (
                "FatigueStressComponentType.FatigueToolComponent_X",
                "FatigueStressComponentType.FatigueToolComponent_X",
                "FatigueStressComponentType.FatigueToolComponent_Y",
            ),
            (
                "FatigueStressComponentType.FatigueToolComponent_YZ",
                "FatigueStressComponentType.FatigueToolComponent_YZ",
                "FatigueStressComponentType.FatigueToolComponent_Y",
            ),
            (
                "MeshWorkflowControl.AutoQuad_MeshSize",
                "MeshWorkflowControl.AutoQuad_MeshSize",
                "Deviation.MeshSize",
            ),
        ],
    )
    def test_exact_qualified_names_preserve_dot_and_underscore_boundaries(
        self, query, expected_first, distractor
    ):
        search, _, _ = _make_search_runner("261")
        top_one = search(query, limit=1)["matches"]
        assert len(top_one) == 1
        assert top_one[0]["name"] == expected_first
        assert "documentation" in top_one[0]

        wider = search(query, limit=5)["matches"]
        assert wider[0]["name"] == expected_first
        assert "documentation" in wider[0]
        for other in wider[1:]:
            assert "documentation" not in other
        distractor_hit = next((m for m in wider if m["name"] == distractor), None)
        if distractor_hit is not None:
            assert "documentation" not in distractor_hit

    def test_non_exact_queries_return_summary_without_full_docs(self):
        search, doc_calls, _ = _make_search_runner("261")
        result = search("fixed supports", limit=3)
        assert result["matches"][0]["name"] == "Analysis.AddFixedSupport"
        assert "documentation" not in result["matches"][0]
        assert result["matches"][0]["summary"] == "Docs."
        assert all(full is False for _, member, full in doc_calls if member is not None)

    def test_version_specific_apis_are_only_returned_when_present(self):
        search_242, _, _ = _make_search_runner("242")
        search_261, _, _ = _make_search_runner("261")

        # ExportImageToClipboard exists in v251+ (covered by v261 fixture), not v242.
        assert "Graphics.ExportImageToClipboard" not in {
            m["name"] for m in search_242("export image to clipboard")["matches"]
        }
        assert search_261("export image to clipboard")["matches"][0]["name"] == (
            "Graphics.ExportImageToClipboard"
        )

        # Mesh.MeshSizing exists in v252+ (covered by v261 fixture), not v242;
        # v242 still surfaces Mesh.AddSizing first.
        names_242 = [m["name"] for m in search_242("mesh sizing")["matches"]]
        names_261 = [m["name"] for m in search_261("mesh sizing")["matches"]]
        assert "Mesh.MeshSizing" not in names_242
        assert names_242[0] == "Mesh.AddSizing"
        assert "Mesh.MeshSizing" in names_261[:3]
        assert "Mesh.AddSizing" in names_261[:3]

        # Mesh.GenerateMeshOnBodies exists in v261+, not v242; v242 still returns
        # the real Body.GenerateMesh distractor for spaced queries without fabricating
        # Mesh.GenerateMeshOnBodies.
        for query in ("generate mesh on bodies", "generate mesh on body", "GenerateMeshOnBodies"):
            names = {m["name"] for m in search_242(query)["matches"]}
            assert "Mesh.GenerateMeshOnBodies" not in names
            if " " in query:
                assert "Body.GenerateMesh" in names
        assert search_261("generate mesh on bodies")["matches"][0]["name"] == (
            "Mesh.GenerateMeshOnBodies"
        )
        assert search_261("generate mesh on body")["matches"][0]["name"] == (
            "Mesh.GenerateMeshOnBodies"
        )
        assert search_261("GenerateMeshOnBodies")["matches"][0]["name"] == (
            "Mesh.GenerateMeshOnBodies"
        )

    def test_exact_camel_case_plural_members_rank_first(self):
        search, _, _ = _make_search_runner("261")
        get_bodies = [m["name"] for m in search("GetBodies", limit=5)["matches"]]
        assert get_bodies[0] == "Geometry.GetBodies"
        assert "Geometry.GetBody" in get_bodies

        visible_props = [m["name"] for m in search("VisibleProperties", limit=5)["matches"]]
        assert visible_props[0] == "Body.VisibleProperties"

    def test_exact_single_identifiers_and_add_creator_prefix_guard(self):
        search, _, _ = _make_search_runner("261")
        assert search("Direct")["matches"][0]["name"] == "SolverType.Direct"
        assert search("PNG")["matches"][0]["name"] == "GraphicsImageExportFormat.PNG"
        assert search("Bonded")["matches"][0]["name"] == "ContactType.Bonded"
        assert search("Image")["matches"][0]["name"] == "DataModelObjectCategory.Image"
        assert search("Comment")["matches"][0]["name"] == "DataModelObjectCategory.Comment"
        assert search("Figure")["matches"][0]["name"] == "DataModelObjectCategory.Figure"

        # Non-prefix methods containing "Add" (e.g. TryAdd) must not be boosted as Add<Target>.
        try_hits = [m["name"] for m in search("try", limit=5)["matches"]]
        assert try_hits[0] == "Quantity.TryParse"
        assert try_hits.index("Quantity.TryParse") < try_hits.index("NastranExportOptions.TryAdd")

    def test_acronym_tokenization_and_dotted_aliases(self):
        search, _, namespace = _make_search_runner("261")
        assert namespace["_mcp_ident_tokens"]("ExtAPI.Application") == (
            "ext",
            "api",
            "application",
        )
        assert namespace["_mcp_ident_tokens"]("ExtAPI.SelectionManager") == (
            "ext",
            "api",
            "selection",
            "manager",
        )
        assert search("ext api selection manager")["matches"][0]["name"] == (
            "ExtAPI.SelectionManager"
        )

    def test_von_mises_preserves_strain_and_constraint_semantics(self):
        search, _, _ = _make_search_runner("261")

        # Strain queries must return strain APIs, never stress APIs.
        strain_top = [m["name"] for m in search("von mises strain")["matches"][:3]]
        assert "StrainProbe.EquivalentStrain" in strain_top
        assert all("Stress" not in name for name in strain_top)

        elastic_top = [m["name"] for m in search("von mises elastic strain")["matches"][:3]]
        assert elastic_top[0] == "Solution.AddEquivalentElasticStrain"

        # Explicit constraint queries keep both constraint creators in the top 3 even alongside
        # GlobalVonMisesStressConstraint.StressType.
        constraint_top = [m["name"] for m in search("von mises stress constraint")["matches"][:3]]
        assert "Analysis.AddLocalVonMisesStressConstraint" in constraint_top
        assert "Analysis.AddGlobalVonMisesStressConstraint" in constraint_top

    def test_save_image_alias_does_not_affect_save_project(self):
        search, _, _ = _make_search_runner("261")
        assert search("save project")["matches"][0]["name"] == "Project.Save"

    def test_singularization_guards_irregulars_and_ies_normalization(self):
        search, _, _ = _make_search_runner("261")
        # Words ending in -ss, -is, -us must not be mangled.
        assert "ANSYSAnalysisSettings.Stress" in [m["name"] for m in search("stress")["matches"]]
        assert "Body.Mass" in [m["name"] for m in search("mass")["matches"]]
        assert "Body.Thickness" in [m["name"] for m in search("thickness")["matches"]]
        assert "Solution.Status" in [m["name"] for m in search("status")["matches"]]
        assert "Analysis.AnalysisType" in [m["name"] for m in search("analysis")["matches"]]
        # Irregular plurals and -as plurals normalize without false substring hits.
        assert search("analyses")["matches"][0]["name"] == "Model.Analyses"
        assert search("statuses")["matches"][0]["name"] == "Solution.Status"
        assert search("axes")["matches"][0]["name"] == "RotatingForce.Axis"
        assert search("areas")["matches"][0]["name"] == "CircularCrossSection.Area"
        # -ies plural queries match -ies API members in both plural and singular forms.
        assert search("visible properties")["matches"][0]["name"] == "Body.VisibleProperties"
        assert search("visible property")["matches"][0]["name"] == "Body.VisibleProperties"

    def test_type_lookup_limits_canonical_names_and_invalid_queries(self):
        search, _, _ = _make_search_runner("261")

        # Type lookup works for exact, plural, and UI phrase queries.
        assert search("FixedSupport")["types"][0]["type"].endswith(".FixedSupport")
        assert search("fixed supports")["types"][0]["type"].endswith(".FixedSupport")
        assert search("equivalent (von-mises) stress")["types"][0]["type"].endswith(
            ".EquivalentStress"
        )

        # Result limits and truncation flags are preserved.
        limited = search("equivalent stress", limit=2)
        assert len(limited["matches"]) == 2
        assert limited["match_count"] > 2
        assert limited["truncated"] is True

        # Existing control queries keep top-1 / top-3 behavior.
        assert search("large deflection")["matches"][0]["name"] == (
            "ANSYSAnalysisSettings.LargeDeflection"
        )
        assert search("contact formulation")["matches"][0]["name"] == (
            "ContactRegion.ContactFormulation"
        )
        assert "Solution.AddTotalDeformation" in [
            m["name"] for m in search("total deformation")["matches"][:3]
        ]

        # Nonexistent and punctuation-only queries fail or return empty cleanly.
        empty = search("nonexistent warp drive")
        assert empty["success"] is True
        assert empty["matches"] == []
        assert empty["match_count"] == 0
        assert empty["truncated"] is False

        for bad in ("   ", "...", "---", "()"):
            err = search(bad)
            assert err["success"] is False
            assert err["error_code"] == "invalid_arguments"
