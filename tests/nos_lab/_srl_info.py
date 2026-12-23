"""Reads of `sr_cli info` output shared by the SR Linux lab tests. Pure text, no lab."""


def port_own_lines(info_text):
    """The port's own settings in the output of `info /interface <port>`: every line
    outside a `subinterface <N> { ... }` block, closing braces and blank lines left out."""
    own = []
    depth = 0  # how many blocks deep inside a subinterface block; 0 is outside one
    for line in info_text.splitlines():
        words = line.split()
        if not words:
            continue
        if depth or (words[0] == "subinterface" and words[-1] == "{"):
            depth += (words[-1] == "{") - (words[-1] == "}")
        elif words[-1] != "}":
            own.append(" ".join(words))
    return own
