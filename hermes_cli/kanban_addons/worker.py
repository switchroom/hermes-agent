"""Choose a card's per-run model and provider without passing builder overrides into review."""


def run_pin(task, config, review: bool) -> tuple[str | None, str | None]:
    """``(model, provider)`` pinned for ONE run, or ``(None, None)`` for the profile's own model.

    An implementer or fix round runs the card's ``--model``/``--provider`` pin, else
    ``kanban.worker_model``/``worker_provider``. A review run never inherits the implementer's pin
    (the builder must not check its own work): it runs ``kanban.review_model``/``review_provider``,
    else the profile's own model. A provider never comes without a model."""
    block = config.get('kanban')
    block = block if isinstance(block, dict) else {}

    def _text(key):
        value = block.get(key)
        return value.strip() if isinstance(value, str) else ''

    if review:
        model, provider = _text('review_model'), _text('review_provider')
    elif task.model_override:
        return task.model_override, task.provider_override or None
    else:
        model, provider = _text('worker_model'), _text('worker_provider')
    return (model, provider or None) if model else (None, None)


def is_review_run(task, board: str | None) -> bool:
    """Whether the card's current run was claimed from the review lane (the dispatcher's own marker)."""
    if task.current_run_id is None:
        return False
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect_closing
    with connect_closing(board=board) as conn:
        return kb._retry_status_for_run(conn, task.id, task.current_run_id) == 'review'
