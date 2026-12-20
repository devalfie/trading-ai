"""Render docs/configuration.md from the registry (``trading-ai config docs --write``)."""

from __future__ import annotations

from trading_ai.settings.registry import SECTIONS, VARS

HEADER = """# Configuration reference

Generated from `src/trading_ai/settings/registry.py` by `trading-ai config docs --write`.
Don't edit by hand: a test fails when this file and the registry differ.

Put values in `.env` (start from `.env.example`, then `chmod 600 .env`) or in the
service environment. Check them with:

```bash
trading-ai config check            # every problem at once, secrets never printed
trading-ai config check --live     # also the rules for real-money trading
trading-ai config show             # effective values, secrets as ***
```

**Secrets from files.** Every variable marked *secret* also accepts `<NAME>_FILE`
pointing at a file that holds the value (Docker secrets, systemd
`LoadCredential=`). The file wins over a plain `<NAME>`. Secret values are
masked as `***` in every log line.
"""


def render() -> str:
    parts = [HEADER]
    for key, title in SECTIONS.items():
        rows = [v for v in VARS if v.section == key]
        if not rows:
            continue
        parts.append(f"\n## {title}\n\n| Variable | Default | Secret | Meaning |\n|---|---|---|---|")
        for v in rows:
            default = f"`{v.default}`" if v.default else ""
            parts.append(f"| `{v.name}` | {default} | {'yes' if v.secret else ''} | "
                         f"{v.help.replace('|', '/')} |")
    return "\n".join(parts) + "\n"
