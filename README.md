# claude-unsloth

Run [Claude Code](https://docs.anthropic.com/en/docs/claude-code) against a
self-hosted [Unsloth Studio](https://github.com/unslothai/unsloth) server,
with a curated `/model` menu, per-variant context-window tracking, and
compaction that is sized to the model you actually run.

## Why use this instead of doing it manually?

Pointing Claude Code at a local server by hand (setting `ANTHROPIC_BASE_URL`,
editing a settings JSON file whenever models change) leaves three problems on
you:

- **Context windows are guesses.** The server only reports a model's real
  context window while it is *loaded* (and servers unload after inactivity),
  and Claude Code assumes an unknown model id has a 200k window. Get that
  wrong and long sessions silently overflow or compact far too early. Each
  quant variant of one repo genuinely differs -- a smaller quant leaves more
  VRAM for the context -- so even "the same" model is not one number.
- **Switching models mid-session can break it.** Claude Code sizes its
  auto-compaction window to the default model at launch; switching to a
  *smaller*-window model afterwards overflows that budget. There is no built-in
  way to prevent an unsafe switch.
- **The two Claude setups tangle.** If your `~/.claude/settings.json` serves
  both your Anthropic subscription and local-server experiments, cloud model
  ids leak into local sessions (the server rejects them) and local GGUF ids
  leak into cloud ones.

`claude-unsloth` handles all of it:

- **Measured windows.** `--update-models` loads each downloaded variant in
  isolation and caches the context length it is *actually served with*, keyed
  per quant. Live server data always wins over the cache, so nothing goes
  stale silently.
- **Compaction sized to reality.** The compaction env vars are set from the
  default model's real window instead of Claude Code's guessed 200k.
- **A provably safe `/model` menu.** The menu only offers the default plus
  models with an at-least-as-large window, so switching "up" mid-session can
  never overflow it. A launch-time menu confirms or changes the default first.
- **Strictly separate settings.** Everything lives in its own
  `~/.claude/settings-unsloth.json`; regular Claude Code and your cloud setup
  are never read or written by this toolchain.

### Why not just use `unsloth start claude`?

Unsloth's own launcher works, but it hard-codes an `availableModels` list of
exactly the one model you started with: `/model` inside Claude Code is pinned
to that single model, and its settings overlay is regenerated on every start,
so there is no way to offer a curated multi-model menu. This project runs the
`claude` CLI directly instead, which gives full model selection -- plus
everything above.

Context windows are tracked **per quant variant**, never inherited: each
variant consumes a different amount of VRAM and the remainder becomes the
context, so variants of one repo genuinely differ (e.g. a 35B MoE model might
serve 90k tokens at UD-Q5_K_S but 262k at a smaller gemma quant).

## Install

```sh
git clone <this repo> && cd claude-unsloth
./install.sh          # -> ~/.local/bin  (as root: /usr/local/bin)
```

Then set your server's API key in your shell profile -- **never commit it**:

```sh
export UNSLOTH_API_KEY="sk-your-server-api-key"
```

If the server is not on localhost, also set its URL (the default is
unsloth's own, `http://localhost:8888`):

```sh
export UNSLOTH_STUDIO_URL="https://your-server.example.com:8909"
```

Requires `claude` (the Claude Code CLI) and `python3` on the PATH. No pip
dependencies -- everything runs on the Python 3 standard library (see
`pyproject.toml` for the package metadata).

## Usage

Nothing to configure up front: on first launch the settings file is created,
the default-model menu lists what the server offers, and ENTER accepts the
first entry as your default.

```sh
claude-unsloth                    # launch (menu asks for the default model first)
claude-unsloth -r                 # resume: claude's own picker lists recent sessions
claude-unsloth --resume <id>      # resume a specific session (id printed when claude exits)
claude-unsloth --update-models    # update all downloaded models + prune stale cache
claude-unsloth --update-new-models # measure only new/unmeasured models
claude-unsloth --help             # all options
```

Run `--update-models` after adding new models or quant variants: it checks
Unsloth's local GGUF inventory first, then loads only fully downloaded model
variants in isolation (models sharing VRAM report a shrunken window) and caches
their real context length. It never starts a download for a variant that is not
already present locally. After the sweep it removes cache entries whose files are
confirmed gone from disk and regenerates the picker settings from the current
server listing plus the local GGUF inventory (still subject to the safe-menu
context filter). Each load can take a few minutes.

Use `--update-new-models` to measure only server models that are missing from
the generated picker settings and have no live or cached context window. This
mode also loads only already-downloaded variants, but it leaves stale cache
entries in place; use the full `--update-models` sweep for cleanup.

Model discovery does not rely on `/v1/models` alone: recent studio versions
publish just one row per repo (the default or loaded quant) and hide other quants
that are fully downloaded and perfectly loadable. The picker therefore also asks
each listed repo's *offline* GGUF inventory (`/api/models/gguf-variants`) for the
quants actually on disk and appends a menu entry for every one the server listing
omits -- so a quant never disappears from `/model` or the cache just because the
server stopped advertising it. The inventory query is offline by design: discovery
can never trigger or wait for a download.

Example model menu, as shown by the launch-time default picker and (filtered
to the safe range) inside Claude Code's `/model`:

```
  1. Qwen4-35B-A3B UD-Q4_K_XL      164k ctx
  2. Qwen4-35B-A3B UD-Q5_K_S        90k ctx
  3. Qwen4-35B-A3B UD-Q4_K_M      153k ctx
  4. gemma-4-26B-A4B-it UD-Q6_K_XL 136k ctx  <- default
  5. gemma-4-26B-A4B-it UD-Q4_K_M 262k ctx
```

## Files

| File | Role |
| --- | --- |
| `claude-unsloth` | launcher: env plumbing, `-r/--resume` whitelist, runs the menu + refresh, execs `claude` |
| `claude-unsloth-set-default.py` | launch-time default-model menu; writes the `"model"` key in the settings file |
| `claude-unsloth-picker.py` | model discovery (server listing + local GGUF inventory), refreshes the `modelPicker` menu (labels, context sizes) and compaction env in the settings file |
| `claude-unsloth-update-models.py` | update sweep(s): measure downloaded models, prune cache entries confirmed gone from disk in full mode, and refresh picker settings |
| `install.sh` | installs everything to `~/.local/bin` (or `/usr/local/bin` as root) |
| `pyproject.toml` | project metadata for tooling; declares the stdlib-only requirement. The tools install via `install.sh`, not pip |

State lives in `~/.claude/`:

- `settings-unsloth.json` -- the settings file passed to Claude via
  `--settings`. Created automatically on first run and regenerated by the
  picker on every launch, so it is always safe to delete. The launcher manages
  `"model"`, the two compaction env keys, and `modelPicker`; any *other*
  Claude Code settings you add yourself are preserved untouched, e.g.:

  ```json
  {
    "model": "unsloth/gemma-4-26B-A4B-it-GGUF:UD-Q6_K_XL",
    "env": { "API_TIMEOUT_MS": "3000000" }
  }
  ```

  (The `"model"` key is normally set for you by the launch-time menu.)
- `claude-unsloth-cache.json` -- cached context windows, keyed by
  `repo:QUANT` (e.g. `unsloth/gemma-4-26B-A4B-it-GGUF:UD-Q6_K_XL`). Live
  server values always overwrite the cache.

## Environment

| Variable | Required | Meaning |
| --- | --- | --- |
| `UNSLOTH_STUDIO_URL` | no | server base URL (default `http://localhost:8888`) |
| `UNSLOTH_API_KEY` | yes | the server's API key |
| `CLAUDE_UNSLOTH_SETTINGS` | no | settings file to use (default `~/.claude/settings-unsloth.json`) |

## Notes

- The two use cases stay fully separate: plain `claude` uses
  `~/.claude/settings.json`; `claude-unsloth` (launcher, default menu, picker,
  and update sweeps) reads and writes only `~/.claude/settings-unsloth.json`.
- Unversioned model ids (`repo` with no `:QUANT`) are duplicates of the
  repo's default variant and are dropped from menus when the variants are
  listed. Their `quant` field is still used for loading, so they cannot pull in
  a different repository default by mistake.
- Downloaded variants hidden from `/v1/models` (some studio versions list only
  one row per repo) are discovered through the local GGUF inventory and kept in
  menus and caches; if that inventory cannot be reached, discovery falls back to
  the bare server listing rather than failing a launch.
- The `/model` menu excludes models whose window is unknown (never loaded,
  not cached); either update option can make them available.
- Both update modes load only variants already present in Unsloth's local GGUF
  cache; anything missing or partial is skipped rather than downloaded.
- `--update-models` prunes a cache key only when absence is *confirmed* -- the
  quant is gone from disk per the GGUF inventory (or its repo no longer exists)
  -- and refreshes the picker settings; an unreachable server never destroys
  measurements. `--update-new-models` does not prune at all.
- Arguments to the launcher are whitelisted on purpose -- only `-r/--resume`
  passes through to `claude`.
