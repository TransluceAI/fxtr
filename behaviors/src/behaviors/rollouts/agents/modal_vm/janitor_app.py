"""The janitor of a Modal store as a scheduled Modal Function, deployed once per installation.

Deploy it with the installation's settings in the environment (each has a default):

```
BEHAVIORS_STORE_VOLUME=behaviors-images BEHAVIORS_STORE_DICT=behaviors-images \\
    modal deploy -m behaviors.rollouts.agents.modal_vm.janitor_app
```

| Variable | Default | Meaning |
|---|---|---|
| `BEHAVIORS_STORE_VOLUME` | `behaviors-images` | The store's Volume (`ModalStore.volume_name`) |
| `BEHAVIORS_STORE_DICT` | `behaviors-images` | Its Dict (`ModalStore.dict_name`) |
| `BEHAVIORS_STORE_IDLE_DAYS` | `7` | The idle period (`ModalStore.idle`) |
| `BEHAVIORS_JANITOR_APP` | `behaviors-images-janitor` | The deployed app's name |
| `BEHAVIORS_JANITOR_PERIOD_HOURS` | `6` | How often a pass runs |

The settings are read when deploying and kept in the Function's image, so the deployed Function
uses the values it was deployed with. It runs `janitor.reclaim_once` on a `modal.Period`
schedule, in at most one container at a time, in the Modal environment it is deployed to, and
returns the pass's report. Its image has behaviors and fxtr from the deploying environment
(`add_local_python_source`) and their dependencies.

Importing this module defines the app; nothing runs until it is deployed or run.
"""

import importlib.metadata
import os
from datetime import timedelta

import anyio
import modal

from behaviors.rollouts.agents.modal_vm.janitor import reclaim_once
from behaviors.rollouts.agents.modal_vm.store import ModalStore

SETTINGS = {
    "BEHAVIORS_STORE_VOLUME": os.environ.get("BEHAVIORS_STORE_VOLUME", "behaviors-images"),
    "BEHAVIORS_STORE_DICT": os.environ.get("BEHAVIORS_STORE_DICT", "behaviors-images"),
    "BEHAVIORS_STORE_IDLE_DAYS": os.environ.get("BEHAVIORS_STORE_IDLE_DAYS", "7"),
}
APP_NAME = os.environ.get("BEHAVIORS_JANITOR_APP", "behaviors-images-janitor")
PERIOD_HOURS = int(os.environ.get("BEHAVIORS_JANITOR_PERIOD_HOURS", "6"))


def _requirements() -> list[str]:
    """The dependencies of behaviors (with its `modal` extra) and fxtr, as installed where the
    app is deployed from. Inside the Function's container, where the packages are source
    without metadata and the image is already built, there are none to read."""
    if not modal.is_local():
        return []
    requirements: set[str] = set()
    for package, extras in (("behaviors", {"modal"}), ("fxtr", set[str]())):
        for requirement in importlib.metadata.requires(package) or []:
            spec, _, marker = requirement.partition(";")
            name = spec.split("<")[0].split(">")[0].split("=")[0].split("[")[0].strip()
            if name in {"behaviors", "fxtr"}:
                continue
            if "extra" in marker and not any(f"'{extra}'" in marker for extra in extras):
                continue
            requirements.add(spec.strip())
    return sorted(requirements)


def store() -> ModalStore:
    """The store the settings name."""
    return ModalStore(
        volume_name=SETTINGS["BEHAVIORS_STORE_VOLUME"],
        dict_name=SETTINGS["BEHAVIORS_STORE_DICT"],
        idle=timedelta(days=float(SETTINGS["BEHAVIORS_STORE_IDLE_DAYS"])),
    )


app = modal.App(APP_NAME)
image = (
    modal.Image.debian_slim(python_version="3.12")
    .uv_pip_install(*_requirements())
    .env(SETTINGS)
    .add_local_python_source("behaviors", "fxtr")
)


@app.function(
    image=image,
    schedule=modal.Period(hours=PERIOD_HOURS),
    max_containers=1,
    timeout=3600,
)
def janitor() -> dict[str, object]:
    """One janitor pass over the installation's store; returns its report."""

    async def run() -> dict[str, object]:
        return (await reclaim_once(store())).to_json()

    report = anyio.run(run)
    print(report)
    return report
