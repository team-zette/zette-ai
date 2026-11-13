"""원문 인용 비교용 문자열 도구."""


def locate_text(haystack: str, needle: str) -> str | None:
    """haystack 안에서 needle을 찾아 원문 그대로의 부분 문자열을 반환한다.

    공백(줄바꿈·전각 공백 포함) 차이는 무시하지만, 문자 순서는
    연속되어야 한다. 찾지 못하면 None을 반환한다.
    """
    if not isinstance(haystack, str) or not isinstance(needle, str):
        return None

    if not needle.strip():
        return None

    if needle in haystack:
        return needle

    kept = [
        (index, char)
        for index, char in enumerate(haystack)
        if not char.isspace()
    ]
    target = "".join(char for char in needle if not char.isspace())
    flat = "".join(char for _, char in kept)

    position = flat.find(target)

    if position < 0:
        return None

    start = kept[position][0]
    end = kept[position + len(target) - 1][0] + 1

    return haystack[start:end]


def contains_text(haystack: str, needle: str) -> bool:
    return locate_text(haystack, needle) is not None