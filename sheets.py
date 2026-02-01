from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

import gspread
from google.oauth2.service_account import Credentials


def _now_msk_str() -> str:
    """
    Возвращает текущее время в Москве.
    Формат: YYYY-MM-DD HH:MM:SS (MSK)
    Работает и на Windows (даже если нет tz базы).
    """
    # Сначала пытаемся использовать ZoneInfo (IANA), если доступно
    try:
        from zoneinfo import ZoneInfo  # Python 3.9+
        dt = datetime.now(ZoneInfo("Europe/Moscow"))
    except Exception:
        # Фоллбек: фиксированный UTC+3 (MSK без перехода на летнее время)
        dt = datetime.now(timezone.utc).astimezone(timezone(timedelta(hours=3)))

    return dt.strftime("%Y-%m-%d %H:%M:%S")


@dataclass
class SheetsLogger:
    sheet_id: str
    creds_file: str
    worksheet_name: str = "Teams"
    events_sheet_name: str = "Events"

    def __post_init__(self) -> None:
        scopes = [
            "https://www.googleapis.com/auth/spreadsheets",
            "https://www.googleapis.com/auth/drive",
        ]
        creds = Credentials.from_service_account_file(self.creds_file, scopes=scopes)
        self.gc = gspread.authorize(creds)
        self.sh = self.gc.open_by_key(self.sheet_id)

        # лист с командами
        try:
            self.ws = self.sh.worksheet(self.worksheet_name)
        except Exception:
            self.ws = self.sh.add_worksheet(title=self.worksheet_name, rows=1000, cols=10)
            self.ws.append_row(["team", "score", "deducted", "hints_used", "wrong_attempts", "updated_at_msk"])

        # лист с событиями
        try:
            self.ev = self.sh.worksheet(self.events_sheet_name)
        except Exception:
            self.ev = self.sh.add_worksheet(title=self.events_sheet_name, rows=2000, cols=10)
            self.ev.append_row(["time_msk", "team", "event", "delta", "details"])

    def _find_team_row(self, team: str) -> Optional[int]:
        # Ищем команду в 1 колонке (team)
        values = self.ws.col_values(1)
        # values[0] - заголовок
        for i, v in enumerate(values[1:], start=2):
            if (v or "").strip() == team:
                return i
        return None

    def upsert_team(self, team: str, score: int, deducted: int, hints_used: int, wrong_attempts: int) -> None:
        ts = _now_msk_str()
        row_values = [team, score, deducted, hints_used, wrong_attempts, ts]

        row = self._find_team_row(team)
        if row is None:
            self.ws.append_row(row_values)
        else:
            # Пишем сразу весь диапазон A..F одной операцией
            self.ws.update(f"A{row}:F{row}", [row_values])

    def log_event(self, team: str, event: str, delta: int, details: str = "") -> None:
        ts = _now_msk_str()
        self.ev.append_row([ts, team, event, delta, details])
