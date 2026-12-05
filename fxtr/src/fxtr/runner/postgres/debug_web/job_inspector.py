"""Read a local project's jobs, and make viewer links that cite what was read.

:class:`JobInspector` answers questions about a project's jobs: their steps, invocations,
outputs, stored entities, and code. It reads through the viewer's own GraphQL resolvers and
``ViewerReader``, so it shows exactly what the viewer may show (:mod:`.scope`). Two front ends
The ``fxtr jobs`` and ``fxtr entities`` read commands (:mod:`fxtr.project.cli`) open it with
:func:`open_job_inspector`, and print each answer as JSON. People and coding agents run them.

A step is named by its **step path** from the root workflow (``/outer/judge``). An invocation is
named by its **keys**: the values of the dims of the mapped workflows on the way and of the step
(``{"model": "sonnet", "prompt": 3}``). The inspector turns these into the runner's pathnames and
node ids, which a caller never sees.

Every method reads, except ``open_in_viewer``, which changes only what the user's open viewer
page shows. Every answer comes back whole: a caller sends a large one to a file itself.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import anyio.to_thread
from graphql import GraphQLSchema

from fxtr.core import codec
from fxtr.core.codec import DagJsonValue
from fxtr.core.entity_data import EntityID, cid_from_str
from fxtr.project.citation_formats import (
    CitationFormat,
    CitationFormatError,
    citation_format_for_type,
    cited_class,
    entity_prompt_text_writers,
    find_citation_formats,
)
from fxtr.project.code_version import CodeVersion, RepoSource
from fxtr.project.viewer import (
    DEFAULT_VIEWER_URL,
    announce_job,
    browser_disabled,
    find_viewer,
    open_job,
    recorded_viewer,
)
from fxtr.runner.postgres.debug_web.output import OutputStore
from fxtr.runner.postgres.debug_web.reader import ViewerReader
from fxtr.runner.postgres.debug_web.viewer_links import (
    AddressError,
    Panel,
    format_address,
    format_field_path,
    format_fragment,
    parse_field_path,
)

if TYPE_CHECKING:
    from fxtr.runner.postgres.client import LocalProjectClient


class JobInspectorError(ValueError):
    """A request that :class:`JobInspector` cannot answer. The request names no step, keys, run,
    or entity that the project's jobs have, or a link is malformed. The message says what to
    fix."""


@dataclass(frozen=True)
class StepNode:
    """A step found by its step path, in the invocation of its workflow the keys pick.

    Attributes:
        pathname: The runner's pathname of the workflow invocation the step is in.
        node: The step's node, as ``levelOverview`` gives it.
        steps: The step path's names.
        code_version: The cid of the code version the workflow invocation ran, if it ran.
        workflow_keys: Dimension values used to reach the step's containing workflows.
    """

    pathname: str
    node: dict[str, Any]
    steps: tuple[str, ...]
    code_version: str | None
    workflow_keys: dict[str, Any]

    @property
    def dims(self) -> list[str]:
        """The dims the step is mapped or replicated over: what an invocation's keys bind."""
        return [*self.node["mapOver"], *self.node["replicaDims"]]


@dataclass
class JobInspector:
    """Reads a project's jobs by step path, keys, and cid, and makes viewer links to what it
    read.

    Attributes:
        reader: What the inspector may read, and how.
        schema: The viewer's executable GraphQL schema (:func:`.app.build_schema`).
        find_viewer_url: Find the project's running viewer, or return None.
        read_committed_file: A file of the project's repository at a commit (``commit``, ``path``),
            or None where there is no checkout.
        announce_viewer_link: Send the job ID and URL fragment to the viewer's open pages.
            The callback takes the viewer's base URL, the job ID, and the URL fragment.
            The callback returns the listener count, or None when the announcement fails.
        default_viewer_url: The viewer URL that links use when no viewer runs. A link made then
            opens once the project's viewer starts at this URL. If it is None, such a link is
            only the part after ``#``.
        list_citation_formats: List the citation formats that check and place citations, and
            write entities as labelled text
            (:func:`fxtr.project.citation_formats.find_citation_formats`).
            The inspector calls it once, when it first needs a format, so that a project whose
            formats cannot be found can still read its jobs.
    """

    reader: ViewerReader
    schema: GraphQLSchema
    find_viewer_url: Callable[[], Awaitable[str | None]]
    read_committed_file: Callable[[str, str], Awaitable[bytes | None]] | None = None
    announce_viewer_link: Callable[[str, str, str], Awaitable[int | None]] | None = None
    default_viewer_url: str | None = None
    list_citation_formats: Callable[[], Mapping[str, CitationFormat]] = dict
    outputs: OutputStore = field(init=False)
    _found_formats: Mapping[str, CitationFormat] | None = field(init=False, default=None)

    def __post_init__(self) -> None:
        self.outputs = OutputStore(self.reader.database, self.reader.scope)

    def close(self) -> None:
        """Release the output cache."""
        self.outputs.close()

    # ---- reading through the viewer's resolvers ----

    async def _query(self, query: str, **variables: Any) -> dict[str, Any]:
        from ariadne import graphql

        _, result = await graphql(
            self.schema,
            {"query": query, "variables": variables},
            context_value={"reader": self.reader, "outputs": self.outputs},
        )
        if result.get("errors"):
            raise JobInspectorError("; ".join(error["message"] for error in result["errors"]))
        return result["data"]

    async def _root(self, job: str) -> str:
        found = await self._query("query($id: ID!) { jobSummary(id: $id) { root } }", id=job)
        if found["jobSummary"] is None:
            raise JobInspectorError(f"there is no job {job}: `fxtr jobs list` lists the jobs")
        return found["jobSummary"]["root"]

    async def _level(self, job: str, pathname: str) -> dict[str, Any]:
        found = await self._query(
            """query($job: ID!, $pathname: String!) {
               levelOverview(jobId: $job, pathname: $pathname) {
                 workflowName state codeVersion resultCid
                 nodes { identity kind name params mapOver replicaDims
                         counts { queued running completed failed interrupted conflict stopped }
                         failures { typeName message count } } } }""",
            job=job,
            pathname=pathname,
        )
        if found["levelOverview"] is None:
            raise JobInspectorError(f"job {job} has not run {pathname} yet")
        return found["levelOverview"]

    async def _resolve_child_workflow(
        self,
        job: str,
        parent_pathname: str,
        node: dict[str, Any],
        keys: Mapping[str, Any],
        step_path: str,
    ) -> tuple[str, dict[str, Any]]:
        """Find a child workflow invocation.

        Args:
            job: The job ID.
            parent_pathname: The runner pathname of the workflow that calls the child.
            node: The child workflow step from the parent's level overview.
            keys: Dimension values by name.
            step_path: The child's step path from the root, used in errors.

        Returns:
            The child's runner pathname and the keys used to select the invocation.
        """
        dims = [*node["mapOver"], *node["replicaDims"]]
        missing = [dim for dim in dims if dim not in keys]
        if missing:
            raise JobInspectorError(
                f"{step_path} runs once per {', '.join(dims)}: give keys for {missing}"
            )
        selection = {dim: keys[dim] for dim in dims}
        found = await self._query(
            """query($job: ID!, $pathname: String!, $node: String!, $selection: JSON!) {
                 runPage(jobId: $job, pathname: $pathname, nodeId: $node, selection: $selection,
                         first: 1) { items { childPathname } } }""",
            job=job,
            pathname=parent_pathname,
            node=node["identity"],
            selection=selection,
        )
        items = found["runPage"]["items"]
        if not items or items[0]["childPathname"] is None:
            raise JobInspectorError(f"{step_path} has no run at {selection}")
        return items[0]["childPathname"], selection

    async def _resolve_workflow(
        self, job: str, steps: tuple[str, ...], keys: Mapping[str, Any]
    ) -> tuple[str, dict[str, Any], dict[str, Any]]:
        """Find the recorded workflow invocation selected by a step path and dimension values.

        Args:
            job: The job ID.
            steps: Workflow step names from the root. An empty tuple selects the root.
            keys: Dimension values by name.

        Returns:
            The runner pathname, GraphQL level overview, and keys used to reach the workflow.
        """
        pathname = await self._root(job)
        level = await self._level(job, pathname)
        bindings: dict[str, Any] = {}
        for depth, name in enumerate(steps):
            child_path = "/" + "/".join(steps[: depth + 1])
            node = _node_named(level, name, "/" + "/".join(steps[:depth]))
            if node["kind"] != "run_child_workflow":
                raise JobInspectorError(f"{child_path} is a step, not a workflow with steps inside")
            pathname, selection = await self._resolve_child_workflow(
                job, pathname, node, keys, child_path
            )
            bindings.update(selection)
            level = await self._level(job, pathname)
        return pathname, level, bindings

    async def _step(self, job: str, step_path: str, keys: Mapping[str, Any]) -> StepNode:
        names = _step_names(step_path)
        if not names:
            raise JobInspectorError("give the path of a step, such as /judge")
        pathname, level, bindings = await self._resolve_workflow(job, names[:-1], keys)
        node = _node_named(level, names[-1], "/" + "/".join(names[:-1]))
        return StepNode(pathname, node, names, level.get("codeVersion"), bindings)

    # ---- the reads ----

    async def list_steps(
        self, job: str, workflow_path: str = "/", keys: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        keys = keys or {}
        names = _step_names(workflow_path)
        _, level, bindings = await self._resolve_workflow(job, names, keys)
        steps = [
            {
                "path": "/" + "/".join([*names, node["name"]]),
                "kind": _STEP_KINDS.get(node["kind"], node["kind"]),
                "function": node["params"].get("step_name") or node["params"].get("workflow_name"),
                "dims": [*node["mapOver"], *node["replicaDims"]],
                "counts": {k: v for k, v in (node["counts"] or {}).items() if v},
                "failures": node["failures"] or [],
            }
            for node in level["nodes"]
            if node["name"] and node["kind"] in _STEP_KINDS
        ]
        answer: dict[str, Any] = {
            "workflow": level["workflowName"],
            "state": level["state"],
            "steps": steps,
            "link": await self._link(
                job, [], workflow=Panel(view="trace", steps=names, params=bindings)
            ),
        }
        if not names:
            found = await self._query(
                "query($id: ID!) { jobSummary(id: $id) { inputs { name cid single text } } }",
                id=job,
            )
            answer["inputs"] = found["jobSummary"]["inputs"]
        return answer

    async def read_step_output(
        self,
        job: str,
        step_path: str,
        keys: Mapping[str, Any] | None = None,
        filters: Sequence[Mapping[str, str]] | None = None,
        offset: int = 0,
        limit: int = 25,
    ) -> dict[str, Any]:
        keys = dict(keys or {})
        if step_path == "/":
            steps = ()
            _, level, _ = await self._resolve_workflow(job, steps, {})
            result = level["resultCid"]
            if result is None:
                raise JobInspectorError("the root workflow has no recorded return")
            source = {"cid": result, "selection": keys}
            field_path = ("output",)
        else:
            step = await self._step(job, step_path, keys)
            source = {
                "jobId": job,
                "pathname": step.pathname,
                "nodeId": step.node["identity"],
                "selection": {dim: keys[dim] for dim in step.dims if dim in keys},
            }
            steps = step.steps
            field_path = ()
        found = await self._query(
            """query(
                 $source: OutputSource!, $offset: Int!, $first: Int!, $filters: [ColumnFilter!]
               ) {
                 outputPage(source: $source, offset: $offset, first: $first, filters: $filters) {
                   type total hasMore rows { key valueJson } } }""",
            source=source,
            offset=max(offset, 0),
            first=limit,
            filters=[_column_filter(item) for item in filters or []],
        )
        page = found["outputPage"]
        dims = [name for name, _ in (page["type"] or {}).get("dims", [])]
        rows = []
        for row in page["rows"]:
            row_keys = dict(zip(dims, row["key"], strict=True))
            panel = Panel(steps=steps, field_path=field_path, params={**keys, **row_keys})
            link = await self._link(job, [panel])
            rows.append({"keys": row_keys, "value": row["valueJson"], "link": link})
        answer = {"total": page["total"], "has_more": page["hasMore"], "rows": rows}
        return answer

    async def read_invocation(
        self,
        job: str,
        step_path: str,
        keys: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        keys = dict(keys or {})
        step = await self._step(job, step_path, keys)
        where = "/" + "/".join(step.steps)
        missing = [dim for dim in step.dims if dim not in keys]
        if missing:
            raise JobInspectorError(
                f"{where} runs once per {', '.join(step.dims)}: give keys for {missing}"
            )
        selection = {dim: keys[dim] for dim in step.dims}
        found = await self._query(
            """query($job: ID!, $pathname: String!, $node: String!, $selection: JSON!) {
                 runPage(jobId: $job, pathname: $pathname, nodeId: $node, selection: $selection,
                         first: 1) {
                   items { key state childPathname stepCacheKey resultCid } } }""",
            job=job,
            pathname=step.pathname,
            node=step.node["identity"],
            selection=selection,
        )
        items = found["runPage"]["items"]
        if not items:
            raise JobInspectorError(f"{where} has no invocation at {selection}")
        spawn = items[0]
        answer: dict[str, Any] = {
            "step": where,
            "keys": selection,
            "state": spawn["state"],
            "link": await self._link(
                job, [Panel(view="invocation", steps=step.steps, params=keys)]
            ),
        }
        if spawn["childPathname"] is not None:
            answer["note"] = f"a workflow: `fxtr jobs steps {job} {where}` lists its steps"
            return answer
        pin = (
            await self._query(
                """query($job: ID!, $key: String!) { step(jobId: $job, cacheKey: $key) {
                     requestCid resultCid
                     attempt { state startedAt finishedAt error { typeName message traceback }
                               provenance { jobId commit } }
                     logs { message } } }""",
                job=job,
                key=spawn["stepCacheKey"],
            )
        )["step"]
        if pin is not None:
            attempt = pin["attempt"]
            answer["attempt"] = attempt
            answer["logs"] = [line["message"] for line in pin["logs"]]
            answer["request"] = await self._entity_json(pin["requestCid"], [])
        if spawn["resultCid"] is not None:
            answer["output"] = await self._entity_json(spawn["resultCid"], [])
        return answer

    async def read_entity(
        self,
        cid: str,
        field_path: str = "",
        as_prompt_text: bool = False,
        job: str | None = None,
    ) -> dict[str, Any]:
        if not as_prompt_text:
            try:
                parts = parse_field_path(field_path)
            except AddressError as exc:
                raise JobInspectorError(str(exc)) from None
            answer = await self._entity_json(cid, parts)
            if job is not None:
                answer["link"] = await self._link(job, [Panel(cid=cid, field_path=tuple(parts))])
            return answer
        stored = await self._load(cid)
        type_tag = stored.get("$type") if isinstance(stored, dict) else None
        if not isinstance(type_tag, str):
            raise JobInspectorError(f"{cid} is not an entity of a type, so it has no prompt text")
        # The format that cites the type writes it, so that the labels are the ones its
        # citations name. A type no format cites can still have prompt text from the entry
        # points, such as behaviors' TextEntity, with no labels to cite.
        try:
            fmt = citation_format_for_type(self._citation_formats(), type_tag)
        except CitationFormatError as exc:
            raise JobInspectorError(str(exc)) from None
        instructions = None
        if fmt is not None:
            entity_class = cited_class(fmt, type_tag)
            # citation_format_for_type returns only a format that cites the type.
            assert entity_class is not None
            write = fmt.entity_to_prompt_text[entity_class]
            instructions = fmt.entity_instructions.get(entity_class)
        else:
            writer = entity_prompt_text_writers().get(type_tag)
            if writer is None:
                raise JobInspectorError(
                    f"{type_tag} has no prompt text: no citation format cites it, and no"
                    " fxtr.entity_prompt_text entry point writes it"
                )
            entity_class, write = writer
        text = write(await self.reader.entities.load(_entity_id(cid), as_type=entity_class))
        answer: dict[str, Any] = {"cid": cid, "type": type_tag, "text": text}
        if fmt is not None:
            answer["citation_format"] = fmt.name
        if instructions is not None:
            answer["instructions"] = instructions
        if job is not None:
            answer["link"] = await self._link(job, [Panel(cid=cid)])
            answer["note"] = (
                f"to link a place in it, run `fxtr jobs link {job}` with the panel"
                f' {{"cid": "{cid}", "address_in_entity": <a label you read, with anchors>}}'
            )
        return answer

    async def read_step_code(
        self, job: str, step_path: str, keys: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        step = await self._step(job, step_path, dict(keys or {}))
        name = step.node["params"].get("step_name") or step.node["params"].get("workflow_name")
        if name is None or step.code_version is None:
            raise JobInspectorError(f"{'/' + '/'.join(step.steps)} has no recorded code")
        version = await self.reader.entities.load(
            _entity_id(step.code_version), as_type=CodeVersion
        )
        source = version.functions.get(name)
        if not isinstance(source, RepoSource):
            raise JobInspectorError(
                f"{name} is not in the project's repository at {version.commit}"
            )
        answer: dict[str, Any] = {
            "function": name,
            "commit": version.commit,
            "file": source.file,
            "start_line": source.start_line,
            "end_line": source.end_line,
            "link": await self._link(
                job, [Panel(view="code", steps=step.steps, params=step.workflow_keys)]
            ),
        }
        if self.read_committed_file is not None:
            contents = await self.read_committed_file(version.commit, source.file)
            if contents is not None:
                lines = contents.decode(errors="replace").splitlines()
                answer["code"] = "\n".join(lines[source.start_line - 1 : source.end_line])
        else:
            answer["note"] = f"read {source.file} at commit {version.commit} in the repository"
        return answer

    async def make_viewer_link(
        self, job: str, panels: Sequence[Mapping[str, Any]]
    ) -> dict[str, Any]:
        if not panels:
            raise JobInspectorError("give at least one panel")
        built: list[Panel] = []
        notes: list[str] = []
        loaded: dict[str, Any] = {}
        for raw in panels:
            panel, note = await self._panel(job, raw, loaded)
            built.append(panel)
            if note:
                notes.append(note)
        url = await self._link(job, built)
        answer: dict[str, Any] = {"url": url, "addresses": [format_address(p) for p in built]}
        if notes:
            answer["notes"] = notes
        return answer

    async def open_in_viewer(self, url: str) -> dict[str, Any]:
        if self.announce_viewer_link is None:
            raise JobInspectorError("no viewer runs here to open it in: give the user the link")
        base, _, fragment = url.partition("#")
        jobs = [
            part.removeprefix("job=") for part in fragment.split("&") if part.startswith("job=")
        ]
        try:
            (job,) = jobs
            canonical_job = str(uuid.UUID(job))
        except ValueError:
            raise JobInspectorError(
                "the link must name one job by its full id: make it with `fxtr jobs link`"
            ) from None
        if job != canonical_job or re.search(r"[\x00-\x20\x7f#]", fragment):
            raise JobInspectorError("the link is malformed: make it with `fxtr jobs link`")
        viewer = await self.find_viewer_url()
        if viewer is None:
            raise JobInspectorError(
                "start this project's viewer with `uv run fxtr view`, then open the link"
            )
        if base and base != viewer:
            raise JobInspectorError(
                "the link names a different viewer: make it again with `fxtr jobs link`"
            )
        listeners = await self.announce_viewer_link(viewer, job, fragment)
        if listeners:
            return {"opened": f"in {listeners} open viewer page(s)"}
        if listeners is None:
            raise JobInspectorError(
                "the project viewer could not open this job: check the link and viewer"
            )
        if browser_disabled():
            raise JobInspectorError("no viewer page is open and FXTR_NO_BROWSER is set")
        problem = await anyio.to_thread.run_sync(open_job, viewer, job, fragment)
        if problem is not None:
            raise JobInspectorError(f"could not open a browser tab for the viewer: {problem}")
        return {"opened": "in a new browser tab"}

    # ---- helpers ----

    async def _load(self, cid: str) -> Any:
        entity_id = _entity_id(cid)
        if not await self.reader.reachable([entity_id]):
            raise JobInspectorError(f"there is no entity {cid} in this project's jobs")
        stored = await self.reader.entities.load_raw_bytes(entity_id)
        if stored is None:
            raise JobInspectorError(f"there is no entity {cid} in this project's jobs")
        return codec.decode(stored[0])

    async def _cid_at(self, cid: str, field_parts: Sequence[str]) -> str | None:
        """The cid of the entity that a cid panel shows: ``cid`` itself, or the entity that a
        reference at its field path names. None when the field path holds no reference."""
        if not field_parts:
            return cid
        try:
            found = value_at(codec.to_dag_json(await self._load(cid)), field_parts)
        except AddressError as exc:
            raise JobInspectorError(str(exc)) from None
        if isinstance(found, dict) and _is_entity_reference(found):
            return str(found["/"])
        return None

    async def _cite(
        self,
        cid: str,
        address: str,
        format_name: str | None,
        loaded: dict[Any, Any],
        notes: list[str],
    ) -> dict[str, Any]:
        """Check a citation's address in its entity, and place it in the viewer.

        The entity's citation format does both (:func:`.citation_format_for_type`). Its
        ``address_problem`` checks the address, and its ``viewer_params`` places it.

        Args:
            cid: The cited entity's cid.
            address: The citation's ``address_in_entity``.
            format_name: The format the citation names, or None to choose one by the entity's
                type.
            loaded: What this link has read already, so that several citations of one entity
                read it once. This method adds to it.
            notes: The notes for the caller. This method adds to it when the address is not
                checked, or cannot be placed.

        Returns:
            The view params that open the entity at the address. Empty when the format cannot
            place it.

        Raises:
            JobInspectorError: If no format cites the entity's type, the address names a place
                the entity does not have, or the format fails.
        """
        if cid not in loaded:
            loaded[cid] = await self._load(cid)
        data = loaded[cid]
        type_tag = data.get("$type") if isinstance(data, dict) else None
        if not isinstance(type_tag, str):
            raise JobInspectorError(_NO_ENTITY.format(address=address))
        try:
            fmt = citation_format_for_type(self._citation_formats(), type_tag, format_name)
        except CitationFormatError as exc:
            raise JobInspectorError(str(exc)) from None
        if fmt is None:
            raise JobInspectorError(
                f"no citation format cites a {type_tag}, so {address} cannot be checked. Link"
                " the entity without address_in_entity and describe the place in the link's"
                " text, or define a citation format in a module of [tool.fxtr] modules"
            )
        if fmt.address_problem is None:
            notes.append(
                f"{address} was not checked: the citation format {fmt.name!r} has no"
                " address_problem"
            )
        else:
            entity_class = cited_class(fmt, type_tag)
            # citation_format_for_type returns only a format that cites the type.
            assert entity_class is not None
            if (cid, entity_class) not in loaded:
                try:
                    loader = _entity_id(cid).bind_type(entity_class).loader
                    loaded[cid, entity_class] = loader.convert(data)
                except Exception as exc:
                    raise JobInspectorError(
                        f"{cid} does not read as the {getattr(entity_class, '__name__', '?')} that"
                        f" the citation format {fmt.name!r} cites: {exc}"
                    ) from None
            try:
                problem = fmt.address_problem(loaded[cid, entity_class], address)
            except Exception as exc:
                raise JobInspectorError(
                    f"the citation format {fmt.name!r} failed to check {address}: {exc!r}"
                ) from None
            if problem is not None:
                raise JobInspectorError(
                    f"{address} is not a place in {cid}: {problem}. Read it again with"
                    f" `fxtr entities show {cid} --as-prompt-text`"
                )
        try:
            located = None if fmt.viewer_params is None else fmt.viewer_params(address)
        except Exception as exc:
            raise JobInspectorError(
                f"the citation format {fmt.name!r} failed to place {address}: {exc!r}"
            ) from None
        if located is None:
            notes.append(
                f"the viewer can't open {address} at its place: the link opens the whole"
                " entity, so write the address in the link's text"
            )
            return {}
        return dict(located)

    def _citation_formats(self) -> Mapping[str, CitationFormat]:
        if self._found_formats is None:
            self._found_formats = self.list_citation_formats()
        return self._found_formats

    async def _entity_json(self, cid: str, field_path: list[str]) -> dict[str, Any]:
        value = codec.to_dag_json(await self._load(cid))
        try:
            found = value_at(value, field_path)
        except AddressError as exc:
            raise JobInspectorError(str(exc)) from None
        type_tag = value.get("$type") if isinstance(value, dict) else None
        return {"cid": cid, "type": type_tag, "value": found}

    async def _panel(
        self, job: str, raw: Mapping[str, Any], loaded: dict[str, Any]
    ) -> tuple[Panel, str | None]:
        """One panel of a link, checked against the job.

        Args:
            job: The job's full id.
            raw: The panel as the caller gave it (see :meth:`make_viewer_link`).
            loaded: The entities that this link's checks loaded, by cid. A link with several
                citations of one entity loads it once.

        Returns:
            The panel, and a note for the caller, or None.

        Raises:
            JobInspectorError: If the panel names no step or entity that the job has, or its
                citation names a place that its entity does not have.
        """
        keys = dict(raw.get("keys") or {})
        params = {**keys, **dict(raw.get("params") or {})}
        try:
            field_parts = tuple(parse_field_path(raw.get("field_path") or ""))
        except AddressError as exc:
            raise JobInspectorError(str(exc)) from None
        notes: list[str] = []
        address = raw.get("address_in_entity") or None
        format_name = raw.get("citation_format") or None
        view = raw.get("view")
        if raw.get("experiment"):
            if address:
                raise JobInspectorError(_NO_ENTITY.format(address=address))
            return Panel(view="experiment_readme", has_location=False), None
        if raw.get("cid"):
            await self._load(raw["cid"])
            if address:
                cited = await self._cid_at(raw["cid"], field_parts)
                if cited is None:
                    raise JobInspectorError(_NO_ENTITY.format(address=address))
                params.update(await self._cite(cited, address, format_name, loaded, notes))
            panel = Panel(view=view, cid=raw["cid"], field_path=field_parts, params=params)
            return panel, _joined(notes)
        step_path = raw.get("code") or raw.get("step_path")
        if not step_path:
            raise JobInspectorError("a panel names a step_path, a cid, code, or experiment")
        if address and (raw.get("code") or not field_parts):
            raise JobInspectorError(_NO_ENTITY.format(address=address))
        step = await self._step(job, step_path, keys)
        view = "code" if raw.get("code") else view
        view_params = sorted(raw.get("params") or {})
        if field_parts and not raw.get("code"):
            shown = await self._value_at_field_path(job, step, keys, field_parts)
            if address:
                # The address is in the one entity that the field holds a reference to. Plain
                # data, or a value of several invocations, holds no entity to cite in.
                if not _is_entity_reference(shown):
                    raise JobInspectorError(_NO_ENTITY.format(address=address))
                params.update(await self._cite(shown["/"], address, format_name, loaded, notes))
            elif (
                shown is not _NOT_READ
                and not _is_entity_reference(shown)
                and view_params
                and view is None
            ):
                where = "." + ".".join(field_parts)
                notes.append(
                    f"the viewer ignores the params {', '.join(view_params)} here: {where} is not"
                    " an entity. To pass them to an entity's view, link the entity by its cid,"
                    " or at a field path that holds a reference to it"
                )
        note = _joined(notes)
        return Panel(view=view, steps=step.steps, field_path=field_parts, params=params), note

    async def _value_at_field_path(
        self, job: str, step: StepNode, keys: Mapping[str, Any], field_parts: Sequence[str]
    ) -> Any:
        """The value a step panel shows at its field path, in DAG-JSON form, read as the viewer
        reads it.

        At an entity reference on the way, this function loads the entity and goes on in its
        fields. A path that ends at a reference returns the reference.

        Args:
            job: The job's full id.
            step: The step the panel shows.
            keys: The panel's keys, which select the invocation.
            field_parts: The panel's field path, parsed.

        Returns:
            The value, or ``_NOT_READ`` when this function does not read it: the keys select more
            than one invocation, or the path does not start at ``output``.

        Raises:
            JobInspectorError: If the path names a field or item that is not there. The message
                lists what is there. The viewer closes a panel at such a path without a message,
                so the inspector refuses the link.
        """
        if not field_parts or field_parts[0] != "output":
            return _NOT_READ
        found = await self._query(
            """query($source: OutputSource!) {
                 outputPage(source: $source, offset: 0, first: 2) { rows { valueJson } } }""",
            source={
                "jobId": job,
                "pathname": step.pathname,
                "nodeId": step.node["identity"],
                "selection": {dim: keys[dim] for dim in step.dims if dim in keys},
            },
        )
        rows = found["outputPage"]["rows"]
        if len(rows) != 1:
            return _NOT_READ
        value: Any = rows[0]["valueJson"]
        # ``value_at`` stops at a reference; the viewer goes on into the entity, so this loop does.
        for depth, part in enumerate(field_parts[1:], start=1):
            if _is_entity_reference(value):
                value = codec.to_dag_json(await self._load(value["/"]))
            if isinstance(value, dict) and part in value and part != "$type":
                value = value[part]
            elif isinstance(value, list) and part.isdigit() and int(part) < len(value):
                value = value[int(part)]
            else:
                where = "." + ".".join(field_parts[:depth])
                if isinstance(value, dict):
                    there = ", ".join(sorted(key for key in value if key != "$type")) or "none"
                    what = f"its fields are {there}"
                elif isinstance(value, list):
                    what = f"it is a list of {len(value)} item(s)"
                else:
                    what = "it is not a map or a list"
                raise JobInspectorError(f"{where} has no {part}: {what}")
        return value

    async def _link(
        self, job: str, panels: Sequence[Panel], *, workflow: Panel | None = None
    ) -> str:
        fragment = format_fragment(job, panels, workflow=workflow)
        base = await self.find_viewer_url() or self.default_viewer_url
        return f"#{fragment}" if base is None else f"{base}#{fragment}"


_STEP_KINDS = {"run_step": "step", "run_child_workflow": "workflow"}

_NO_ENTITY = (
    "{address} names a place in an entity, but this panel shows no single entity to check it"
    " in. Link the entity by its cid, or set field_path to the field that holds its reference"
)
"""Why a panel's ``address_in_entity`` is refused when the panel shows no one entity."""


def _joined(notes: Sequence[str]) -> str | None:
    return ". ".join(notes) or None


_NOT_READ = object()
"""What ``JobInspector._value_at_field_path`` returns for a value it does not read."""


def _is_entity_reference(value: Any) -> bool:
    """Whether a DAG-JSON value is an entity reference, ``{"/": cid}``. DAG-JSON writes bytes as
    ``{"/": {"bytes": ...}}``, which is not one."""
    return isinstance(value, dict) and set(value) == {"/"} and isinstance(value["/"], str)


def value_at(value: DagJsonValue, field_path: Sequence[str]) -> DagJsonValue:
    """The part of ``value`` at a field path.

    Args:
        value: A value in DAG-JSON form.
        field_path: The path's parts (:func:`.viewer_links.parse_field_path`).

    Returns:
        The value at the path.

    Raises:
        AddressError: If the path names a field or item that ``value`` does not have.
    """
    for depth, part in enumerate(field_path):
        if isinstance(value, dict) and part in value and "/" not in value:
            value = value[part]
        elif isinstance(value, list) and part.isdigit() and int(part) < len(value):
            value = value[int(part)]
        else:
            where = format_field_path(field_path[:depth]) or "the value"
            raise AddressError(f"{where} has no {format_field_path([part])}")
    return value


def _step_names(path: str) -> tuple[str, ...]:
    if not path.startswith("/"):
        raise JobInspectorError(
            f"{path!r}: a step path starts at the root workflow, as /judge does"
        )
    return tuple(name for name in path.split("/") if name)


def _node_named(level: Mapping[str, Any], name: str, where: str) -> dict[str, Any]:
    for node in level["nodes"]:
        if node["name"] == name:
            return node
    named = sorted(
        node["name"] for node in level["nodes"] if node["name"] and node["kind"] in _STEP_KINDS
    )
    raise JobInspectorError(f"{where or '/'} has no step {name} (its steps: {', '.join(named)})")


_FIELD = re.compile(r"^\.([A-Za-z0-9_-]+)$")


def _column_filter(item: Mapping[str, str]) -> dict[str, str]:
    """A filter as the output page takes it: a dim's key (``key:<dim>``) or a field of the row's
    value (``value:<field>``), with the text the cell contains."""
    contains = str(item.get("contains", ""))
    if "dim" in item:
        return {"key": f"key:{item['dim']}", "text": contains}
    path = item.get("field_path", "")
    if path == "":
        return {"key": "value:", "text": contains}
    match = _FIELD.match(path)
    if match is None:
        raise JobInspectorError(f"filter on a top-level field (.name) or a dim, not {path!r}")
    return {"key": f"value:{match.group(1)}", "text": contains}


def _entity_id(cid: str) -> EntityID:
    try:
        return EntityID(cid=cid_from_str(cid))
    except ValueError:
        raise JobInspectorError(f"{cid!r} is not a cid") from None


@asynccontextmanager
async def open_job_inspector(
    client: LocalProjectClient,
) -> AsyncIterator[JobInspector]:
    """A :class:`JobInspector` of every job of a local project's client.

    Links point at the project's running viewer (``fxtr view``), found when each link is made, so
    a viewer started later is found too. When no viewer runs, a link uses the URL that the
    project's viewer used last, or fxtr's default viewer URL. ``open_in_viewer`` asks the running
    viewer's open pages to show a link. It opens a new browser tab when no page is open (unless
    ``FXTR_NO_BROWSER`` says not to).

    Args:
        client: An open client of the project.
    """
    from fxtr.runner.postgres.debug_web.app import build_schema
    from fxtr.runner.postgres.debug_web.scope import JobScope

    project = client.project
    reader = ViewerReader(client.database, stale_after=project.stale_after, scope=JobScope.all())

    async def find_viewer_url() -> str | None:
        return await anyio.to_thread.run_sync(find_viewer, project)

    async def read_committed_file(commit: str, path: str) -> bytes | None:
        return await client.environment.committed_file(project, commit, path)

    async def announce_viewer_link(viewer_url: str, job_id: str, fragment: str) -> int | None:
        return await anyio.to_thread.run_sync(announce_job, viewer_url, job_id, fragment)

    inspector = JobInspector(
        reader,
        build_schema(),
        find_viewer_url,
        read_committed_file,
        announce_viewer_link=announce_viewer_link,
        default_viewer_url=recorded_viewer(project) or DEFAULT_VIEWER_URL,
        list_citation_formats=lambda: find_citation_formats(project.modules),
    )
    try:
        yield inspector
    finally:
        inspector.close()


__all__ = [
    "JobInspector",
    "JobInspectorError",
    "open_job_inspector",
    "value_at",
]
