#!/usr/bin/env python3
"""MercyMed Staff CMS Server (--offline + Antigravity SDK).

Serves the untouched MercyMed site alongside the toggleable Staff CMS side panel
(cms.html + cms.css). All direct clicks, edits, live previews, and Approve & Save
actions use 0 AI tokens and persist ONLY to cms_data.json so index.html,
styles.css, script.js, and images/ remain 100% untouched.

Usage:
    python3 app.py --offline          # Zero external dependencies, 0 tokens
    python3 app.py                    # Enables optional Antigravity SDK helper
    python3 app.py --offline --port 8080
"""

from __future__ import annotations

import argparse
import os
import asyncio
from datetime import datetime, timezone
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
CMS_DATA_FILE = BASE_DIR / "cms_data.json"
TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})$")

# Optional Antigravity SDK import (disabled in --offline mode)
try:
    from google.antigravity import Agent, LocalAgentConfig  # type: ignore

    SDK_INSTALLED = True
except ImportError:
    Agent = None  # type: ignore
    LocalAgentConfig = None  # type: ignore
    SDK_INSTALLED = False


def parse_time_minutes(value: Any) -> int | None:
    """Validate 24-hour HH:MM (00:00..23:59). Blocks fake times like 27:00."""
    if not isinstance(value, str):
        return None
    match = TIME_RE.match(value.strip())
    if not match:
        return None
    hours = int(match.group(1))
    minutes = int(match.group(2))
    if hours < 0 or hours > 23 or minutes < 0 or minutes > 59:
        return None
    return hours * 60 + minutes


def validate_payload(payload: dict[str, Any]) -> tuple[list[str], dict[str, Any]]:
    """Validate Opening Hours and Team Cards before saving."""
    errors: list[str] = []
    clean_hours: list[dict[str, Any]] = []
    clean_team: list[dict[str, Any]] = []

    raw_hours = payload.get("opening_hours")
    if not isinstance(raw_hours, list):
        errors.append("opening_hours must be a list.")
    else:
        for idx, row in enumerate(raw_hours, start=1):
            if not isinstance(row, dict):
                errors.append(f"Hours row {idx} must be an object.")
                continue
            day = str(row.get("day", "")).strip()
            closed = bool(row.get("closed", False))
            open_time = str(row.get("open", "")).strip()
            close_time = str(row.get("close", "")).strip()

            if not day:
                errors.append(f"Hours row {idx}: day label is required.")
            if not closed:
                open_min = parse_time_minutes(open_time)
                close_min = parse_time_minutes(close_time)
                if open_min is None:
                    errors.append(
                        f"Hours row {idx}: invalid open time '{open_time}' (use 00:00–23:59)."
                    )
                if close_min is None:
                    errors.append(
                        f"Hours row {idx}: invalid close time '{close_time}' (use 00:00–23:59)."
                    )
                if open_min is not None and close_min is not None and close_min <= open_min:
                    errors.append(
                        f"Hours row {idx}: close time '{close_time}' must be after open time '{open_time}'."
                    )

            clean_hours.append(
                {
                    "day": day,
                    "open": "" if closed else open_time,
                    "close": "" if closed else close_time,
                    "closed": closed,
                }
            )

    raw_team = payload.get("team_cards")
    if not isinstance(raw_team, list):
        errors.append("team_cards must be a list.")
    else:
        for idx, card in enumerate(raw_team, start=1):
            if not isinstance(card, dict):
                errors.append(f"Team card {idx} must be an object.")
                continue
            name = str(card.get("name", "")).strip()
            role = str(card.get("role", "")).strip()
            if not name:
                errors.append(f"Team card {idx}: name is required.")
            if not role:
                errors.append(f"Team card {idx}: role is required.")
            clean_team.append(
                {
                    "name": name,
                    "role": role,
                    "bio": str(card.get("bio", "")).strip(),
                    "languages": str(card.get("languages", "")).strip(),
                    "extraLanguages": str(card.get("extraLanguages", "")).strip(),
                    "photo": str(card.get("photo", "")).strip(),
                    "bookable": bool(card.get("bookable", False)),
                }
            )

    return errors, {"opening_hours": clean_hours, "team_cards": clean_team}


def load_saved_cms_data() -> dict[str, Any]:
    if CMS_DATA_FILE.exists():
        try:
            data = json.loads(CMS_DATA_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, json.JSONDecodeError):
            pass
    return {"opening_hours": None, "team_cards": None, "saved_at": None}


def apply_plain_english_offline(
    prompt: str,
    opening_hours: list[dict[str, Any]],
    team_cards: list[dict[str, Any]],
) -> tuple[bool, dict[str, Any]]:
    """Deterministic 0-token plain-English command parser for Opening Hours & Team Cards."""
    text = prompt.strip()
    hours = [dict(r) for r in opening_hours]
    team = [dict(c) for c in team_cards]

    # 1. Check for any time tokens first so fake times like 27:00 are caught with a clear message
    time_tokens = re.findall(r"\b\d{1,2}:\d{2}\b", text)
    for tok in time_tokens:
        if parse_time_minutes(tok) is None:
            return False, {
                "ok": False,
                "blocked": True,
                "error": f"Blocked fake time '{tok}': hours must be 00–23 and minutes 00–59.",
            }

    # 2. Opening Hours: "Set/Change/Add/Open <Day> <HH:MM> to/- <HH:MM>"
    hours_match = re.search(
        r"(?:set|change|update|add|open)?\s*"
        r"([A-Za-z][A-Za-z\s–-]{1,30}?)\s+"
        r"(?:hours\s+)?(?:from\s+|to\s+)?"
        r"(\d{1,2}:\d{2})\s*(?:to|-|–|until)\s*(\d{1,2}:\d{2})",
        text,
        flags=re.IGNORECASE,
    )
    if hours_match:
        day_label = hours_match.group(1).strip(" :,-")
        open_t = hours_match.group(2).strip()
        close_t = hours_match.group(3).strip()
        # Normalize single-digit hour like 9:00 -> 09:00
        if len(open_t) == 4:
            open_t = "0" + open_t
        if len(close_t) == 4:
            close_t = "0" + close_t

        updated = False
        for row in hours:
            if row.get("day", "").strip().lower() == day_label.lower():
                row["open"] = open_t
                row["close"] = close_t
                row["closed"] = False
                updated = True
                break
        if not updated:
            hours.append({"day": day_label, "open": open_t, "close": close_t, "closed": False})

        errors, cleaned = validate_payload({"opening_hours": hours, "team_cards": team})
        if errors:
            return False, {"ok": False, "blocked": True, "error": errors[0], "errors": errors}

        action_word = "Updated" if updated else "Added"
        return True, {
            "ok": True,
            "section": "hours",
            "summary": f"{action_word} {day_label}: {open_t}–{close_t}. Review live preview and click Approve & Save.",
            "opening_hours": cleaned["opening_hours"],
            "team_cards": cleaned["team_cards"],
            "tokens_used": 0,
        }

    # 3. Opening Hours: "Close <Day>" or "Set <Day> closed"
    close_match = re.search(
        r"(?:close|mark)\s+([A-Za-z][A-Za-z\s–-]{1,30}?)(?:\s+as\s+closed|\s+closed)?$"
        r"|(?:set|change)\s+([A-Za-z][A-Za-z\s–-]{1,30}?)\s+(?:to\s+)?closed$",
        text,
        flags=re.IGNORECASE,
    )
    if close_match:
        day_label = (close_match.group(1) or close_match.group(2) or "").strip(" :,-")
        updated = False
        for row in hours:
            if row.get("day", "").strip().lower() == day_label.lower():
                row["open"] = ""
                row["close"] = ""
                row["closed"] = True
                updated = True
                break
        if not updated:
            hours.append({"day": day_label, "open": "", "close": "", "closed": True})
        errors, cleaned = validate_payload({"opening_hours": hours, "team_cards": team})
        if errors:
            return False, {"ok": False, "blocked": True, "error": errors[0], "errors": errors}
        return True, {
            "ok": True,
            "section": "hours",
            "summary": f"Marked {day_label} as Closed. Review live preview and click Approve & Save.",
            "opening_hours": cleaned["opening_hours"],
            "team_cards": cleaned["team_cards"],
            "tokens_used": 0,
        }

    # 4. Opening Hours remove: "Remove/Delete <Day> hours/row"
    rm_hour_match = re.search(
        r"(?:remove|delete)\s+([A-Za-z][A-Za-z\s–-]{1,30}?)\s+(?:hours|row)$",
        text,
        flags=re.IGNORECASE,
    )
    if rm_hour_match:
        day_label = rm_hour_match.group(1).strip(" :,-")
        new_hours = [r for r in hours if day_label.lower() not in r.get("day", "").lower()]
        if len(new_hours) == len(hours):
            return False, {"ok": False, "error": f"Could not find an opening hours row matching '{day_label}'."}
        errors, cleaned = validate_payload({"opening_hours": new_hours, "team_cards": team})
        if errors:
            return False, {"ok": False, "blocked": True, "error": errors[0], "errors": errors}
        return True, {
            "ok": True,
            "section": "hours",
            "summary": f"Removed opening hours row for {day_label}. Review live preview and click Approve & Save.",
            "opening_hours": cleaned["opening_hours"],
            "team_cards": cleaned["team_cards"],
            "tokens_used": 0,
        }

    # 5. Team Cards: "Add <Name> as <Role>" or "Add <Name> - <Role>"
    add_team_match = re.search(
        r"^add\s+(.+?)\s+(?:as|role|:|-|–)\s+(.+)$",
        text,
        flags=re.IGNORECASE,
    )
    if add_team_match:
        name = add_team_match.group(1).strip(" ,.-")
        role = add_team_match.group(2).strip(" ,.")
        team.append(
            {
                "name": name,
                "role": role,
                "bio": f"{role} specialist at MercyMed Bishkek.",
                "languages": "Languages: Kyrgyz · Russian · English",
                "extraLanguages": "",
                "photo": "",
                "bookable": True,
            }
        )
        errors, cleaned = validate_payload({"opening_hours": hours, "team_cards": team})
        if errors:
            return False, {"ok": False, "blocked": True, "error": errors[0], "errors": errors}
        return True, {
            "ok": True,
            "section": "team",
            "selected_team_index": len(cleaned["team_cards"]) - 1,
            "summary": f"Added {name} ({role}) to Team Cards. Review live preview and click Approve & Save.",
            "opening_hours": cleaned["opening_hours"],
            "team_cards": cleaned["team_cards"],
            "tokens_used": 0,
        }

    # 6. Team Cards: "Remove/Delete <Name>"
    rm_team_match = re.search(r"^(?:remove|delete)\s+(.+)$", text, flags=re.IGNORECASE)
    if rm_team_match:
        target = rm_team_match.group(1).strip(" ,.")
        # Try matching team member first, then opening hours row
        new_team = [c for c in team if target.lower() not in c.get("name", "").lower()]
        if len(new_team) < len(team):
            errors, cleaned = validate_payload({"opening_hours": hours, "team_cards": new_team})
            if errors:
                return False, {"ok": False, "blocked": True, "error": errors[0], "errors": errors}
            return True, {
                "ok": True,
                "section": "team",
                "selected_team_index": 0,
                "summary": f"Removed team member matching '{target}'. Review live preview and click Approve & Save.",
                "opening_hours": cleaned["opening_hours"],
                "team_cards": cleaned["team_cards"],
                "tokens_used": 0,
            }
        new_hours = [r for r in hours if target.lower() not in r.get("day", "").lower()]
        if len(new_hours) < len(hours):
            errors, cleaned = validate_payload({"opening_hours": new_hours, "team_cards": team})
            if errors:
                return False, {"ok": False, "blocked": True, "error": errors[0], "errors": errors}
            return True, {
                "ok": True,
                "section": "hours",
                "summary": f"Removed opening hours row matching '{target}'. Review live preview and click Approve & Save.",
                "opening_hours": cleaned["opening_hours"],
                "team_cards": cleaned["team_cards"],
                "tokens_used": 0,
            }
        return False, {"ok": False, "error": f"No team member or opening hours row matched '{target}'."}

    return False, {
        "ok": False,
        "error": (
            'Try commands like: "Set Saturday 10:00 to 14:00", "Close Sunday", '
            '"Add Dr. Timur as Dentist", or "Remove Dr. Timur".'
        ),
    }


async def run_antigravity_assist(
    prompt: str,
    opening_hours: list[dict[str, Any]],
    team_cards: list[dict[str, Any]],
) -> dict[str, Any]:
    """Optional read-only Antigravity SDK structured CMS editor (never writes site files)."""
    if not SDK_INSTALLED or Agent is None or LocalAgentConfig is None:
        raise RuntimeError(
            "google-antigravity SDK is not installed. Run: pip install -r requirements.txt"
        )
    # Read-only config (no write capabilities) so MercyMed files stay untouched.
    config = LocalAgentConfig(
        system_instructions=(
            "You are a MercyMed Staff CMS assistant. Given a plain-English edit request and "
            "the current opening_hours and team_cards JSON, return ONLY valid JSON with keys: "
            "section ('hours' or 'team'), summary (short string), opening_hours (list), team_cards (list). "
            "Never output times outside 00:00-23:59."
        )
    )
    user_msg = json.dumps(
        {
            "request": prompt,
            "opening_hours": opening_hours,
            "team_cards": team_cards,
        },
        ensure_ascii=False,
    )
    chunks: list[str] = []
    async with Agent(config) as agent:
        response = await agent.chat(user_msg)
        async for token in response:
            chunks.append(token)
    raw_text = "".join(chunks).strip()
    # Extract JSON block if wrapped in markdown fences
    json_match = re.search(r"\{.*\}", raw_text, flags=re.S)
    if not json_match:
        raise ValueError("Antigravity SDK did not return valid JSON.")
    parsed = json.loads(json_match.group(0))
    if not isinstance(parsed, dict):
        raise ValueError("Antigravity SDK response must be a JSON object.")
    return parsed


def make_handler(offline_mode: bool):
    class CMSRequestHandler(SimpleHTTPRequestHandler):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, directory=str(BASE_DIR), **kwargs)

        def _send_json(self, status_code: int, body: dict[str, Any]) -> None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _read_json_body(self) -> dict[str, Any] | None:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 1_000_000:
                return None
            raw = self.rfile.read(length)
            try:
                parsed = json.loads(raw.decode("utf-8"))
                return parsed if isinstance(parsed, dict) else None
            except (UnicodeDecodeError, json.JSONDecodeError):
                return None

        def do_GET(self) -> None:
            if self.path == "/":
                self.send_response(302)
                self.send_header("Location", "/cms.html")
                self.end_headers()
                return

            if self.path == "/api/status":
                self._send_json(
                    200,
                    {
                        "offline": offline_mode,
                        "sdk_available": (not offline_mode) and SDK_INSTALLED,
                        "tokens_used": 0,
                        "has_saved_data": CMS_DATA_FILE.exists(),
                    },
                )
                return

            if self.path == "/api/cms-data":
                self._send_json(200, load_saved_cms_data())
                return

            super().do_GET()

        def do_POST(self) -> None:
            if self.path == "/api/save":
                payload = self._read_json_body()
                if payload is None:
                    self._send_json(400, {"ok": False, "errors": ["Invalid JSON body."]})
                    return

                errors, cleaned = validate_payload(payload)
                if errors:
                    self._send_json(400, {"ok": False, "errors": errors})
                    return

                saved_at = datetime.now(timezone.utc).isoformat()
                record = {
                    "opening_hours": cleaned["opening_hours"],
                    "team_cards": cleaned["team_cards"],
                    "saved_at": saved_at,
                }
                CMS_DATA_FILE.write_text(
                    json.dumps(record, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "saved_at": saved_at,
                        "tokens_used": 0,
                        "storage": CMS_DATA_FILE.name,
                    },
                )
                return

            if self.path == "/api/ai-assist":
                payload = self._read_json_body()
                if payload is None:
                    self._send_json(400, {"ok": False, "error": "Invalid JSON body."})
                    return

                prompt = str(payload.get("prompt", "")).strip()
                if not prompt:
                    self._send_json(400, {"ok": False, "error": "Please type an instruction first."})
                    return

                current_hours = payload.get("opening_hours") or []
                current_team = payload.get("team_cards") or []
                if not isinstance(current_hours, list) or not isinstance(current_team, list):
                    self._send_json(400, {"ok": False, "error": "opening_hours and team_cards must be lists."})
                    return

                # Online Antigravity SDK path (falls back to offline parser if --offline or SDK not installed)
                if (not offline_mode) and SDK_INSTALLED:
                    # Block obvious fake times before even spending tokens
                    for tok in re.findall(r"\b\d{1,2}:\d{2}\b", prompt):
                        if parse_time_minutes(tok) is None:
                            self._send_json(
                                400,
                                {
                                    "ok": False,
                                    "blocked": True,
                                    "error": f"Blocked fake time '{tok}': hours must be 00–23 and minutes 00–59.",
                                },
                            )
                            return
                    try:
                        sdk_result = asyncio.run(
                            run_antigravity_assist(prompt, current_hours, current_team)
                        )
                        errors, cleaned = validate_payload(sdk_result)
                        if errors:
                            self._send_json(
                                400,
                                {"ok": False, "blocked": True, "error": errors[0], "errors": errors},
                            )
                            return
                        section = sdk_result.get("section", "hours")
                        if section not in ("hours", "team"):
                            section = "hours"
                        self._send_json(
                            200,
                            {
                                "ok": True,
                                "mode": "sdk",
                                "section": section,
                                "summary": str(sdk_result.get("summary", "AI preview ready. Click Approve & Save.")),
                                "opening_hours": cleaned["opening_hours"],
                                "team_cards": cleaned["team_cards"],
                            },
                        )
                        return
                    except Exception:
                        # Safe fallback to deterministic local parser if SDK call fails
                        pass

                ok, result = apply_plain_english_offline(prompt, current_hours, current_team)
                result["mode"] = "offline" if offline_mode else "local"
                self._send_json(200 if ok else 400, result)
                return

            self._send_json(404, {"ok": False, "error": "Not found"})

    return CMSRequestHandler


def main() -> None:
    parser = argparse.ArgumentParser(description="MercyMed Staff CMS Server")
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Run strictly offline with 0 AI tokens and no external SDK calls.",
    )
    parser.add_argument("--host", default="0.0.0.0", help="Host to bind (default: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", 8000)), help="Port to bind (default: $PORT or 8000)")
    args = parser.parse_args()

    mode_label = (
        "OFFLINE (0 tokens)"
        if args.offline
        else ("ANTIGRAVITY SDK READY" if SDK_INSTALLED else "LOCAL (install google-antigravity for SDK)")
    )
    server = ThreadingHTTPServer((args.host, args.port), make_handler(args.offline))
    print(f"MercyMed Staff CMS running at http://{args.host}:{args.port}/cms.html [{mode_label}]")
    print("MercyMed site files (index.html, styles.css, script.js) remain 100% untouched.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down MercyMed Staff CMS.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
