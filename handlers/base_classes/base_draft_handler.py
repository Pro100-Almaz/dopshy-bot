from integrations.repo import postgres


class BaseDraftHandler:
    def __init__(self, bot_name: str):
        self.BOT_NAME = bot_name

    def update_draft_in_db(self, booking_id: int | None, data: dict,
                           clear_times: bool = False) -> None:
        """Persist the merged data back to the draft row in PostgreSQL.

        None values are skipped (never overwrite collected data), except
        time_start/time_end when clear_times is set: those are written as NULL."""
        if booking_id is None:
            return

        update_fields: dict = {}
        for key in ("date", "time_start", "time_end", "field",
                     "players", "customer_name", "format"):
            if data.get(key) is not None:
                update_fields[key] = data[key]
        if clear_times:
            update_fields["time_start"] = update_fields["time_end"] = None

        if update_fields:
            postgres.update_draft(self.BOT_NAME, booking_id, **update_fields)
