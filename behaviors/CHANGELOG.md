# behaviors changelog

## 0.1.0a0

- Supports fxtr 0.4 and 0.5 (`fxtr>=0.4.0a0,<0.6`). The lower bound is unchanged because
  these changes do not require a newer fxtr API. Use fxtr 0.5.0a0 for the updated viewer.
- **Breaking:** `ContentReasoning` now keeps the model's `reasoning` and the provider's
  `summary` separately, with a `redacted` flag. Replace `text` and `form` with these named
  arguments; supply `None` for an absent text. The stored type is `ContentReasoning.v3`.
  Old records are not migrated automatically; `upcast_content_reasoning_v2` converts old
  field mappings when adapting a loader to read v2 records. The changed fields and type tag
  change the content IDs of newly stored
  entities that contain reasoning; existing records are not rewritten (#470).
- **Breaking:** streaming consumers use `StreamReasoningTextDelta` and
  `StreamReasoningSummaryDelta` instead of `StreamReasoningDelta`.
  `StreamReasoningStart` takes `redacted` instead of `form` (#470).
- Provider codecs preserve both reasoning texts and their continuation state, including
  OpenAI Responses items that contain both reasoning and a summary. Chat previews and
  Docent conversions show the two texts separately (#470).
- Judges can read and cite reasoning and provider summaries with `R` line labels, separate
  from the existing `L` labels for answers and tool calls. The updated viewer opens and
  highlights these citations (#473).
- The SSE parser splits LF-only frames without regular expressions while preserving
  support for other newline styles (#471).
- No runner database migration or change to fxtr's core codec is included in this package.

## 0.0.1a10

- Requires fxtr 0.4.0a0 or later. fxtr 0.4.0a0 cannot load the citation format of behaviors
  0.0.1a9.
- `CustomFormat` takes `address_problem`, a check of one citation's address in one entity.
  `fxtr jobs link` runs it on a coding agent's citation before it makes a link.
  `AGENT_RUN_LINE_CITATION_FORMAT` sets it to the check its validator uses (#451).
- The agent-run line citation format's entry point is named `citations`, the format's own name
  (#451).
- `tool_uses_in` is exported from `behaviors.implementations.context_policies` (#448).
- The coverage table of the OpenAI Responses dialect is regenerated for openai 3.60.0 (#439).

## 0.0.1a9

- New line citations require text anchors and highlight the exact cited span in the viewer.
  Long or multiline tool arguments get their own citable lines. Older citations without
  anchors still highlight whole lines. A citation after a reformatted tool call can open at
  a different line with a rebuilt renderer (#426).
- fxtr's MCP tools can read behaviors transcripts as labeled evidence and turn line citations
  into viewer links. Citation validation also gives clearer feedback for malformed citations
  and incorrect evidence names (#426).
- Run tools in sandboxed environments on local Docker, Modal, SSH, or EC2 through the host
  interface (#355).
- Set `stream_in_generate=False` to use non-streaming model generation where supported (#365).
- Remove `DocentReadingStep`. Docent conversation conversion is still available (#362).

## 0.0.1a8

- Supports fxtr 0.2 and 0.3 (`fxtr>=0.2.0a1,<0.4`). The judgment preview renderers come with
  fxtr 0.3.0a1; with fxtr 0.2.0a1, a judge's preview shows with the default renderer.
- `judge` takes `preview`, such as a step's `context.preview`, and publishes the judgment so far
  as a `Partial[Judgment]`, so the viewer shows the judge's progress while its step runs. The
  preview leaves out each attempt's request; the judgment `judge` returns keeps them (#336).
- A retried model call emits `StreamRestart` before it waits to retry, so a consumer showing the
  reply drops the failed one during the wait (#336).

## 0.0.1a6

- Requires fxtr 0.2.0a1 (`fxtr>=0.2.0a1,<0.3`), for `Partial` and step previews.
- `ChatRolloutPreview` shows a chat rollout in the viewer while it runs, through a step's
  `ctx.preview`. `run_chat_rollout` reports how a rollout ended in a last event,
  `RolloutEndEvent` (#285).
- `behaviors.judging`: `judge` asks a model to assess entities and returns a `Judgment`, with
  checked citations into the entities it read (#299, #320).
- ModelAPI: dialect codecs translate requests and responses for each provider, with structured
  output, more consistent reasoning, and a log of what a translation could not keep. Requested
  cache TTLs are a lower bound on every provider (#313, #320, #326).

## 0.0.1a5

- Supports fxtr 0.1 and 0.2 (`fxtr>=0.1.0a0,<0.3`). With the fxtr 0.2 viewer, a link can open
  a rollout or transcript at a selected message (#288).
- The guides cover model-driven user simulators, checkpointing, model providers, and
  provider-specific sampling and caching options (#261).

## 0.0.1a4

- Tagged `DynamicData` metadata, initialization and session checkpoints, model providers,
  base-model and pilot-steered user simulators, and provider adapter improvements (#220).
- The unused mashumaro dependency is removed (#223).
- Changed rollout records are versioned as v2, the current stored shape is required, and the
  type-versioning policy is documented (#230, #235, #236).
- Requires fxtr 0.1, with content-only entity IDs (#259).
