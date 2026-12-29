#!/usr/bin/env python3
"""Refresh the modelPicker entry (labels for claude's /model menu) in the
given settings file from the Unsloth server's /v1/models endpoint, and keep
claude's context-compaction env vars matched to the default model's window.

The default model lives exclusively in this settings file's top-level "model"
key (written by claude-unsloth-set-default). This script only reads it -- to
size CLAUDE_CODE_MAX_CONTEXT_TOKENS / AUTO_COMPACT_WINDOW so claude compacts
against the model's real window instead of the 200k it assumes for an unknown
model id.

Cloud settings (~/.claude/settings.json) are never read or written: regular
claude keeps them to itself, and this toolchain is strictly per-server.

The server's /v1/models may not list every downloaded variant -- recent
studios publish one row per repo (default or loaded quant) and hide other
quants that are on disk and loadable -- so fetch_options also consults the
server's offline GGUF inventory and appends an entry for each fully
downloaded variant the listing omits.

The server only reports context_length for LOADED models (unloaded ones
report null, and unsloth unloads after inactivity), so every value seen is
remembered in a cache file (~/.claude/claude-unsloth-cache.json) and reused
later. Windows are tracked per variant, never inherited: each quant takes a
different amount of VRAM and the remainder becomes the context, so variants
of one repo can differ. An unversioned id ("repo", no ":variant") is an
alias for the repo's DEFAULT variant -- recorded in the cache under that
variant's real id, and dropped from the /model menu when the variant is
listed anyway (it is a duplicate row).

The /model menu is filtered to be switch-safe: claude sizes its compaction
window to the default model at launch, so the menu only offers the default
plus models with an at-least-as-large window. Switching "up" mid-session is
always safe; switching "down" would overflow the window claude assumed.
Pick the default (anchor of the safe range) from the menu claude-unsloth
shows on every launch.

Run by the claude-unsloth launcher before starting Claude Code. Never fails
the launch: on any error the settings file is left untouched.
"""
import json
import os
import sys
import urllib.parse
import urllib.request

URL = os.environ.get("UNSLOTH_STUDIO_URL", "http://localhost:8888").rstrip("/")
KEY = os.environ.get("UNSLOTH_API_KEY", "")
CACHE = os.path.expanduser("~/.claude/claude-unsloth-cache.json")

# Offline GGUF inventory queries normally answer in well under a second; the
# generous timeout covers a cold inventory assembly without stalling launches.
VARIANT_TIMEOUT = 20

# The claude-unsloth settings file, exclusively -- regular claude's own
# ~/.claude/settings.json is never consulted. Resolution order: explicit
# argument (the launcher passes it), $CLAUDE_UNSLOTH_SETTINGS, or the default.
DEFAULT_SETTINGS = os.path.expanduser("~/.claude/settings-unsloth.json")

# compaction env keys this script owns (dropped when no model is resolvable)
CTX_ENV_KEYS = ("CLAUDE_CODE_MAX_CONTEXT_TOKENS", "CLAUDE_CODE_AUTO_COMPACT_WINDOW")


def resolve_settings(explicit=None):
    """Path of the claude-unsloth settings file: argument > env > default.

    The launcher creates a generic skeleton at this path when missing, and
    every writer here regenerates it from scratch, so an absent or deleted
    file is simply rebuilt on the next run."""
    return explicit or os.environ.get("CLAUDE_UNSLOTH_SETTINGS") or DEFAULT_SETTINGS


def load_json(path):
    try:
        with open(path) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError, ValueError):
        return {}


def canonical_id(option):
    """Cache/menu key for an entry. An unversioned id is an alias for the
    repo's default variant (the entry's own quant), so record its data under
    the variant's real id instead -- otherwise the cache would attribute the
    default variant's window to the wrong identity."""
    mid = option["model"]
    if ":" not in mid and option.get("quant"):
        return f"{mid}:{option['quant']}"
    return mid


def resolve_context(model, options, cache):
    """Context window for a model id: live server data first, then the cache
    from previous runs. Never inherited across variants -- each quant leaves
    a different amount of VRAM for the context."""
    if not model:
        return None
    for o in options:  # exact match, live server data
        if o["model"] == model and o.get("context_length"):
            return int(o["context_length"])
    value = cache.get(model)
    if value:
        return int(value)
    # an unversioned id is cached under its default variant's real id
    for o in options:
        if o["model"] == model:
            value = cache.get(canonical_id(o))
            return int(value) if value else None
    return None


def local_variant_states(repo):
    """Per-quant download state for one repo, from the server's local GGUF
    inventory. Returns {lowercase quant: (spelling, ready)} where ``ready``
    means every file of that quant is fully on disk -- a partial download may
    fetch more data when loaded, so it does not count as "already downloaded"
    -- or None if the inventory could not be checked.

    The query is offline on purpose: this listing decides whether a load may
    proceed and what the menu offers, so it must never trigger (or wait for) a
    download itself."""
    query = urllib.parse.urlencode({
        "repo_id": repo,
        "prefer_local_cache": True,
        "offline": True,
    })
    req = urllib.request.Request(f"{URL}/api/models/gguf-variants?{query}",
                                 headers={"Authorization": f"Bearer {KEY}"})
    with urllib.request.urlopen(req, timeout=VARIANT_TIMEOUT) as resp:
        data = json.load(resp)
    states = {}
    variants = data.get("variants", []) if isinstance(data, dict) else []
    for variant in variants:
        name = str(variant.get("quant") or "").strip()
        if not name:
            continue
        available = bool(variant.get("downloaded")) and not variant.get("partial")
        key = name.lower()
        states[key] = (name, available) if key not in states else (states[key][0], states[key][1] and available)
    return states


def with_local_variants(options):
    """Append entries for downloaded variants the server's listing hides.

    Studio publishes at least one row per repo -- its default or loaded quant,
    spelled either as "repo" (variant in a "quant" field) or "repo:QUANT" --
    but may omit other quants that are fully on disk and perfectly loadable
    from /v1/models. Such variants would vanish from the menu, get pruned from
    the cache, and never be re-measurable; the GGUF inventory is the source of
    truth for what exists locally. Best-effort: a repo whose inventory cannot
    be checked simply contributes nothing extra."""
    listed = {o["model"] for o in options}
    repos = []
    for o in options:
        repo = o["model"].split(":", 1)[0]
        if repo not in repos:
            repos.append(repo)
    extras = []
    for repo in repos:
        try:
            states = local_variant_states(repo) or {}
        except Exception:  # offline listing unavailable: keep the bare server list
            continue
        for _, (name, ready) in sorted(states.items()):
            mid = f"{repo}:{name}"
            if ready and mid not in listed:
                extras.append({
                    "model": mid,
                    "quant": name,
                    "label": short_name(mid),
                    "description": "",
                    "context_length": None,
                })
    return options + extras


def fetch_options():
    """Chat-model entries from the server: id, quant, label, description,
    context_length (None when the model is not loaded) -- plus one entry per
    downloaded variant the listing hides but the local GGUF inventory has."""
    req = urllib.request.Request(f"{URL}/v1/models", headers={"Authorization": f"Bearer {KEY}"})
    with urllib.request.urlopen(req, timeout=5) as resp:
        data = json.load(resp)["data"]

    options = []
    for m in data:
        mid = m["id"]
        # skip image/audio/etc.: by task field, or by name when the server
        # doesn't tag them (some GGUF image models carry no task)
        if m.get("task", "chat") not in ("chat", "text-generation"):
            continue
        if any(pat in mid.lower() for pat in NOT_CHAT):
            continue
        desc_bits = []
        if m.get("quant"):
            desc_bits.append(m["quant"])
        if m.get("context_length"):
            desc_bits.append(f"{fmt_ctx(m['context_length'])} ctx")
        options.append({
            "model": mid,
            "quant": m.get("quant", ""),
            "label": short_name(mid),
            "description": " · ".join(desc_bits),
            "context_length": m.get("context_length"),
        })
    return with_local_variants(options)


def save_cache(cache):
    tmp = CACHE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(cache, f, indent=2, sort_keys=True)
        f.write("\n")
    os.replace(tmp, CACHE)


def dedupe_menu(options):
    """Drop unversioned entries when their repo also lists variants -- the
    unversioned id just means "load the default variant", so the row
    duplicates the variant's. Keep it when it is the only way to select that
    model."""
    repos_with_variants = {o["model"].split(":", 1)[0] for o in options if ":" in o["model"]}
    return [o for o in options if ":" in o["model"] or o["model"] not in repos_with_variants]


def short_name(model_id: str) -> str:
    # "unsloth/Qwen4-35B-A3B-GGUF:UD-Q4_K_M" -> "Qwen4-35B-A3B UD-Q4_K_M"
    name = model_id.split("/", 1)[-1]
    return name.replace("-GGUF", "").replace(":", " ").strip()


# id/name substrings that mark non-chat (image/audio/embedding) models
NOT_CHAT = ("flux", "sdxl", "stable-diffusion", "sd-", "whisper", "embed", "reranker", "tts")


def fmt_ctx(n) -> str:
    if not n:
        return "?"
    return f"{n // 1000}k" if n < 1_000_000 else f"{n // 1_000_000}M"


def refresh(settings_path=None) -> int:
    """Regenerate the picker settings for one file (default: resolved path)."""
    settings_file = resolve_settings(settings_path)
    if not URL or not KEY:
        print("claude-unsloth-picker: UNSLOTH_API_KEY not set, skipping", file=sys.stderr)
        return 0

    options = fetch_options()
    if not options:
        print("claude-unsloth-picker: no chat models returned, leaving settings untouched", file=sys.stderr)
        return 0

    # remember every context_length the server reports right now, so models
    # that get unloaded later can still be sized (unsloth unloads on
    # inactivity). The cache is only a fallback: live server data always
    # wins, and a changed window simply overwrites the stored value here.
    # Unversioned entries are stored under their default variant's real id.
    cache = load_json(CACHE)
    for o in options:
        if o.get("context_length"):
            cache[canonical_id(o)] = int(o["context_length"])
    save_cache(cache)

    # resolved window per entry: live server data first, then the cache, so
    # menu labels stay informative even when nothing is loaded
    for o in options:
        o["resolved_ctx"] = o.get("context_length") or cache.get(canonical_id(o))
        bits = []
        if o["quant"]:
            bits.append(o["quant"])
        if o["resolved_ctx"]:
            bits.append(f"{fmt_ctx(int(o['resolved_ctx']))} ctx")
        o["description"] = " · ".join(bits)

    # the default model: exclusively this settings file's top-level "model" key.
    # Change it with the launch-time menu (claude-unsloth-set-default) -- cloud
    # settings are never read, so a regular-claude default can't leak in here.
    settings = load_json(settings_file)
    env = settings.get("env")
    env = {k: str(v) for k, v in env.items()} if isinstance(env, dict) else {}
    model = settings.get("model")
    ctx = resolve_context(model, options, cache)

    # Safe menu: claude sizes its compaction window to the DEFAULT model at
    # launch, so mid-session switching to a SMALLER-window model would make
    # claude overflow it. The menu therefore only offers the default plus
    # models whose window is at least as large -- switching up is always
    # safe. Models with no known window (never loaded, not cached) are left
    # out; run claude-unsloth --update-models to make them available.
    menu = dedupe_menu(options)
    if ctx:
        menu = [o for o in menu
                if o["model"] == model or (o["resolved_ctx"] and int(o["resolved_ctx"]) >= int(ctx))]
        if not any(o["model"] == model for o in menu):
            exact = [o for o in options if o["model"] == model]
            menu = exact + menu
        # default first, then ascending window
        menu.sort(key=lambda o: (o["model"] != model, int(o.get("resolved_ctx") or 0)))
    elif model:
        print(f"claude-unsloth-picker: no known context window for default '{model}', "
              "showing all models unsafely (run --update-models to fill the cache)", file=sys.stderr)
        menu.sort(key=lambda o: o["model"] != model)

    settings["modelPicker"] = {
        "replaceBuiltInOptions": True,
        "options": [{k: o[k] for k in ("model", "label", "description")} for o in menu],
    }

    # compaction sizing for the default model
    if ctx:
        env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] = str(int(ctx))
        if int(ctx) >= 100_000:  # claude clamps AUTO_COMPACT_WINDOW to [100k, window]
            env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = str(int(ctx))
        else:
            env.pop("CLAUDE_CODE_AUTO_COMPACT_WINDOW", None)
    else:
        for k in CTX_ENV_KEYS:
            env.pop(k, None)
    settings["env"] = env

    tmp = settings_file + ".tmp"
    with open(tmp, "w") as f:
        json.dump(settings, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, settings_file)
    print(f"claude-unsloth-picker: refreshed {len(options)} models in {settings_file}")
    return 0


def main() -> int:
    return refresh(sys.argv[1] if len(sys.argv) > 1 else None)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        print(f"claude-unsloth-picker: failed ({e}), leaving settings untouched", file=sys.stderr)
        sys.exit(0)
