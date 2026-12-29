"""Inject GitHub Actions Notion secrets into the source before Nuitka builds."""

import os
import re
from pathlib import Path


NT_SECRET_NAMES = ("NT_TOKEN", "NT_DBID", "NT_CFID")


def inject_nt_defaults(source, values):
    """Replace the empty Notion defaults with build-time values."""
    updated_source = source
    for name in NT_SECRET_NAMES:
        value = values.get(name, "")
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"Missing required build value for {name}.")

        pattern = re.compile(rf'("{re.escape(name)}"\s*:\s*)""')
        updated_source, replacements = pattern.subn(
            lambda match, value=value: f"{match.group(1)}{value!r}",
            updated_source,
        )
        if replacements != 1:
            raise ValueError(f"Expected one empty default for {name}, found {replacements}.")

    return updated_source


def main():
    values = {name: os.environ.get(name, "") for name in NT_SECRET_NAMES}
    source_path = Path(__file__).resolve().parents[1] / "query_tool" / "utils" / "nt_sn.py"

    with source_path.open("r", encoding="utf-8", newline="") as source_file:
        source = source_file.read()

    updated_source = inject_nt_defaults(source, values)
    with source_path.open("w", encoding="utf-8", newline="") as source_file:
        source_file.write(updated_source)

    print("Injected Notion build configuration into application source.")


if __name__ == "__main__":
    main()
