# Third-party notices — `behaviors.rollouts.agents`

`behaviors.rollouts.agents` vendors knowledge and small amounts of adapted code from several
open-source projects. All are MIT or Apache-2.0 licensed (commercial use unrestricted). Their
license texts are retained here; files that adapt their code carry a per-file provenance note in
the module docstring, and modifications to Apache-2.0-licensed material are marked as such
(Apache-2.0 §4(b)).

Nothing in the code is a verbatim copy of a whole upstream file; we reuse **approaches** (env
recipes, error taxonomies, protocol framing rules) and, where noted, small adapted snippets.

---

## Harbor / terminal-bench (Laude Institute) — Apache-2.0

- **Adapted:** the egress-allowlist sidecar in `containers/egress.py` — the gost service
  configuration, the nftables ruleset (transparent TCP redirect + non-TCP reject + mark-based
  proxy exemption), and the entrypoint structure are adapted from Harbor's
  `src/harbor/environments/docker/harbor-docker-egress-control-sidecar/` (`gost.yaml`,
  `bin/network-policy`, `entrypoint.sh`), and the pinned sidecar image is the one Harbor's
  sidecar builds on.
- **Modifications (Apache-2.0 §4(b)):** reduced to a start-time-fixed allowlist (no hot reload or
  runtime mode switch), enforcement installed before the proxy starts, and `fib daddr type local`
  replaced with `meta oifname "lo"` for Docker Desktop kernel compatibility.
- **Project:** https://github.com/harbor-framework/harbor

## License text

The Apache License 2.0 applies to the material adapted from Harbor. See
https://www.apache.org/licenses/LICENSE-2.0 for the canonical text. Per §4(b), modifications to
adapted files are noted above and in `containers/egress.py`'s module docstring.
