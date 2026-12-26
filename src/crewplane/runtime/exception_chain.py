def find_exception[E: BaseException](
    error: BaseException | None,
    error_type: type[E],
    context_boundary: BaseException | None = None,
) -> E | None:
    """Search groups and causes, stopping implicit chains at the caller's handler."""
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
        if current.__cause__ is not None:
            pending.append(current.__cause__)
        context = current.__context__
        if context is not None and context is not context_boundary:
            pending.append(context)
    return None
