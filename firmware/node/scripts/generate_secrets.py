Import("env")  # noqa: F821

from pathlib import Path
import re

project_dir = Path(env["PROJECT_DIR"]).resolve()  # noqa: F821
root = project_dir.parents[1]
secrets_path = root / "secrets.yaml"
if not secrets_path.exists():
    raise SystemExit(f"Missing {secrets_path} (copy secrets.example.yaml)")

text = secrets_path.read_text(encoding="utf-8")
match = re.search(r'^\s*espnow_key:\s*"?([^"\n]+)"?\s*$', text, re.MULTILINE)
if not match:
    raise SystemExit("espnow_key not found in secrets.yaml")
key = match.group(1).strip()

out = Path(env["PROJECT_DIR"]) / "include" / "secrets.h"  # noqa: F821
out.parent.mkdir(parents=True, exist_ok=True)
out.write_text(
    '#pragma once\n'
    f'#define VSTAT_ESPNOW_KEY "{key}"\n',
    encoding="utf-8",
)
