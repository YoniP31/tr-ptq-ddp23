"""
infra/emit.py — Helpers for generating C headers from numpy arrays.
"""

import numpy as np


def c_array(name: str, arr, ctype: str = "int8_t") -> str:
    """Return a 'static const <ctype> <name>[...] = {...};' string."""
    flat = np.asarray(arr).flatten().tolist()
    shape = "".join(f"[{s}]" for s in np.asarray(arr).shape)
    vals  = ", ".join(str(int(v)) for v in flat)
    return f"static const {ctype} {name}{shape} = {{{vals}}};"


def c_define(name: str, value) -> str:
    return f"#define {name:<22} {value}"


def write_header(path: str, sections: list, guard: str = None) -> None:
    """Write a C header file from a list of section strings."""
    guard = guard or path.split("/")[-1].upper().replace(".", "_")
    lines = [
        f"// AUTO-GENERATED — DO NOT EDIT",
        f"#ifndef {guard}",
        f"#define {guard}",
        "#include <stdint.h>",
        "",
    ]
    for section in sections:
        lines.append(section)
        lines.append("")
    lines.append(f"#endif // {guard}")
    with open(path, "w") as f:
        f.write("\n".join(lines) + "\n")