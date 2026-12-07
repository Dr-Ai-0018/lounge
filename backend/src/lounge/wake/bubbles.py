"""Split a complete reply into chat messages without breaking fenced code."""

import re

MAX_BUBBLES = 8
OPEN_FENCE = re.compile(r"(`{3,})[^`]*")


def split_bubbles(body: str) -> list[str]:
    bubbles: list[str] = []
    code: list[str] = []
    fence_width = 0
    for line in body.splitlines():
        stripped = line.strip()
        if code:
            code.append(line)
            if len(stripped) >= fence_width and not stripped.strip("`"):
                bubbles.append("\n".join(code))
                code.clear()
        elif fence := OPEN_FENCE.fullmatch(stripped):
            fence_width = len(fence[1])
            code.append(stripped)
        elif stripped:
            if stripped.endswith("。") and not stripped.endswith("。。"):
                stripped = stripped[:-1].rstrip()
            if stripped:
                bubbles.append(stripped)
    if code:
        bubbles.append("\n".join(code))
    if len(bubbles) > MAX_BUBBLES:
        bubbles[MAX_BUBBLES - 1 :] = ["\n".join(bubbles[MAX_BUBBLES - 1 :])]
    return bubbles
