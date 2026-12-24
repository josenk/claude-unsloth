#!/usr/bin/env python3
"""Pick the default model -- the anchor for both claude's compaction sizing
and the safe /model menu (which only offers the default plus models with a
context window at least as large).

The claude-unsloth launcher runs this on EVERY launch: it shows the model
list (unversioned duplicates removed), marks the current default (the
claude-unsloth settings file's top-level "model" key), ENTER keeps it (or
takes the first entry when no default is set yet), a number sets a new
default.

Writes that same "model" key -- exclusively in the claude-unsloth settings
file ($CLAUDE_UNSLOTH_SETTINGS, default ~/.claude/settings-unsloth.json).
Regular claude's own ~/.claude/settings.json is never read or written here,
so cloud defaults and local defaults cannot contaminate each other.

Also usable directly:
  claude-unsloth-set-default.py              # interactive
  claude-unsloth-set-default.py <model-id>   # set directly
"""
import importlib.util
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location(
    "claude_unsloth_picker", os.path.join(HERE, "claude-unsloth-picker.py"))
picker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(picker)


def write_default(model_id, settings_path):
    """Set the default in the claude-unsloth settings file's "model" key --
    never in regular claude's own user settings."""
    settings = picker.load_json(settings_path)
    settings["model"] = model_id
    tmp = settings_path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(settings, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, settings_path)


def describe(o):
    return f"{picker.fmt_ctx(int(o['ctx']))} ctx" if o.get("ctx") else "ctx unknown"


def main(argv):
    if not picker.URL or not picker.KEY:
        print("claude-unsloth-set-default: UNSLOTH_API_KEY not set", file=sys.stderr)
        return 0  # never block a launch

    # argv here is a model id (direct-set mode), so the settings file comes
    # from env/default only -- never from an argument position.
    settings_file = picker.resolve_settings()
    options = picker.dedupe_menu(picker.fetch_options())  # drop unversioned duplicates
    if not options:
        print("claude-unsloth-set-default: no chat models returned by the server", file=sys.stderr)
        return 0
    cache = picker.load_json(picker.CACHE)
    for o in options:
        o["ctx"] = o.get("context_length") or cache.get(picker.canonical_id(o))

    current = picker.load_json(settings_file).get("model")
    current_on_list = next((o for o in options if o["model"] == current), None)

    # direct set:  ... <model-id>
    if argv:
        choice = next((o for o in options if o["model"] == argv[0]), None)
        if choice is None:
            print(f"claude-unsloth-set-default: unknown model '{argv[0]}'", file=sys.stderr)
            return 1
        if choice["model"] != current:
            write_default(choice["model"], settings_file)
            print(f"Default set to {choice['model']} ({describe(choice)}).")
        else:
            print(f"Default is already {choice['model']}.")
        return 0

    # interactive menu -- skipped when there is no terminal to ask on
    if not sys.stdin.isatty():
        if current_on_list:
            return 0  # keep the current default silently
        write_default(options[0]["model"], settings_file)
        print(f"claude-unsloth-set-default: no default set; using {options[0]['model']}")
        return 0

    print("Default model (anchors claude's context sizing and the safe /model list):")
    if current_on_list:
        print(f"  current: {current} ({describe(current_on_list)})")
    elif current:
        print(f"  current default '{current}' is not on the server; ENTER picks the first entry")
    else:
        print("  no default set yet; ENTER picks the first entry")
    print()
    for i, o in enumerate(options, 1):
        mark = "  <- default" if o["model"] == current else ""
        print(f"  {i}. {o['label']:<40} {describe(o)}{mark}")
    print()

    keep = current if current_on_list else options[0]["model"]
    try:
        answer = input(f"Press ENTER to keep, or a number to change (q to skip): ").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return 0

    if not answer:
        if not current_on_list:
            write_default(keep, settings_file)
            print(f"Default set to {keep}.")
        return 0
    if answer.lower() == "q":
        return 0
    if not answer.isdigit() or not 1 <= int(answer) <= len(options):
        print(f"claude-unsloth-set-default: '{answer}' is not 1-{len(options)}; keeping {keep or 'no default'}.")
        return 0

    choice = options[int(answer) - 1]
    if choice["model"] != current:
        write_default(choice["model"], settings_file)
        print(f"Default set to {choice['model']} ({describe(choice)}).")
    else:
        print(f"Default is already {choice['model']}.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
