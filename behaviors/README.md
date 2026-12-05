# behaviors

Chat-model rollouts, context policies, and typed conversation records for Python 3.12.4+. This is a
separate package alongside `fxtr`, using fxtr for entity storage. It also runs code in containers
(`behaviors.rollouts.agents`), on a local Docker daemon, on Modal, or on AWS:
[Running code in containers](../docs/behaviors/guides/sandboxes.mdx) is the guide to using that.
See `CODE_OVERVIEW.md` for the source map.

## Setup

From the repository root:

```bash
uv sync --all-packages --all-extras
```

Core types, context policies, and sessions use `fxtr`, `anyio`, and `cattrs`. Provider SDKs are
installed with the `models` extra. Import providers from their modules:

- `behaviors.implementations.models.anthropic.AnthropicMessagesAPI`
- `behaviors.implementations.models.openai_compatible.OpenAICompatibleAPI`
- `behaviors.implementations.models.openai_responses.OpenAIResponsesAPI`
- `behaviors.implementations.models.gemini.GeminiGenerateContentAPI`
- `behaviors.implementations.models.openrouter.OpenRouterAPI`

Each of those modules but `openrouter` also has a `ModelProvider` (`AnthropicMessagesProvider`,
...) that serves any model id over one shared client. The base-model user simulator
(`behaviors.implementations.context_policies.base_model_user_simulator`) needs the `models` extra
too.

## Find available models

`behaviors` takes provider model IDs directly and has no built-in model catalog. See
[Choosing models](../docs/behaviors/guides/choosing-models.mdx) for OpenAI, Anthropic, and
OpenRouter listing commands, authentication, pagination, searching model names, and selecting the
corresponding adapter. Use the returned `id`, and check that the model
supports the endpoint and features your experiment needs.

## Roll out a model against a scripted user

For a minimal two-turn rollout using `ScriptedUserSimulator` directly:

```python
import anyio

from behaviors.implementations.context_policies import (
    ScriptedUserSimulator,
    context_policy_from_user_simulator,
)
from behaviors.implementations.models import chat_session_model_from_api
from behaviors.implementations.models.openai_responses import OpenAIResponsesAPI
from behaviors.rollouts.chat import run_chat_rollout
from behaviors.types import ContentText, SamplingParams, UserMessage
from fxtr.storage.memory_storage import MemoryStorage


async def main(model_name: str) -> None:
    api = OpenAIResponsesAPI(model_name)
    try:
        model = chat_session_model_from_api(api, SamplingParams(max_tokens=200))
        user = ScriptedUserSimulator(
            messages=(
                UserMessage(content=(ContentText(text="Name a prime number."),)),
                UserMessage(content=(ContentText(text="Explain why it is prime."),)),
            )
        )
        policy = context_policy_from_user_simulator(user, initialization=None)
        rollout = await run_chat_rollout(model, policy, max_turns=10)

        storage = MemoryStorage()
        reference = await storage.store(rollout)
        restored = await storage.load(reference)
        assert restored == rollout
        print(restored.model_turns)
    finally:
        await api.aclose()


# anyio.run(main, "your-model-name")
```

## Contracts and composition

`ModelAPI` makes one request. `chat_session_model_from_api` wraps it in a `ChatSessionModel` whose
sessions hold conversation history. A `ContextPolicy` controls the initialization, messages, and
tools the model sees on each turn. `run_chat_rollout` alternates the two until the policy ends, a
turn limit is reached, or a configured failure is recorded.
The returned `ChatRollout.initialization` records the initialization passed to the model as
fxtr `DynamicData` (its tagged serialized form); read it back by naming the type you expect, e.g.
`rollout.initialization.try_as_type(SetSystemMessage)`. The transcript projection renders a recorded
`SetSystemMessage` before the turns. A missing recorded initialization loads as `None`.

Turns, `EndRollout`, and `ChatRollout` carry `metadata`: a tuple of `DynamicData` entries, each
wrapping a tagged dataclass the producer defines (`DynamicData.from_tagged(value)`). Readers name
the type they expect: `find_metadata(turn.metadata, MyType)` returns the first matching entry,
decoded, or `None`. The API-backed session records each turn's `ModelResponse` this way.

Use `context_policy_from_user_and_tools` to combine a scripted user with a tool policy, or use
`context_policy_from_generator` / `GeneratorContextPolicy` for custom control flow. Tool policies
provide tool results; user simulators and full context policies can end the rollout.

Sessions expose `aclose()`. The rollout runner owns session cleanup; the caller owns the provider
client and closes it separately. Serializable sessions expose `get_state()` and their factories
expose `restore_session(state)`. A state is `DynamicData` wrapping the implementation's own tagged
state class, so restoring another implementation's state fails on its tag. Persist it with fxtr
storage, or as plain JSON via `thaw_fxtr_data(state.data)` and `DynamicData.from_data(...)`.
Serializable policy combinators nest their components' states.
Generator context policies keep live generator state and do not support checkpoints.

Model failures are categorized data (`ModelCallFailure`). The API-backed session retries configured
categories; the rollout runner records `context_length` by default and raises `ModelCallFailedError`
for other unhandled failures. Configure `failure_categories_to_record` to change that behavior.
Streaming callbacks are awaited in order; a retry emits `StreamRestart` to mark discarded partial
output. A callback exception aborts the rollout.

Entities use versioned `org.transluce.behaviors.<Class>.v1` type IDs. Store/load through fxtr
storage instead of calling serialization methods on entities. The returned `BoundID` selects the
concrete loader; when loading a bare entity ID, pass a concrete `as_type`, such as
`SetSystemMessage`, rather than the abstract `SessionInitialization` base.

Transcript and group trees are embedded in their parent entity. Individual transcripts and groups
can also be stored on their own. Content and tool definitions use explicit tagged unions, preserving
cacheable subclasses and their cache hints. Session states and metadata use the same tagged form,
so they preserve these variants too; provider rendering keeps its usual `role`, `type`, and `kind`
fields.

`behaviors.types.json` re-exports fxtr's `JSONValue` and `JSONObject`. Tool inputs, schemas, and
transcript metadata accept nested JSON lists and dictionaries, preserving integers, floats, and booleans.
Fxtr rejects incorrectly typed fields on save: use `temperature=0.0` for a float field. Storage
requires string dictionary keys, finite floats, and integers from `-2**64` through `2**64 - 1`.

## Projections and Docent integration

`behaviors.interfaces.projections` defines projections from domain objects into transcripts and
agent runs. `ChatRolloutTranscriptProjection` in `behaviors.rollouts.chat` flattens a rollout into
a transcript, including any unanswered context turn.

Install `behaviors[docent]` to convert transcript trees into Docent data models with
`behaviors.implementations.docent`. Provider and Docent SDKs remain optional dependencies.

## Judging

`behaviors.judging.judge.judge` asks a model for a judgment of the entities it is given, such as an agent
run and a rubric, placed in a context template. It returns a
`Judgment`: the model's answer, checked against a JSON Schema, a `Citation` for each citation in
it, and every call that was made. It needs the `jsonschema` package, which the `docent` extra
installs. The docs site describes it under "Judging" in `docs/behaviors/reference/api.mdx`.

## Development

[`example_projects/behavior_rollouts/`](../example_projects/README.md) is a complete fxtr
experiment using this library (scripted and OpenAI conversations, the OpenAI ones judged with
`behaviors.judging`), an independent project with launchers, a view bundle, and its own setup
instructions and tests.

From the repository root:

```bash
uv run --all-packages --all-extras pytest -n auto
uv run --package behaviors --extra models pytest -c behaviors/pyproject.toml behaviors/tests -n auto
uv run ruff check behaviors
uv run --all-packages --all-extras pyright --project behaviors
```

Unit tests use mocked providers. Live tests are excluded by default; opt in explicitly with
`-m llm_integration` and provider credentials. Set `BEHAVIORS_TEST_ANTHROPIC_MODEL` or
`BEHAVIORS_TEST_OPENAI_MODEL` to select models for those tests.

The container tests in `behaviors/tests/rollouts/agents/` need the `docker` CLI with the compose
plugin on `PATH`. The ones that start real containers are excluded by default as well; to run
them you also need a running Docker daemon (Docker 28 or later, compose 2.24 or later, BuildKit)
that can pull public images from Docker Hub and reach `pypi.org` (the egress tests fetch from
it). They use the daemon your `DOCKER_HOST` or current Docker context selects:

```bash
uv run --package behaviors --extra models pytest -c behaviors/pyproject.toml behaviors/tests/rollouts/agents -m docker_integration
```

Run them serially (without `-n`): some remove images that others use, and some rely on startup
timing that a parallel run upsets.

`BEHAVIORS_TEST_DOCKER` runs them against a daemon other than your own: `dind` starts a
Docker-in-Docker container on your daemon and reaches it over SSH (`ssh` and `ssh-keygen` must be
on `PATH`), and `ssh://user@host[:port]` uses a remote daemon (`BEHAVIORS_TEST_DOCKER_SSH_KEY`
names its key). `test_remote_docker_integration.py`, which breaks and re-establishes SSH tunnels,
runs only against one of these:

```bash
BEHAVIORS_TEST_DOCKER=dind uv run --package behaviors --extra models pytest -c behaviors/pyproject.toml behaviors/tests/rollouts/agents/test_remote_docker_integration.py -m docker_integration
```

Running environments on Modal VM sandboxes (`behaviors.rollouts.agents.modal_vm`) needs the
`modal` extra, a Modal token (`modal token new`, or `MODAL_TOKEN_ID` and `MODAL_TOKEN_SECRET`),
and the `docker` CLI on the driver; no local daemon. The live tests that do so are excluded by
default too. One of them fetches from `pypi.org` through an egress allowlist, and one
waits out a driver timeout. They create VM sandboxes in the workspace's `behaviors-docker-hosts` app, billed to
the workspace, and terminate them; the first run in a workspace also builds the VM image, which
takes several minutes:

```bash
uv run --package behaviors --extra models --extra modal pytest -c behaviors/pyproject.toml behaviors/tests/rollouts/agents -m modal_integration
```

The store's live tests (`test_modal_store_integration.py`) create a Volume and a Dict named
`behaviors-store-test-<random>` and delete them, with every snapshot they cached, at the end.
Run the Modal tests serially as well.

On Modal, `modal_docker_provider` keeps built images in the installation's store: a Volume and a
Dict, both named `behaviors-images` unless a `ModalStore` passed as `store=` names others (created
on first use, in the Modal environment the provider uses). Unpinned images are deleted after the
idle period (7 days by default) by a janitor, a scheduled Modal Function deployed once per
installation with the same names:

```bash
BEHAVIORS_STORE_VOLUME=behaviors-images BEHAVIORS_STORE_DICT=behaviors-images \
  uv run --package behaviors --extra modal modal deploy -m behaviors.rollouts.agents.modal_vm.janitor_app
```

`BEHAVIORS_STORE_IDLE_DAYS` (default 7), `BEHAVIORS_JANITOR_PERIOD_HOURS` (default 6) and
`BEHAVIORS_JANITOR_APP` (default `behaviors-images-janitor`) are read at deploy time too.
Without the janitor nothing is deleted. One pass can also be run by hand:
`anyio.run(reclaim_once, ModalStore(...))` from `behaviors.rollouts.agents.modal_vm.janitor`.

Running environments on EC2 (`behaviors.rollouts.agents.ec2`) needs the `ec2` extra, an
installation in the AWS account and Region, and the `docker` and `ssh` CLIs on the driver. Set one
up, and bake the host image its leases boot, with credentials allowed to create VPCs, IAM roles
and the rest of the stack (drivers then act as the stack's driver role, which `setup` prints):

```bash
uv run --package behaviors --extra ec2 behaviors-ec2 setup --region us-west-2 --ecr-endpoints on --alarm-email you@example.com
uv run --package behaviors --extra ec2 behaviors-ec2 bake-ami --region us-west-2
```

A new installation needs `--alarm-email` or `--no-alarm-email`, and runtime hosts need
`--ecr-endpoints on` (off for a new installation otherwise).

`behaviors-ec2 --help` lists the rest (`doctor`, `maintenance`, `destroy`, pins, the reclamation
report, per-machine driver credentials). Run `setup` again after updating behaviors to deploy a
newer template, and `bake-ami` again when leases report no published host image (an image baked
by an older version may lack a feature leases now require). The installation's janitor deletes
registry artifacts that are unpinned and unused for 7 days.

The live EC2 tests lease and terminate real instances, billed to the account. They need AWS
credentials that may assume the installation's driver role and the Region passed explicitly; the
installation is `BEHAVIORS_EC2_STACK`, or `behaviors-ec2`. `test_ec2_to_modal_integration.py` also
needs a Modal token. The two that exercise an egress allowlist lease a second, small instance
each (the host's relay), which pulls the relay's image from Docker Hub and reaches `pypi.org`
and `python.org`. Run them serially:

```bash
AWS_REGION=us-west-2 uv run --package behaviors --extra models --extra ec2 --extra modal pytest -c behaviors/pyproject.toml behaviors/tests/rollouts/agents -m ec2_integration
```
