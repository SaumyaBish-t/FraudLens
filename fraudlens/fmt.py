"""Display formatting shared by the CLI, renderer and API."""

from __future__ import annotations


def rupees(paise: int) -> str:
    """Indian digit grouping: 579999999 paise -> ₹57,99,999.99."""
    neg = paise < 0
    r, p = divmod(abs(int(paise)), 100)
    s = str(r)
    if len(s) > 3:
        head, tail = s[:-3], s[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        s = ",".join(groups) + "," + tail
    return f"{'-' if neg else ''}₹{s}.{p:02d}"
