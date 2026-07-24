#!/usr/bin/env python3
"""Catch static DOM selectors that point at missing element IDs."""
import re
from pathlib import Path

document = Path("frontend/index.html").read_text(encoding="utf-8")
element_ids = set(re.findall(r'\bid="([A-Za-z][\w:.-]*)"', document))
selector_ids = set(re.findall(r"\$\('#([A-Za-z][\w:.-]*)'\)", document))
missing = sorted(selector_ids - element_ids)
if missing:
    raise SystemExit("Missing frontend element IDs: " + ", ".join(missing))
print(f"Frontend selector check passed ({len(selector_ids)} IDs)")
