"""The job inspector reads a stored job by step paths and keys, and makes links.

One job maps a child workflow over two models, and the child maps a step over three prompts. One
prompt's answer is long, and every answer still comes back whole. The inspector is called
directly, and through the fxtr commands that read jobs.
"""

from __future__ import annotations

import base64
import dataclasses
import json
import webbrowser
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import anyio
import pytest
from frozendict import frozendict
from postgres_testing import TEST_CODE_VERSION, a_client

from fxtr.entity_defns.array import Array
from fxtr.experiment.handles import ArrayHandle
from fxtr.experiment.steps import StepContext, step
from fxtr.experiment.workflows import WorkflowContext, workflow

pytest.importorskip("sqlalchemy")

from fxtr.core import codec  # noqa: E402
from fxtr.project import cli  # noqa: E402
from fxtr.project.citation_formats import CitationFormatError  # noqa: E402
from fxtr.project.code_version import RepoSource  # noqa: E402
from fxtr.project.viewer import DEFAULT_VIEWER_URL  # noqa: E402
from fxtr.runner.postgres.client import LocalProjectClient  # noqa: E402
from fxtr.runner.postgres.database import Database  # noqa: E402
from fxtr.runner.postgres.debug_web import (  # noqa: E402
    JobScope,
    ViewerReader,
    job_inspector,  # noqa: E402
)
from fxtr.runner.postgres.debug_web.app import build_schema  # noqa: E402
from fxtr.runner.postgres.debug_web.job_inspector import (  # noqa: E402
    _NOT_READ,  # pyright: ignore[reportPrivateUsage]
    JobInspector,
    JobInspectorError,
    StepNode,
)

pytestmark = pytest.mark.anyio

MODELS = Array.from_items([(("a",), "a"), (("b",), "b")], ("[model: str]", str))
PROMPTS = Array.from_items(
    [(("x",), "x"), (("y",), "y"), (("long",), "long")], ("[prompt: str]", str)
)
VIEWER = "http://127.0.0.1:8000/"
WORKFLOW = f"{__name__}.evaluate"
"""The registered name of the job's root workflow."""
JOB = "801488ae-7ed8-4af6-8904-1133deba0201"


@step(inputs={"model": str, "prompt": str}, output=str)
async def answer(context: StepContext, model: str, prompt: str) -> str:
    """Answer one prompt."""
    context.log(f"answering {prompt}")
    return f"{model} answers {prompt}. " * (3000 if prompt == "long" else 1)


@workflow(inputs={"model": str, "prompts": ("[prompt: str]", str)}, output=("[prompt: str]", str))
async def per_model(
    context: WorkflowContext, model: ArrayHandle[str], prompts: ArrayHandle[str]
) -> ArrayHandle[str]:
    return context.run_step(
        "answer", answer, {"model": model, "prompt": prompts}, map_over=["prompt"]
    )


@workflow(
    inputs={"models": ("[model: str]", str), "prompts": ("[prompt: str]", str)},
    output=("[model: str, prompt: str]", str),
)
async def evaluate(
    context: WorkflowContext, models: ArrayHandle[str], prompts: ArrayHandle[str]
) -> ArrayHandle[str]:
    return context.run_child_workflow(
        "per_model", per_model, {"model": models, "prompts": prompts}, map_over=["model"]
    )


@asynccontextmanager
async def a_job(database: Database) -> AsyncIterator[tuple[LocalProjectClient, str]]:
    """A client of a project with one succeeded job of ``evaluate``, and the job's id."""
    async with a_client(database, answer, per_model, evaluate) as client:
        with anyio.fail_after(30):
            status = await client.run(evaluate, {"models": MODELS, "prompts": PROMPTS})
        assert status.state == "succeeded", status
        yield client, str(status.job_id)


@asynccontextmanager
async def tools_of_a_job(
    database: Database,
) -> AsyncIterator[tuple[JobInspector, str]]:
    async with a_job(database) as (_, job):
        reader = ViewerReader(database, stale_after=timedelta(minutes=5), scope=JobScope.all())

        async def find_viewer_url() -> str:
            return VIEWER

        tools = JobInspector(reader, build_schema(), find_viewer_url)
        try:
            yield tools, job
        finally:
            tools.close()


async def test_steps_are_listed_by_step_path(database: Database) -> None:
    async with tools_of_a_job(database) as (tools, job):
        root = await tools.list_steps(job)
        assert [(s["path"], s["kind"], s["dims"]) for s in root["steps"]] == [
            ("/per_model", "workflow", ["model"])
        ]
        assert {i["name"] for i in root["inputs"]} == {"models", "prompts"}
        assert root["link"] == f"{VIEWER}#job={job}&w=trace(/)"

        with pytest.raises(JobInspectorError, match="give keys for"):
            await tools.list_steps(job, "/per_model")
        inner = await tools.list_steps(job, "/per_model", {"model": "a"})
        [step_listed] = inner["steps"]
        assert step_listed["path"] == "/per_model/answer"
        assert step_listed["dims"] == ["prompt"] and step_listed["counts"] == {"completed": 3}
        with pytest.raises(JobInspectorError, match="has no step nothing"):
            await tools.list_steps(job, "/nothing")


async def test_outputs_and_invocations_are_read_as_json(database: Database) -> None:
    async with tools_of_a_job(database) as (tools, job):
        # Three rows, one of them long: the page comes back whole.
        page = await tools.read_step_output(job, "/per_model/answer", {"model": "b"})
        assert {row["keys"]["prompt"] for row in page["rows"]} == {"x", "y", "long"}
        assert len(json.dumps(page)) > 32_000

        short = await tools.read_step_output(
            job, "/per_model/answer", {"model": "b", "prompt": "x"}
        )
        [row] = short["rows"]
        assert row["value"] == "b answers x. "
        assert row["link"] == f"{VIEWER}#job={job}&p=(/per_model/answer,model=b,prompt=x)"
        filtered = await tools.read_step_output(
            job, "/per_model/answer", {"model": "b"}, [{"dim": "prompt", "contains": "y"}]
        )
        assert [row["keys"] for row in filtered["rows"]] == [{"prompt": "y"}]

        invocation = await tools.read_invocation(
            job, "/per_model/answer", {"model": "a", "prompt": "x"}
        )
        assert invocation["state"] == "completed"
        assert invocation["logs"] == ["answering x"]
        assert invocation["attempt"]["error"] is None
        assert invocation["output"]["value"]["rows"] == [["a answers x. "]]
        with pytest.raises(JobInspectorError, match="give keys for"):
            await tools.read_invocation(job, "/per_model/answer", {"model": "a"})

        result_cid = invocation["output"]["cid"]
        row = await tools.read_entity(result_cid, ".rows[0][0]")
        assert row["value"] == "a answers x. "
        assert "link" not in row
        # With the job, the entity comes with its link.
        linked = await tools.read_entity(result_cid, ".rows[0][0]", job=job)
        assert linked["link"].startswith(f"{VIEWER}#job={job}&p=(cid:{result_cid}.rows")
        with pytest.raises(JobInspectorError, match="has no .nothing"):
            await tools.read_entity(result_cid, ".nothing")
        with pytest.raises(JobInspectorError, match="has no prompt text"):
            await tools.read_entity(result_cid, as_prompt_text=True)


async def test_links_are_checked_and_spelled_as_the_viewer_spells_them(
    database: Database,
) -> None:
    async with tools_of_a_job(database) as (tools, job):
        made = await tools.make_viewer_link(
            job,
            [
                {"step_path": "/per_model/answer", "keys": {"model": "a", "prompt": "x"}},
                {"experiment": True},
            ],
        )
        assert made["addresses"] == ["(/per_model/answer,model=a,prompt=x)", "experiment_readme()"]
        assert made["url"] == (
            f"{VIEWER}#job={job}&p=(/per_model/answer,model=a,prompt=x)&p=experiment_readme()"
        )
        # An address needs one entity to be checked in. The answer's string, a step with no
        # field path, and a value of several invocations are not one: each is refused, with how
        # to fix it, and no selector that points at nothing is made.
        answer_panel = {"step_path": "/per_model/answer", "keys": {"model": "a", "prompt": "x"}}
        for panel in (
            {**answer_panel, "field_path": ".output"},
            answer_panel,
            {"step_path": "/per_model/answer", "keys": {"model": "a"}, "field_path": ".output"},
            {"experiment": True},
            {"code": "/per_model/answer", "keys": {"model": "a"}},
        ):
            with pytest.raises(JobInspectorError, match="shows no single entity"):
                await tools.make_viewer_link(job, [{**panel, "address_in_entity": "T1B3L4-6"}])
            # Without the address, the same panel links.
            await tools.make_viewer_link(job, [panel])
        # The viewer ignores a view's params at a field path that holds no entity.
        unplaced = await tools.make_viewer_link(
            job,
            [
                {
                    "step_path": "/per_model/answer",
                    "keys": {"model": "a", "prompt": "x"},
                    "field_path": ".output",
                    "params": {"event": 3},
                }
            ],
        )
        assert unplaced["addresses"] == ["(/per_model/answer.output,event=3,model=a,prompt=x)"]
        assert unplaced["notes"] == [
            "the viewer ignores the params event here: .output is not an entity. To pass them to"
            " an entity's view, link the entity by its cid, or at a field path that holds a"
            " reference to it"
        ]
        with pytest.raises(JobInspectorError, match="has no step nothing"):
            await tools.make_viewer_link(
                job, [{"step_path": "/per_model/nothing", "keys": {"model": "a"}}]
            )
        with pytest.raises(JobInspectorError, match="no viewer runs here"):
            await tools.open_in_viewer(made["url"])


async def test_open_in_viewer_uses_only_the_discovered_project_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader = ViewerReader(cast(Database, None), stale_after=timedelta(), scope=JobScope.all())
    viewer: str | None = VIEWER
    listeners: int | None = 2
    announcements: list[tuple[str, str, str]] = []
    browser_calls: list[str] = []

    async def find() -> str | None:
        return viewer

    async def announce(base: str, job: str, fragment: str) -> int | None:
        announcements.append((base, job, fragment))
        return listeners

    def browser(url: str) -> bool:
        browser_calls.append(url)
        return True

    monkeypatch.setattr(webbrowser, "open", browser)
    tools = JobInspector(reader, build_schema(), find, announce_viewer_link=announce)
    try:
        fragment = f"job={JOB}&w=trace(/)"
        for url, error in (
            (f"https://example.invalid/#{fragment}", "different viewer"),
            (f"{VIEWER}other/#{fragment}", "different viewer"),
            (f"#{fragment}&job={JOB}", "one job"),
            ("#job=invalid", "full id"),
        ):
            with pytest.raises(JobInspectorError, match=error):
                await tools.open_in_viewer(url)
        viewer = None
        with pytest.raises(JobInspectorError, match="start this project's viewer"):
            await tools.open_in_viewer(f"#{fragment}")
        assert announcements == browser_calls == []

        viewer = VIEWER
        monkeypatch.setenv("FXTR_NO_BROWSER", "1")
        assert await tools.open_in_viewer(f"#{fragment}") == {"opened": "in 2 open viewer page(s)"}
        assert announcements == [(VIEWER, JOB, fragment)]
        assert browser_calls == []

        listeners = 0
        with pytest.raises(JobInspectorError, match="FXTR_NO_BROWSER"):
            await tools.open_in_viewer(f"#{fragment}")
        monkeypatch.delenv("FXTR_NO_BROWSER")
        assert await tools.open_in_viewer(f"{VIEWER}#{fragment}") == {
            "opened": "in a new browser tab"
        }
        assert browser_calls == [f"{VIEWER}#{fragment}"]

        listeners = None
        with pytest.raises(JobInspectorError, match="could not open this job"):
            await tools.open_in_viewer(f"#{fragment}")
        assert len(browser_calls) == 1
        listeners = 0
        monkeypatch.setattr(webbrowser, "open", lambda _url: False)
        with pytest.raises(JobInspectorError, match="could not open a browser tab"):
            await tools.open_in_viewer(f"#{fragment}")
    finally:
        tools.close()


async def test_step_output_includes_rows_with_null_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader = ViewerReader(cast(Database, None), stale_after=timedelta(), scope=JobScope.all())

    async def find() -> str:
        return VIEWER

    tools = JobInspector(reader, build_schema(), find)
    step_node = StepNode(
        "/root", {"identity": "node", "mapOver": [], "replicaDims": []}, ("answer",), None, {}
    )
    monkeypatch.setattr(tools, "_step", AsyncMock(return_value=step_node))
    page = {
        "type": {"dims": [["prompt", "int"]]},
        "total": 2,
        "hasMore": False,
        "rows": [
            {"key": [index], "value": base64.b64encode(codec.encode(value)).decode()}
            for index, value in enumerate(("present", None))
        ],
    }
    monkeypatch.setattr(tools.outputs, "page", AsyncMock(return_value=page))
    try:
        output = await tools.read_step_output(JOB, "/answer")
        assert [(row["keys"], row["value"]) for row in output["rows"]] == [
            ({"prompt": 0}, "present"),
            ({"prompt": 1}, None),
        ]
    finally:
        tools.close()


async def test_root_output_uses_the_returned_array_and_links_to_the_report(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader = ViewerReader(cast(Database, None), stale_after=timedelta(), scope=JobScope.all())

    async def find() -> str:
        return VIEWER

    tools = JobInspector(reader, build_schema(), find)
    level: dict[str, str | None] = {"resultCid": "report-array"}
    monkeypatch.setattr(tools, "_resolve_workflow", AsyncMock(return_value=("/root", level, {})))
    value = base64.b64encode(codec.encode("report")).decode()
    page = AsyncMock(
        return_value={
            "type": {"dims": []},
            "total": 1,
            "hasMore": False,
            "rows": [{"key": [], "value": value}],
        }
    )
    monkeypatch.setattr(tools.outputs, "page", page)
    try:
        output = await tools.read_step_output(JOB, "/")
        assert output["rows"] == [
            {"keys": {}, "value": "report", "link": f"{VIEWER}#job={JOB}&p=(/.output)"}
        ]
        assert page.await_args is not None
        assert page.await_args.args[0] == {"cid": "report-array", "selection": {}}

        page.return_value = {"type": {"dims": []}, "total": 0, "hasMore": False, "rows": []}
        assert await tools.read_step_output(JOB, "/") == {"total": 0, "has_more": False, "rows": []}
        level["resultCid"] = None
        with pytest.raises(JobInspectorError, match="no recorded return"):
            await tools.read_step_output(JOB, "/")
        assert page.await_count == 2
    finally:
        tools.close()


async def test_root_output_pages_and_filters_a_keyed_return(
    database: Database,
) -> None:
    async with tools_of_a_job(database) as (tools, job):
        page = await tools.read_step_output(
            job, "/", {"model": "b"}, filters=[{"contains": "b answers"}], offset=1, limit=1
        )
        [row] = page["rows"]
        assert page["has_more"]
        assert row == {
            "keys": {"model": "b", "prompt": "x"},
            "value": "b answers x. ",
            "link": f"{VIEWER}#job={job}&p=(/.output,model=b,prompt=x)",
        }


async def test_code_links_bind_the_containing_workflow_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader = ViewerReader(cast(Database, None), stale_after=timedelta(), scope=JobScope.all())

    async def find() -> str:
        return VIEWER

    source = RepoSource(file="experiment.py", symbol="answer", start_line=2, end_line=2)
    version = dataclasses.replace(TEST_CODE_VERSION, functions=frozendict({"answer": source}))
    read_file = AsyncMock(return_value=b"# intro\nanswer = 42\n")
    tools = JobInspector(reader, build_schema(), find, read_committed_file=read_file)
    root_level = {
        "nodes": [
            {
                "name": "per_model",
                "kind": "run_child_workflow",
                "identity": "child-node",
                "mapOver": ["model"],
                "replicaDims": [],
            }
        ]
    }
    child_level = {
        "codeVersion": version.content_id().cid_str(),
        "nodes": [{"name": "answer", "params": {"step_name": "answer"}}],
    }
    query = AsyncMock(return_value={"runPage": {"items": [{"childPathname": "/root/child"}]}})
    monkeypatch.setattr(tools, "_root", AsyncMock(return_value="/root"))
    monkeypatch.setattr(tools, "_level", AsyncMock(side_effect=[root_level, child_level]))
    monkeypatch.setattr(tools, "_query", query)
    monkeypatch.setattr(reader.entities, "load", AsyncMock(return_value=version))
    try:
        found = await tools.read_step_code(JOB, "/per_model/answer", {"model": "b", "prompt": "x"})
        assert query.await_args is not None
        assert query.await_args.kwargs["selection"] == {"model": "b"}
        assert found["link"] == f"{VIEWER}#job={JOB}&p=code(/per_model/answer,model=b)"
        assert found["code"] == "answer = 42"
        read_file.assert_awaited_once_with(version.commit, source.file)
    finally:
        tools.close()


async def test_a_step_panel_field_path_is_read_through_references() -> None:
    tools = JobInspector(
        cast(ViewerReader, MagicMock()), build_schema(), AsyncMock(return_value=VIEWER)
    )
    step = StepNode(
        "/root", {"identity": "n1", "mapOver": [], "replicaDims": []}, ("summary",), None, {}
    )
    output = {
        "game": {"/": "bafyreigame"},
        "title": "A game",
        "games": [{"/": "bafyreione"}],
        "blob": {"/": {"bytes": "AAEC"}},
    }
    tools._query = AsyncMock(return_value={"outputPage": {"rows": [{"valueJson": output}]}})  # type: ignore[method-assign]
    game = {"$type": "local.Game.v1", "events": [{"seq": 1}], "title": "A game"}
    tools._load = AsyncMock(return_value=game)  # type: ignore[method-assign]

    async def shown(path: tuple[str, ...]) -> object:
        return await tools._value_at_field_path(JOB, step, {}, path)  # pyright: ignore[reportPrivateUsage]

    # A path that ends at a reference returns the reference; one past it goes on in the entity.
    assert await shown(("output", "game")) == {"/": "bafyreigame"}
    assert await shown(("output", "games", "0")) == {"/": "bafyreione"}
    assert await shown(("output", "game", "events")) == [{"seq": 1}]
    assert await shown(("output", "title")) == "A game"
    # Bytes look like a reference in DAG-JSON, but are not one: no entity is loaded.
    assert await shown(("output", "blob")) == {"/": {"bytes": "AAEC"}}
    assert tools._load.await_count == 1
    # A field that is not there is refused, with what is there.
    with pytest.raises(
        JobInspectorError, match="^.output has no nothing: its fields are blob, game, games, title$"
    ):
        await shown(("output", "nothing"))
    with pytest.raises(
        JobInspectorError, match="^.output.game has no output: its fields are events, title$"
    ):
        await shown(("output", "game", "output"))
    with pytest.raises(JobInspectorError, match="list of 1 item"):
        await shown(("output", "games", "3"))
    # A path that does not start at the output is not read.
    assert await shown(("input", "game")) is _NOT_READ
    tools.close()


# ---- the fxtr commands that read jobs ----


def opener(client: LocalProjectClient) -> cli.OpenClient:
    """How a command gets ``client``, which a test has opened already."""

    @asynccontextmanager
    async def open_client(
        project: Path | None,
        *,
        verify_environment: bool,
        workers: int = 1,
        max_concurrency: int | None = None,
    ) -> AsyncIterator[LocalProjectClient]:
        yield client

    return open_client


async def run_fxtr(
    client: LocalProjectClient, capsys: pytest.CaptureFixture[str], *argv: str
) -> tuple[int, str, str]:
    """Run ``fxtr argv`` against ``client``: the exit status, stdout, and stderr."""
    capsys.readouterr()
    status = await cli.main(argv, open_client=opener(client))
    captured = capsys.readouterr()
    return status, captured.out, captured.err


async def test_commands_read_a_job_by_step_path_and_keys(
    database: Database, capsys: pytest.CaptureFixture[str]
) -> None:
    async with a_job(database) as (client, job):
        status, out, _ = await run_fxtr(client, capsys, "jobs", "list", "--json")
        assert status == 0
        [listed] = json.loads(out)["jobs"]
        assert (listed["id"], listed["workflow"], listed["state"]) == (job, WORKFLOW, "succeeded")
        _, out, _ = await run_fxtr(client, capsys, "jobs", "list", "--workflow", WORKFLOW)
        assert out.startswith(job)
        _, out, _ = await run_fxtr(client, capsys, "jobs", "list", "--workflow", "nothing")
        assert out == ""

        _, out, _ = await run_fxtr(
            client, capsys, "jobs", "steps", job, "/per_model", "--key", "model=a"
        )
        [listed_step] = json.loads(out)["steps"]
        assert listed_step["path"] == "/per_model/answer"

        # The long answer comes back whole: a command's output is not cut.
        status, out, _ = await run_fxtr(
            client, capsys, "jobs", "output", job, "/per_model/answer", "--key", "model=b"
        )
        assert status == 0
        page = json.loads(out)
        assert {row["keys"]["prompt"] for row in page["rows"]} == {"x", "y", "long"}
        _, out, _ = await run_fxtr(
            client,
            capsys,
            *("jobs", "output", job, "/per_model/answer", "--key", "model=b"),
            *("--contains", "prompt=y", "--contains", "=b answers"),
        )
        assert [row["keys"] for row in json.loads(out)["rows"]] == [{"prompt": "y"}]

        _, out, _ = await run_fxtr(
            client,
            capsys,
            *("jobs", "invocation", job, "/per_model/answer"),
            *("--key", "model=a", "--key", "prompt=x"),
        )
        invocation = json.loads(out)
        assert invocation["logs"] == ["answering x"]

        _, out, _ = await run_fxtr(
            client,
            capsys,
            "entities",
            "show",
            invocation["output"]["cid"],
            "--field-path",
            ".rows[0][0]",
        )
        assert json.loads(out)["value"] == "a answers x. "


async def test_commands_refuse_what_the_job_does_not_have(
    database: Database, capsys: pytest.CaptureFixture[str]
) -> None:
    async with a_job(database) as (client, job):
        status, out, err = await run_fxtr(client, capsys, "jobs", "steps", job, "/per_model")
        assert (status, out) == (2, "")
        assert "give keys for ['model']" in err
        status, _, err = await run_fxtr(client, capsys, "jobs", "steps", "801488ae")
        assert status == 2 and "not a job id" in err
        status, _, err = await run_fxtr(
            client, capsys, "jobs", "invocation", job, "/per_model/answer", "--key", "model"
        )
        assert status == 2 and "a key is DIM=VALUE" in err
        status, _, err = await run_fxtr(client, capsys, "jobs", "link", job, "{not json")
        assert status == 2 and "PANELS is not JSON" in err


async def test_a_link_names_the_viewer_before_it_runs(
    database: Database, capsys: pytest.CaptureFixture[str]
) -> None:
    async with a_job(database) as (client, job):
        status, out, err = await run_fxtr(
            client,
            capsys,
            *("jobs", "link", job),
            '{"step_path": "/per_model/answer", "keys": {"model": "a", "prompt": "x"}}',
        )
        assert status == 0
        assert json.loads(out)["url"] == (
            f"{DEFAULT_VIEWER_URL}#job={job}&p=(/per_model/answer,model=a,prompt=x)"
        )
        assert "no viewer is running for this project" in err
        # Opening the link needs a running viewer.
        status, _, err = await run_fxtr(client, capsys, "jobs", "open", json.loads(out)["url"])
        assert status == 2 and "start this project's viewer" in err


def test_a_key_is_json_when_it_parses_as_json() -> None:
    keys = cli._keys(["prompt=3", "model=sonnet", 'run="341894"'])  # pyright: ignore[reportPrivateUsage]
    assert keys == {"prompt": 3, "model": "sonnet", "run": "341894"}
    contains = [cli._contains(t) for t in ("prompt=y", ".verdict=yes", "=all")]  # pyright: ignore[reportPrivateUsage]
    assert contains == [
        {"dim": "prompt", "contains": "y"},
        {"field_path": ".verdict", "contains": "yes"},
        {"field_path": "", "contains": "all"},
    ]


# ---- citations: the place an address names must exist ----


def rows_only(array: Array[Any], address: str) -> str | None:
    """A stand-in for a citation format's ``address_problem``: an array is cited by a row,
    ``row N``."""
    count = len(array.raw_rows)
    if address.startswith("row ") and address[4:].isdigit() and int(address[4:]) < count:
        return None
    return f"the array has {count} row(s), numbered from row 0"


def rows_format() -> SimpleNamespace:
    """A project's citation format that cites the rows of an array, as ``row N``."""
    return SimpleNamespace(
        name="rows",
        viewer_params=lambda address: {"row": int(address[4:])} if address[4:].isdigit() else None,
        address_problem=rows_only,
        entity_to_prompt_text={Array: lambda array: "\n".join(map(str, array.raw_rows))},
        entity_instructions={Array: "Each line is one row."},
    )


@asynccontextmanager
async def inspector_with_formats(
    database: Database, *formats: SimpleNamespace
) -> AsyncIterator[tuple[JobInspector, str, str]]:
    """An inspector of a job whose citation formats are ``formats``, the job, and the cid of
    one of its arrays."""
    async with tools_of_a_job(database) as (tools, job):
        found: dict[str, Any] = {fmt.name: fmt for fmt in formats}
        tools.list_citation_formats = lambda: found
        invocation = await tools.read_invocation(
            job, "/per_model/answer", {"model": "a", "prompt": "x"}
        )
        yield tools, job, invocation["output"]["cid"]


async def test_a_link_is_made_only_to_a_place_that_exists(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    fmt = rows_format()
    async with inspector_with_formats(database, fmt) as (tools, job, cid):
        # The format is chosen by the array's type, with no name in the panel.
        made = await tools.make_viewer_link(job, [{"cid": cid, "address_in_entity": "row 0"}])
        assert made["addresses"] == [f"(cid:{cid},row=0)"]
        assert "notes" not in made
        with pytest.raises(JobInspectorError, match="has 1 row"):
            await tools.make_viewer_link(job, [{"cid": cid, "address_in_entity": "row 7"}])
        # Named, it is the same format.
        named = {"cid": cid, "address_in_entity": "row 0", "citation_format": "rows"}
        assert (await tools.make_viewer_link(job, [named]))["addresses"] == made["addresses"]
        with pytest.raises(JobInspectorError, match="no citation format 'lines'"):
            await tools.make_viewer_link(job, [{**named, "citation_format": "lines"}])

        # Several citations of one entity read it once.
        loads = AsyncMock(wraps=tools._load)  # pyright: ignore[reportPrivateUsage]
        monkeypatch.setattr(tools, "_load", loads)
        await tools.make_viewer_link(
            job, [{"cid": cid, "address_in_entity": "row 0"} for _ in range(3)]
        )
        # One read for the citations, and one for each panel's own lookup.
        assert loads.await_count == 4

        # A format with no check links unchecked, and says so.
        fmt.address_problem = None
        unchecked = await tools.make_viewer_link(job, [{"cid": cid, "address_in_entity": "row 7"}])
        assert "row 7 was not checked" in unchecked["notes"][0]
        # A format that cannot place an address links the whole entity, and says so.
        fmt.viewer_params = None
        whole = await tools.make_viewer_link(job, [{"cid": cid, "address_in_entity": "row 0"}])
        assert whole["addresses"] == [f"(cid:{cid})"]
        assert "opens the whole entity" in whole["notes"][-1]


async def test_an_address_no_format_can_check_is_refused(database: Database) -> None:
    async with inspector_with_formats(database) as (tools, job, cid):
        with pytest.raises(JobInspectorError, match="no citation format cites a"):
            await tools.make_viewer_link(job, [{"cid": cid, "address_in_entity": "B9L9"}])
        # Without the address, the entity links, with no selector.
        made = await tools.make_viewer_link(job, [{"cid": cid}])
        assert made["addresses"] == [f"(cid:{cid})"]


async def test_a_failing_format_is_refused_with_its_failure(database: Database) -> None:
    fmt = rows_format()
    async with inspector_with_formats(database, fmt) as (tools, job, cid):

        def broken(entity: object, address: str) -> str | None:
            raise RuntimeError("the check broke")

        fmt.address_problem = broken
        with pytest.raises(JobInspectorError, match="failed to check row 0.*the check broke"):
            await tools.make_viewer_link(job, [{"cid": cid, "address_in_entity": "row 0"}])
        fmt.address_problem = rows_only
        fmt.viewer_params = lambda address: 1 / 0
        with pytest.raises(JobInspectorError, match="failed to place row 0"):
            await tools.make_viewer_link(job, [{"cid": cid, "address_in_entity": "row 0"}])


async def test_two_formats_for_one_type_must_be_named(database: Database) -> None:
    first, second = rows_format(), rows_format()
    second.name = "other_rows"
    async with inspector_with_formats(database, first, second) as (tools, job, cid):
        with pytest.raises(JobInspectorError, match="'other_rows', 'rows'.*citation_format"):
            await tools.make_viewer_link(job, [{"cid": cid, "address_in_entity": "row 0"}])
        panel = {"cid": cid, "address_in_entity": "row 0", "citation_format": "other_rows"}
        await tools.make_viewer_link(job, [panel])


async def test_a_step_panel_is_checked_against_the_entity_at_its_field_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tools = JobInspector(
        cast(ViewerReader, MagicMock()), build_schema(), AsyncMock(return_value=VIEWER)
    )
    step = StepNode(
        "/root", {"identity": "n1", "mapOver": [], "replicaDims": []}, ("summary",), None, {}
    )
    monkeypatch.setattr(tools, "_step", AsyncMock(return_value=step))
    output = {"run": {"/": "bafyreirun"}, "runs": [{"/": "bafyreione"}], "title": "A run"}
    monkeypatch.setattr(
        tools, "_query", AsyncMock(return_value={"outputPage": {"rows": [{"valueJson": output}]}})
    )
    cite = AsyncMock(return_value={"selector": {"message": 1, "lines": [2, 2]}})
    monkeypatch.setattr(tools, "_cite", cite)
    panel = {"step_path": "/summary", "field_path": ".output.run", "address_in_entity": "B1L2"}
    made = await tools.make_viewer_link(JOB, [panel])
    assert cite.await_args is not None and cite.await_args.args[:2] == ("bafyreirun", "B1L2")
    assert "selector=" in made["addresses"][0]
    # One item of a list of references is one entity; plain data and a list are not.
    await tools.make_viewer_link(JOB, [{**panel, "field_path": ".output.runs[0]"}])
    assert cite.await_args.args[0] == "bafyreione"
    for field_path in (".output.title", ".output.runs", ".output"):
        with pytest.raises(JobInspectorError, match="shows no single entity"):
            await tools.make_viewer_link(JOB, [{**panel, "field_path": field_path}])
    tools.close()


async def test_prompt_text_is_written_by_the_format_that_cites_it(
    database: Database, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fmt = rows_format()
    monkeypatch.setattr(job_inspector, "find_citation_formats", lambda modules: {fmt.name: fmt})
    async with a_job(database) as (client, job):
        _, out, _ = await run_fxtr(
            client,
            capsys,
            *("jobs", "invocation", job, "/per_model/answer"),
            *("--key", "model=a", "--key", "prompt=x"),
        )
        cid = json.loads(out)["output"]["cid"]
        status, out, err = await run_fxtr(
            client, capsys, "entities", "show", cid, "--as-prompt-text"
        )
        assert status == 0
        assert out.startswith("Each line is one row.\n\n")
        assert "citation_format: rows" in err
        status, _, err = await run_fxtr(
            client, capsys, "jobs", "link", job, f'{{"cid": "{cid}", "address_in_entity": "row 5"}}'
        )
        assert status == 2 and "has 1 row(s)" in err


async def test_formats_that_cannot_be_found_stop_only_citations(database: Database) -> None:
    async with tools_of_a_job(database) as (tools, job):

        def clash() -> dict[str, Any]:
            raise CitationFormatError("two citation formats are named 'rows'")

        tools.list_citation_formats = clash
        # Reading the job needs no format.
        assert (await tools.list_steps(job))["steps"]
        await tools.make_viewer_link(job, [{"step_path": "/per_model", "keys": {"model": "a"}}])
        invocation = await tools.read_invocation(
            job, "/per_model/answer", {"model": "a", "prompt": "x"}
        )
        # A citation does, and says why it cannot have one.
        cid = invocation["output"]["cid"]
        with pytest.raises(JobInspectorError, match="two citation formats"):
            await tools.make_viewer_link(job, [{"cid": cid, "address_in_entity": "row 0"}])
        with pytest.raises(JobInspectorError, match="two citation formats"):
            await tools.read_entity(cid, as_prompt_text=True)
