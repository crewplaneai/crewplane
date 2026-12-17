def find_exception[E: BaseException](
    error: BaseException | None, error_type: type[E]
) -> E | None:
    """Find a matching exception among grouped and chained failures."""
    pending = [error] if error is not None else []
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, error_type):
            return current
        if isinstance(current, BaseExceptionGroup):
            pending.extend(current.exceptions)
        for related in (current.__cause__, current.__context__):
            if related is not None:
                pending.append(related)
    return None
