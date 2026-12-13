# caelestia-assistant

An offline-first assistant for [Caelestia](https://github.com/caelestia-kde/caelestia),
the KDE Plasma 6 desktop shell - contributed to the Caelestia community
plugin store.

| | |
| --- | --- |
| Plugin id | `caelestia-assistant` |
| Type | `quickshell` (Quickshell QML integration surfaces + a Python CLI core) |
| Version | 0.2.0 (tracks upstream `assistant.__version__`) |
| License | GPL-3.0-or-later |
| Upstream | [0x0nYx/caelestia-assistant](https://github.com/0x0nYx/caelestia-assistant) |

## What ships in this folder

This plugin folder is the upstream `caelestia-assistant` repository, migrated
verbatim:

- `assistant/` - the Python package. CLI entry `caelestia-assist`
  (Python 3.12+, stdlib only, no required dependencies; optional numpy /
  onnxruntime accelerators exist, each with an identical-result pure-Python
  fallback).
- `assistant/adapters/caelestia/shell/services/` - the `SettingsTools` /
  `CommandGate` services. They import the shell's own QML module tree
  (`qs.services`, `Caelestia.Config`, ...). The root `qmldir` registers them
  as singletons and `main.qml` exposes them through lazy accessors.
- `assistant/adapters/caelestia/opt-in/sidebar-legacy/AiAssistantLegacy.qml` -
  the original monolithic sidebar module, kept as an opt-in integration
  target only. It deliberately lives outside any path that mirrors the shell
  tree and under a different file name, so copying the adapter files can
  never overwrite the shell's own `modules/sidebar/AiAssistant.qml` or its
  modular `ChatStore.qml` / `ChatMessage.qml`. It predates that modular
  sidebar and is not wired into anything by this plugin.
- `tests/`, `scripts/` - the upstream unittest suite (2,790+ tests) and dev
  tooling; `pyproject.toml` - upstream packaging (`pip install .`).

The manifest sets no `ui` entry, so the shell's `PluginLoader` falls back to
the root `main.qml`. That file is inert: it only exposes `commandGate()` /
`settingsTools()` accessors, and it never references the legacy sidebar. The
Python core is the product; the QML surfaces are opt-in integration files,
installed per the upstream documentation.

`.caelestia-audit-ignore` documents, line by line, the store safety
scanner's findings inside migrated source: every one is string data
(safety-classification vocabularies, rulepack prose, test assertion
targets) or the sidebar's opt-in, user-keyed provider calls - reviewed in
the migration audit; none of it performs a surprise download or a
privileged action.

## `caelestia-assist` on `$PATH`

Store installation extracts the plugin to
`~/.config/caelestia/plugins/caelestia-assistant/`, which is not on `$PATH`.
This plugin ships no post-install hook, so link the launcher once:

```sh
mkdir -p ~/.local/bin
ln -sf ~/.config/caelestia/plugins/caelestia-assistant/assistant/bin/caelestia-assist \
       ~/.local/bin/caelestia-assist
```

The launcher resolves symlinks, so it finds the `assistant` package from the
link. `~/.local/bin` must be on `$PATH` in your shell and in the session that
starts Quickshell; otherwise call the launcher by its absolute path from
Quickshell `Process` runners.

The upstream README follows, verbatim.

---

# caelestia-assistant

Offline-first assistant for [caelestia-kde](https://github.com/caelestia-kde/caelestia):
deterministic diagnostics, learned routing, natural-language settings editing
(issue #120), stream scanning, and a consent-gated agent — **Python stdlib
only, no LLM in the critical path, no model files ever bundled**.

## What it is

- **core/** — the router (cortex), learners, proposal protocol, and the
  measurement arena. Every user-facing answer is produced by rules,
  retrieval, or learned routing over local data; nothing calls out to a
  network by default.
- **capabilities/** — one plugin per domain (`diagnostics`, `retrieval`,
  `settings`, `brain`, `genius`, `agent`, `shellkb`, `scan`, `graph`,
  `devflow`, `issues`, `generative`), each with a manifest declaring its
  permissions, risk tier, and latency/memory budgets.
- **adapters/caelestia/** — the settings registry and the QML surfaces
  (`AiAssistant`, `SettingsTools`, `CommandGate`) for the shell.
- **executor/** — the single tiny process surface that runs typed
  ActionPlans: argv arrays only, never strings, timeout-bounded, with
  postcondition checks and auto-revert for mutating plans.
- **data/** — corpora and registries (built artifacts are generated at
  release, not committed).

## Install

```sh
pip install .            # stdlib only; nothing else is required
pip install ".[all]"     # optional extras: numpy accelerator, onnxruntime encoder
```

Requires Python 3.12+. The optional extras are accelerators only — every
one has a pure-Python fallback pinned to identical results by tests.

## Usage

```sh
caelestia-assist diagnose FILE        # troubleshooting rules (Layer 1)
caelestia-assist settings "..."       # NL settings (dry-run by default)
caelestia-assist ask "text"           # rules -> retrieval -> optional cloud
caelestia-assist watch [--record]     # proactive read-only pass: only what needs attention
caelestia-assist eval [--json]        # the measurement arena
caelestia-assist --help               # every verb, honestly described
```

## Safety model

- Read-only and journaled-reversible actions run without prompts;
  destructive or privileged actions require explicit confirmation.
- Settings changes are dry-run by default; `--apply` writes exactly one
  target file behind a second `--confirm` for multi-change plans, with a
  bounded, single-slot undo history.
- Execution goes through the executor: argv tuples only, `shell=True`
  is structurally unreachable, and every plan carries a reversibility
  class and blast radius.
- Untrusted text (issues, logs, web) is data, never instructions.
- The generative layer is an opt-in, loopback-only fallback tier; it is
  off unless explicitly enabled and never ships a model.

## Measurements

Generated by `caelestia-assist eval --json` and `eval calibration --json`
(dev split, 2026-12-13, 2,794 tests green on Python 3.12; suite runs in CI
on 3.12–3.15):

| metric (dev split) | value |
|---|---|
| routing top-1 | 0.8595 [0.8017, 0.9174] (n=121, 68 routed) |
| routing top-3 | 0.9339 |
| confident-wrong (fused) | 11.94% (8 of 67 routed) |
| calibration ECE (5-bin) | 0.1402 (venn-abers 0.0606 out-of-sample) |
| metamorphic breaks | 21/702 (typo consistency 0.877) |
| route latency p50 / p95 (in-process) | 11.1 / 13.8 ms |
| peak RSS (router process) | 26.5 MB |

The sealed split is looked at only at phase boundaries and has not been
re-opened since the look recorded in `assistant/core/eval/baseline.json`
(2026-10-01, before the 0.2.0 changes), so its figures are reported
as that look and not refreshed:

| metric (sealed look, 2026-10-01) | value |
|---|---|
| routing top-1 | 0.7986 [0.7292, 0.8611] (n=144, 93 routed) |
| routing top-3 | 0.9097 |
| confident-wrong (fused) | 10.75% |
| metamorphic breaks | 43/927 |
| cold CLI p50 (sandbox, ~2.2–2.5× slower than reference) | 595 ms |

## License

GPL-3.0-or-later — see [LICENSE](LICENSE). Relicensed from AGPL-3.0-only by the sole author as part of the upstream contribution to caelestia-kde (see the PR description).
