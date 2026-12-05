# fxtr changelog

## 0.5.0a0

- **Breaking:** removes `fxtr.runner.experimental`, including its multiplexed and remote
  worker APIs. Code that imported these APIs must change; run steps in separate processes
  with the supported `--workers` option instead (#475, #483).
- `fxtr run` and `fxtr resume` accept `--workers N` to run step bodies in separate Python
  processes, and `--max-concurrency N` to set the total number of concurrent steps. The same
  options are available through `open_local_client` and `launch_cli`. The default remains
  one process. Worker crashes fail their active steps and start a replacement; resume the
  job to retry failed work (#483).
- Search within a viewer panel with Command+F or Control+F, move between matches, and search
  text in collapsed transcript sections (#478).
- Transcript views distinguish the model's reasoning from the provider's summary, render
  code blocks and math, and open citations into reasoning lines. Update behaviors to
  0.1.0a0 for reasoning citations. Projects that vendor `fxtr-view-behaviors` should run
  `fxtr views vendor`, add `"temml": "0.14.0"` to the renderer package's dependencies,
  reinstall, and rebuild their bundle (#470, #473).
- The CLI can create hub projects backed by any HTTPS git remote and supply credentials
  for private repositories, when the hub supports these projects (#482).
- `launch_cli` accepts `root` to choose the workflow's cache root. The guides explain job
  records, sharing, and using collaborators' cached work and outputs (#496).
- Runner migration `0005` updates only the comment on `step_requests`; table structure and
  stored rows are unchanged, and the previous release can use the migrated database (#475).
  The core codec and entity-ID computation are unchanged.

## 0.4.0a0

This release includes the changes of 0.3.0a3, which was never published.

- **Breaking:** coding agents read jobs with `fxtr jobs` commands instead of an MCP server.
  `fxtr mcp` and `fxtr mcp add` are removed, `fxtr new` no longer writes `.mcp.json`, and the
  `mcp` dependency is gone from the `debug-web` extra. The new commands are `fxtr jobs steps`,
  `output`, `invocation`, `code`, `link`, and `open`, and `fxtr entities show`. Update the fxtr
  skill for your agent, and delete the `fxtr` server from a project's `.mcp.json` (#451).
- `fxtr jobs link` checks each citation against the cited entity before it makes a link, with the
  citation format's `address_problem`. fxtr finds a project's citation formats in the modules
  that `[tool.fxtr] modules` lists and in the `fxtr.citation_formats` entry points, and chooses
  one by the cited entity's type. This needs behaviors 0.0.1a10 or later (#451).
- The Postgres runner is faster on large mapped steps. Dependent steps start without a pause.
  Steps that are ready at once start in one transaction, and their loaded inputs are read in one
  query and shared in memory by all spawns. Workers take spawns from a queue, and a queued job is
  no longer re-read every 10 seconds (#348).
- The job picker opens with Command+J (#446). Inactive step cards hide zero running counts
  (#445). Spinners keep turning when reduce motion is on (#449).
- Moving between workflow levels in the viewer. Each level you show is an entry in the browser's
  history, so Back and Forward step between levels as well as jobs. The breadcrumbs show their
  nesting, and a double-click on one no longer drops the ones below it. Going to another level
  closes the browsing panels and keeps the pinned ones; Back brings them back. `[` closes the
  last panel, `]` reopens it, and Escape twice closes every browsing panel; the keyboard
  shortcuts help lists these keys (#369, #370, #375, #434).
- Every workflow card, whether the workflow is called once or mapped, has a button at the start
  of each row that goes into the workflow. A workflow card lists its invocations while its run
  has work left, and its data once the run is done, until you choose a mode (#372).
- A run card's head shows how many invocations are running, as in `43% · 3 running`, and the
  minimap's step rows end in the step icon (#373). A workflow invocation's panel draws its runs
  as their cards do, with their state and progress, and a run's name goes to its card in the
  trace (#374).
- The rows and entity cells of the table a workflow returns open the workflow's output, at the
  row's keys (#434).
- A viewer tab switches to a job you launch or resume only when auto-advance is on and the tab
  shows a job's root workflow with no panels, slices, or custom view. Otherwise a note offers
  the new job. Auto-advance is on by default (#366).
- The behaviors renderers' judge-conversation pane and answer view have expand all and collapse
  all buttons. If your project vendors `fxtr-view-behaviors`, run `fxtr views vendor` and
  rebuild the bundle to get them; no dependencies change (#368).
- The job picker stays responsive while the pointer crosses many jobs: its preview waits for the
  pointer to rest before it switches (#371).
- The stored encoding, entity IDs, and runner database schema are unchanged.

## 0.3.0a2

- Run `fxtr mcp` to let an agent read a local project's jobs, outputs, logs, and transcripts,
  and link to the exact evidence in the viewer. `fxtr mcp add` sets up an existing project,
  and `fxtr new` writes the MCP configuration for a new one (#426).
- The viewer formats JSON strings and highlights code in tool arguments, tool results, and
  text entities. If your project vendors `fxtr-view-behaviors`, run `fxtr views vendor`,
  add `"shiki": "4.6.0"` to the renderer package's dependencies, reinstall, and rebuild
  the bundle (#426).
- The stored encoding, entity IDs, and runner database schema are unchanged. MCP uses a new
  DAG-JSON representation to return stored values as JSON (#426).

## 0.3.0a1

- A hub project is private or public, and its visibility covers every job in it; a job has no
  visibility of its own. `fxtr hub visibility LEVEL` sets the remote's project to `private` or
  `public`, and only a project admin can change it. `fxtr push --visibility` is removed, and
  `fxtr hub visibility` no longer takes a job. In Python, `push_job` and `Remote.push` no longer
  take `visibility`, `PushedJob.visibility` is removed, and `PROJECT_VISIBILITIES` replaces
  `JOB_VISIBILITIES`. fxtr 0.2.0a1's `fxtr hub visibility` doesn't work with the hub, so upgrade
  to change a project's visibility (#342).
- The database schema, the codec, and entity IDs are unchanged.
- The viewer works with graphql-core 3.2.14. The `debug-web` extra now requires
  `graphql-core>=3.2,<3.2.14`: with 3.2.14, every enum sent as a query variable, such as the
  viewer's sort direction, failed (#335).
- Open a workflow's trace from its card. Each row of a workflow that runs once per key starts
  with a button that opens its invocation's trace, and a workflow called once has
  "open workflow trace" in its card's header. Double-clicking a row opens the trace in the data
  table too. The invocation panel's button is now "Open workflow trace" (#344).
- Viewer links. A link to a step's panel opens on the trace of the workflow that step is in,
  scrolled to its card, so `w` and `card` are needed only to show something else. A link with
  the experiment's readme or a page open keeps that panel, and a link's card near the end of a
  long trace stays in place while the trace loads (#315).
- A box in a panel that scrolls sideways, such as a wide table or a code block, takes a sideways
  scroll before the viewer's columns slide (#347).
- The viewer's theme setting, and a hosted job's renderer notice, are at the foot of the rail
  (#337).
- The behaviors renderers (`fxtr-view-behaviors`) show a judgment while its step makes it: the
  judge's answers so far, and the attempt it is on in the run's table (#336). In a judgment's
  panel, an answer key's description card shows whole near the bottom of a pane (#339).

## 0.2.0a1

- Push and pull jobs. `fxtr push` and `fxtr pull` move a job's record to and from a remote, a fxtr
  hub or an OCI registry (the new `oci` extra). `fxtr remote` and `fxtr hub login` set remotes up.
  Job records now carry their settled execution history (record format v0.2); fxtr still imports
  v0.1 record files. `fxtr jobs import --replace` and `fxtr jobs list --limit N` are new (#289).
- This release changes the database schema. Migrations now manage the runner's tables, and fxtr
  upgrades a database in place when it first opens it: it adds the tables `attempt_previews` and
  `job_entities`, and the column `job_attempt_provenance.from_other_job`. fxtr 0.2.0a0 still works
  on the upgraded tables. The codec and entity IDs are unchanged (#285, #289).
- Step previews. A step can publish its result in progress with `ctx.preview(...)`, and the viewer
  shows it while the step runs. `Partial[T]` holds a tagged dataclass value that is still being
  produced (#284, #285).
- The viewer's job picker groups jobs by branch and commit, with starred jobs and a preview of
  each job. The viewer keeps its state in the URL (#303, #318, #322).
- Judgment and citation views for behaviors' judges, laid out like the conversation views. A step
  that finished after its job stopped, or without its job taking the result, shows its result
  (#299, #309, #311, #328).
- The runner's cost per invocation stays flat as a job grows (#301).

## 0.2.0a0

- Rebuild custom renderer bundles for view API 4. After upgrading an installed fxtr, run
  `uv run fxtr views vendor`, run `pnpm install` in the renderer package, then run
  `uv run fxtr views build`. In TypeScript, `LinkTo` and `EntityLinkProps` now take the view
  declaration type, such as `LinkTo<typeof detailView>`. Renderers that read parameters should
  narrow JSON values to the types they expect (#261, #288).
- Entity links can pass JSON parameters to a view. For example, a link to a rollout or
  transcript can open its conversation view at a specific message (#288).
- Viewer links can open pages and explain why a target could not be opened. In the flowchart,
  `=` and `-` zoom and `0` fits the whole graph (#283).
- Installs use DuckDB `>=1.5.0,<2.0` to preserve array query behavior for integer division by
  zero and parameterized SQL (#291).

## 0.1.0a0

- Hierarchical viewer panels, linked custom detail views and pages, invocation tables and detail
  panels, and updated renderer guidance (#243).
- Content-only entity IDs; the storage-ID and inline-ID APIs are removed (#259).
- Dataclass entities check on store that their serialized data loads back reproducibly (#244).
- Batched runner and viewer reads and writes, linear status queries when planner statistics are
  missing, and rendering of behaviors' v2 rollouts (#229, #241, #230, #235).
