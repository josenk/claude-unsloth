#!/usr/bin/env python3
"""Load every already-downloaded chat model on the Unsloth server one at a
time, read the context window each one actually gets served with, and store
the results in the shared cache (~/.claude/claude-unsloth-cache.json).

This exists because the server only reports context_length for LOADED models,
and unsloth unloads on inactivity -- so a cold server reports nothing. The
picker falls back to the cache; this sweep fills the cache.

By default (launcher ``--update-models``, with no arguments when run directly)
every current chat model variant is measured -- including variants fully on
disk that the server's listing hides (the picker synthesizes those from the
local GGUF inventory). Cache entries for variants confirmed NOT to be on disk
anymore are then removed, and the picker settings file is regenerated. The
launcher's separate ``--update-new-models`` option passes ``--new-only`` to
measure only server models that are missing from the picker settings and have
no known context window; it does not prune old cache entries.

Can be slow: each model must be fully loaded, and the loads are sequential 
because they contend for the same VRAM. Whatever is loaded when the sweep
starts is unloaded first, so every model is measured in isolation -- a model
sharing VRAM with another reports a shrunken window. The last model loaded
stays resident until the server's idle timer unloads it.

The server can list variants that are not present on disk. This script checks
Unsloth's cached-GGUF inventory and skips those variants instead of letting a
load request download them. Models that cannot be verified as already local
are also skipped, so a measurement sweep never starts a new download.

Run via the launcher (claude-unsloth --update-models / --update-new-models) or
directly with python3 claude-unsloth-update-models.py [--new-only].
"""
import importlib.util
import json
import os
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location(
    "claude_unsloth_picker", os.path.join(HERE, "claude-unsloth-picker.py"))
picker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(picker)

URL, KEY = picker.URL, picker.KEY
LOAD_TIMEOUT = 3600  # seconds; same as unsloth's own CLI


def api(path, payload=None, timeout=30):
    req = urllib.request.Request(
        f"{URL}{path}",
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Authorization": f"Bearer {KEY}", "Content-Type": "application/json"},
        method="POST" if payload is not None else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read()
        return json.loads(body) if body else {}


def model_variant(option):
    """The GGUF variant a load request should select.

    The server identifies a variant either in the model id ("repo:QUANT") or,
    for an unversioned entry, in its "quant" field. Both spellings must reach
    /api/inference/load; otherwise an unversioned entry loads the repo's
    default quant instead of the one actually listed."""
    _, _, variant = option["model"].partition(":")
    return variant or str(option.get("quant") or "").strip()


def cached_variants(repo):
    """Return {lowercase quant: fully downloaded} from the local GGUF cache.

    Thin adapter over picker.local_variant_states (the same offline inventory
    the picker synthesizes hidden variants from)."""
    states = picker.local_variant_states(repo)
    if states is None:
        return None
    return {quant: ready for quant, (_, ready) in states.items()}


def prune_cache(cache, options):
    """Drop cache keys no longer backed by a loadable model.

    A key survives when the current listing offers it -- ``options`` already
    includes locally synthesized variants (fetch_options), so quants the server
    hides from /v1/models are kept -- or, for a repo absent from the listing
    entirely, when the offline GGUF inventory still reports that quant fully on
    disk. Absence must be CONFIRMED to prune: an unchecked inventory keeps the
    entry (a lost context measurement costs time to re-measure), and only a
    repo the server no longer knows at all is treated as gone."""
    wanted = {picker.canonical_id(o) for o in options}
    repos = {o["model"].split(":", 1)[0] for o in options}
    kept, removed = {}, []
    inventory = {}
    for key, value in cache.items():
        if key in wanted:
            kept[key] = value
            continue
        repo, _, variant = key.partition(":")
        keep = False  # assume stale unless something proves the model is still local
        if not (repo in repos or not variant):
            # Repo absent from the listing entirely: ask the disk. An unknown
            # repo stays stale; only a transport failure keeps the entry, so a
            # server hiccup never destroys measurements.
            try:
                if repo not in inventory:
                    inventory[repo] = picker.local_variant_states(repo)
                states = inventory[repo] or {}
                keep = bool(states.get(variant.lower(), ("", False))[1])
            except urllib.error.HTTPError as e:  # server reachable, repo unknown/removed
                if e.code != 404:
                    keep = True
            except (urllib.error.URLError, OSError):
                keep = True  # cannot check the disk; keep rather than lose a measurement
        if keep:
            kept[key] = value
        else:
            removed.append(key)
    return kept, sorted(removed)


def main():
    mode = "new" if "--new-only" in sys.argv[1:] else "all"
    settings_file = picker.resolve_settings()  # same file the launcher/picker use, exclusively
    if not URL or not KEY:
        print("claude-unsloth-update-models: UNSLOTH_API_KEY not set", file=sys.stderr)
        return 1

    options = picker.fetch_options()
    menu = picker.dedupe_menu(options)  # skip unversioned duplicates of listed variants
    if not menu:
        print("claude-unsloth-update-models: no chat models returned by the server", file=sys.stderr)
        return 1

    cache = picker.load_json(picker.CACHE)
    if mode == "new":
        settings_options = picker.load_json(settings_file).get("modelPicker", {})
        listed_ids = {o.get("model") for o in settings_options.get("options", [])}
        # A candidate is new when the current server listing has no picker
        # entry for it and neither live data nor the cache knows its window.
        # Models intentionally absent from the safe /model menu but previously
        # measured are not repeated, so this mode measures only genuinely new
        # models on each run.
        targets = [o for o in menu
                   if o["model"] not in listed_ids
                   and not picker.resolve_context(o["model"], options, cache)]
        if not targets:
            print("claude-unsloth-update-models: no new models need a context measurement")
            return 0
    else:
        targets = menu

    # Capture what is resident before unloading it: a currently loaded model is
    # proof that its files are already local, even for a non-GGUF entry whose
    # variant cannot be checked through the GGUF cache inventory. Then unload
    # whatever is resident so every measurement happens in isolation; a model
    # sharing VRAM with another reports a shrunken window.
    loaded_keys = set()
    try:
        for m in api("/api/inference/loaded-models").get("data", []):
            mid = str(m.get("id") or "")
            if not mid:
                continue
            quant = str(m.get("quant") or "").strip()
            loaded_keys.add(mid)
            if ":" not in mid and quant:
                loaded_keys.add(f"{mid}:{quant}")
            print(f"unloading {mid} (currently loaded) ...", flush=True)
            try:
                api("/api/inference/unload", {"model_path": mid.split(":", 1)[0]})
            except (urllib.error.URLError, OSError) as e:
                print(f"    could not unload ({e}); its measurement may be too small", flush=True)
    except (urllib.error.URLError, OSError) as e:
        print(f"could not list loaded models ({e}); continuing anyway", flush=True)

    # Never let a measurement sweep download anything. Only load entries that
    # the server's local GGUF inventory reports as complete, or that are already
    # resident. An unverifiable entry is skipped rather than risk a download.
    eligible, skipped = [], []
    inventory = {}
    for o in targets:
        mid = picker.canonical_id(o)
        if mid in loaded_keys or o["model"] in loaded_keys:
            eligible.append(o)
            continue

        repo, _, _ = o["model"].partition(":")
        variant = model_variant(o)
        if not variant:
            skipped.append(f"{mid}: no GGUF variant reported; cannot confirm it is already downloaded")
            continue

        try:
            if repo not in inventory:
                inventory[repo] = cached_variants(repo)
            states = inventory[repo]
        except (urllib.error.URLError, OSError, TimeoutError) as e:
            inventory[repo] = None
            skipped.append(f"{mid}: local cache could not be checked ({e}); load skipped to avoid downloading")
            continue

        available = states.get(variant.lower()) if states else False
        if states is None:
            skipped.append(f"{mid}: local cache could not be checked earlier; load skipped to avoid downloading")
        elif variant.lower() not in states:
            skipped.append(f"{mid}: {variant} is not present in the local GGUF cache; download skipped")
        elif not available:
            skipped.append(f"{mid}: {variant} is only partially downloaded; load skipped")
        else:
            eligible.append(o)

    print(f"Will load {len(eligible)} already-downloaded model(s) one at a time; Please wait...\n")
    ok, failed = 0, []
    for i, o in enumerate(eligible, 1):
        # cache/menu key: an unversioned server entry is an alias for the
        # default variant, so record its window under the variant's real id
        # (picker.canonical_id) -- otherwise measurements are stored where no
        # reader ever looks and the menu keeps showing "ctx unknown".
        mid = picker.canonical_id(o)
        repo, _, _ = o["model"].partition(":")
        variant = model_variant(o)
        expected_quant = variant.lower()
        payload = {"model_path": repo}
        if variant:
            payload["gguf_variant"] = variant
        print(f"[{i}/{len(eligible)}] loading {mid} ...", flush=True)
        started = time.time()
        try:
            api("/api/inference/load", payload, timeout=LOAD_TIMEOUT)
        except (urllib.error.URLError, OSError, TimeoutError) as e:
            print(f"    FAILED to load ({e}); trying next model", flush=True)
            failed.append(mid)
            continue

        # the window is only known once loaded: ask the server again
        ctx = None
        try:
            for m in api("/v1/models").get("data", []):
                listed_quant = str(m.get("quant") or "").strip().lower()
                if (m.get("id") == o["model"] or m.get("id") == mid
                        # studio may list the load under either spelling: bare
                        # repo id (variant in the "quant" field) or full
                        # repo:VARIANT -- accept both when they agree on quant
                        or (m.get("id") == repo and listed_quant in ("", expected_quant))):
                    ctx = m.get("context_length")
                    break
        except (urllib.error.URLError, OSError):
            pass
        elapsed = time.time() - started
        if ctx:
            cache[mid] = int(ctx)
            picker.save_cache(cache)  # save after each: survive a Ctrl-C partway
            ok += 1
            print(f"    loaded in {elapsed:.0f}s, context {picker.fmt_ctx(int(ctx))} -> cached", flush=True)
        else:
            failed.append(mid)
            print(f"    loaded in {elapsed:.0f}s but server reports no context_length", flush=True)

    if mode == "all":
        cache, removed = prune_cache(cache, options)
        if removed:
            picker.save_cache(cache)
            print(f"\nRemoved {len(removed)} stale cache entr{'y' if len(removed) == 1 else 'ies'}:")
            for key in removed:
                print(f"  - {key}")
    else:
        print("\nStale-cache cleanup skipped (use --update-models to update all).")

    # Regenerate the picker settings from the current server listing and the
    # cache just updated/pruned. This is best-effort: a failed refresh must not
    # discard successful context measurements.
    try:
        picker.refresh(settings_file)
    except Exception as e:
        print(f"claude-unsloth-update-models: could not refresh settings ({e})", file=sys.stderr)

    print(f"\nDone: {ok} cached, {len(failed)} failed, {len(skipped)} skipped (not already downloaded).")
    if skipped:
        print("Skipped:")
        for item in skipped:
            print(f"  - {item}")
    if failed:
        print("Failed: " + ", ".join(failed))
    if ok or mode == "all":
        print(f"Cache: {picker.CACHE}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
