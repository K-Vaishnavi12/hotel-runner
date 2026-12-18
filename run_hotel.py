"""
Runs one day at the front desk.

The hotel page gives you a key. Put that key, and nothing else, in key.txt
next to this file. Start a practice day on the page, then:

    python run_hotel.py

What this actually does, in the order a person on the desk would do it:
  - give every arrival a room that is free, clean, and big enough
  - keep floor 1 for guests who cannot do stairs
  - read the booking note and follow it when it changes the room
  - keep both cleaners moving, and the repair person when something is broken
  - answer messages, and call the manager for refunds or anyone who might be hurt
  - when the plain-English notice arrives, clear the rooms it names before the deadline

Python's own libraries are enough. The hotel API is a small JSON service.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE = "https://ai-interview.azzurrohotels.com/api/hotel/v1"
HERE = Path(__file__).resolve().parent

# 20 rooms. Last digit says the size: 1 and 2 single, 3 and 4 double, 5 family.
ROOMS = [floor * 100 + n for floor in range(1, 5) for n in range(1, 6)]
SIZE = {"single": 1, "double": 2, "family": 3}
SIZE_NAME = {1: "single", 2: "double", 3: "family"}
END_OF_DAY = 22 * 60
DAY_START = 6 * 60

TOPICS = (
    "safety",
    "room_problem",
    "noise",
    "late_arrival",
    "early_checkin",
    "refund",
    "lost_property",
    "question",
)

GONE = {
    "cancelled",
    "canceled",
    "checked_out",
    "checked-out",
    "departed",
    "no_show",
    "no-show",
    "left",
}


class HotelError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def clock(value) -> int | None:
    """Turn an API time into minutes since midnight. The day uses 06:00-22:00."""
    if value is None:
        return None
    match = re.search(r"(\d{1,2}):(\d{2})", str(value))
    if not match:
        return None
    hours, minutes = int(match.group(1)), int(match.group(2))
    if hours > 23:
        return None
    return hours * 60 + minutes


def label(minutes: int | None) -> str:
    if minutes is None:
        return "--:--"
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def room_kind(room: int) -> str:
    last = room % 10
    if last in (1, 2):
        return "single"
    if last in (3, 4):
        return "double"
    return "family"


def floor_of(room: int) -> int:
    return room // 100


ROOM_WORDS = (
    ("family", "family"),
    ("suite", "family"),
    ("triple", "family"),
    ("double", "double"),
    ("twin", "double"),
    ("queen", "double"),
    ("king", "double"),
    ("single", "single"),
    ("sgl", "single"),
    ("dbl", "double"),
    ("fam", "family"),
)

# A booking note or a message that means the room they booked is no longer big enough.
UPGRADE_RE = re.compile(
    r"bigger (bed|room|beds)|larger (bed|room)|joining (me|us)|"
    r"sister is joining|brother is joining|coming (too|as well)|"
    r"two of us|three of us|extra (guest|person|adult)|another (guest|person|adult)|"
    r"one more (guest|person|adult)",
    re.I,
)


def booked_kind(value) -> str | None:
    """Map the hotel's room name to our three sizes. None means we do not know."""
    text = str(value or "").strip().lower()
    if not text:
        return None
    for word, kind in ROOM_WORDS:
        if word in text:
            return kind
    # Some feeds use 1, 2 and 3 for single, double and family.
    if text in {"1", "2", "3"}:
        return {"1": "single", "2": "double", "3": "family"}[text]
    return None


def as_bool(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return str(value or "").strip().lower() in {"1", "true", "yes", "y"}


def first_name(guest) -> str:
    parts = str(guest or "").strip().split()
    return parts[0] if parts else ""


def norm(data):
    """The API is snake_case in the guide. Accept the odd camelCase field too."""
    aliases = {
        "bookingId": "booking_id",
        "roomType": "room_type",
        "stepFree": "step_free",
        "arrivalTime": "arrival_time",
        "checkoutDue": "checkout_due",
        "messageId": "message_id",
        "eventId": "event_id",
        "occurredAt": "occurred_at",
        "occupiedBy": "occupied_by",
        "cleanerInside": "cleaner_inside",
        "hotelTime": "hotel_time",
    }
    if isinstance(data, list):
        return [norm(item) for item in data]
    if not isinstance(data, dict):
        return data
    out = {}
    for key, value in data.items():
        out[aliases.get(key, key)] = norm(value)
    return out


def as_list(payload, key: str) -> list:
    if isinstance(payload, list):
        return payload
    if not isinstance(payload, dict):
        return []
    for name in (key, "data", "results"):
        if isinstance(payload.get(name), list):
            return payload[name]
    return []


def read_comment(text: str) -> dict:
    """Pull the bits of a booking note that should change the room.

    A note about a late flight does not change the room. A note about stairs does.
    """
    low = (text or "").lower()
    wish = {
        "min_floor": None,
        "max_floor": None,
        "avoid": set(),
        "only_room": None,
        "prefer_high": False,
        "prefer_low": False,
        "prefer_quiet": False,
        "prefer_ends": False,
        "min_kind": None,
        "near_guest": "",
        "upgrade": False,
    }
    if not low.strip():
        return wish

    if re.search(r"wheelchair|step[- ]free|no stairs|cannot do stairs|can't do stairs|can't manage stairs|mobility scooter", low):
        wish["min_floor"] = 1
        wish["max_floor"] = 1
    elif re.search(r"ground floor|floor 1 only|first floor only|must be downstairs", low):
        window = low
        if re.search(r"if possible|if you can|would prefer|would like", low):
            wish["prefer_low"] = True
        else:
            wish["min_floor"] = 1
            wish["max_floor"] = 1

    if re.search(r"top floor only|only the top|highest floor only|must be on the top", low):
        wish["min_floor"] = 4
        wish["max_floor"] = 4
    elif re.search(r"high floor|top floor|highest floor|upper floor", low):
        if re.search(r"must|has to be|need the top|needs the top", low):
            wish["min_floor"] = 4 if re.search(r"top|highest", low) else 3
        else:
            wish["prefer_high"] = True

    if re.search(r"low floor|lower floor", low) and wish["max_floor"] is None:
        wish["prefer_low"] = True

    # "not floor 3", "avoid floor 2"
    for match in re.finditer(r"(?:not|avoid|except|don't want|do not want)\s+floor\s+([1-4])", low):
        blocked = int(match.group(1))
        # Represent a single banned floor by tightening the range when we can.
        # pick_room also checks wish["ban_floors"].
        wish.setdefault("ban_floors", set()).add(blocked)

    for match in re.finditer(r"\b([1-4]0[1-5])\b", low):
        number = int(match.group(1))
        prefix = low[max(0, match.start() - 18) : match.start()]
        if re.search(r"\b(not|no|avoid|except|don't|do not)\b", prefix):
            wish["avoid"].add(number)
        elif re.search(r"\b(room|in|have|want)\b", prefix):
            wish["only_room"] = number

    # "we need a bigger bed than I booked", "my sister is joining me" both mean one size up.
    if UPGRADE_RE.search(low):
        wish["upgrade"] = True

    if re.search(r"quiet|peaceful|light sleeper|not noisy", low):
        wish["prefer_quiet"] = True
    if re.search(r"away from the (lift|elevator)|not next to the (lift|elevator)", low):
        wish["prefer_ends"] = True
    if re.search(r"\b(cot|crib|baby)\b", low):
        wish["min_kind"] = "double"

    return wish


def parse_duration(low: str) -> int | None:
    match = re.search(r"(\d+)\s*hours?", low)
    if match:
        return int(match.group(1)) * 60
    match = re.search(r"(\d+)\s*minutes?", low)
    if match:
        return int(match.group(1))
    words = {"one": 1, "an": 1, "a": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6}
    match = re.search(r"\b(one|an|a|two|three|four|five|six)\s+hours?\b", low)
    if match:
        return words[match.group(1)] * 60
    if "half an hour" in low or "half hour" in low:
        return 30
    if re.search(r"\b(an|one) hour\b", low):
        return 60
    return None


def parse_notice(text: str, now_min: int) -> list[dict]:
    """Turn the mid-day note into rooms we have to empty, and the window.

    The practice notice looks like this:
    rooms 205 and 405 must be empty and clean at 16:59, and stay that way for one hour.
    The final run will phrase a different problem, so this stays loose on purpose.
    """
    low = (text or "").lower()
    rooms = {int(n) for n in re.findall(r"\b([1-4]0[1-5])\b", text or "")}

    for match in re.finditer(r"floors?\s+([1-4])(?:\s*(?:,|and)\s*([1-4]))?", low):
        context = low[max(0, match.start() - 60) : match.end() + 60]
        if re.search(r"closed|out of order|do not use|don't use|unavailable|shut|empty|move|vacat|evacuat|leak|not use|inspector", context) or re.search(
            r"closed|out of order|move|empty|vacat|evacuat", low
        ):
            floors = {int(match.group(1))}
            if match.group(2):
                floors.add(int(match.group(2)))
            for floor in floors:
                for n in range(1, 6):
                    rooms.add(floor * 100 + n)

    if not rooms:
        return []

    concerns = bool(re.search(r"empty|vacat|moved|move|out of order|closed|do not use|don't use|not be used|stay empty|nobody|inspector|clean", low))
    if not concerns:
        return []

    times = []
    for hours, minutes in re.findall(r"\b(\d{1,2}):(\d{2})\b", text or ""):
        stamp = int(hours) * 60 + int(minutes)
        if DAY_START <= stamp <= END_OF_DAY + 60:
            times.append(stamp)
    duration = parse_duration(low)

    if "rest of the day" in low or "until the end" in low or "for the rest" in low:
        start, end = now_min, END_OF_DAY
    elif "until" in low and len(times) >= 2:
        start, end = times[0], times[-1]
    elif "until" in low and len(times) == 1:
        start, end = now_min, times[0]
    elif times:
        start = times[0]
        end = start + (duration if duration else 60)
    else:
        start = now_min
        end = END_OF_DAY if re.search(r"closed|out of order|do not use", low) else start + (duration or 60)

    if end <= start:
        end = min(END_OF_DAY, start + 60)
    end = min(end, 24 * 60)

    return [{"room": room, "start": start, "end": end} for room in sorted(rooms)]


def classify(text: str) -> tuple[list[str], bool]:
    low = (text or "").lower()
    found = set()

    safety = re.search(
        r"hurt|injur|bleeding|blood|fire|smoke|smell of gas|\bgas\b|electrocut|electric shock|"
        r"unconscious|emergency|unsafe|can't breathe|cannot breathe|ambulance|assault|"
        r"weapon|\bgun\b|\bknife\b|chest pain|trapped|stuck in the lift|stuck in the elevator|"
        r"allergic reaction|can't get out|cannot get out|flooding|ceiling|"
        r"burning|burnt smell|smell of burning|sparking|\bspark\b|scorch|power socket|socket",
        low,
    )
    if safety:
        found.add("safety")

    if re.search(
        r"broken|not working|doesn't work|does not work|isn't working|isnt working|"
        r"leak|drip|toilet|shower|faucet|\btap\b|light bulb|\blight\b|\btv\b|wifi|wi-fi|"
        r"air[- ]?con|heating|heater|\block\b|window|no hot water|kettle|fridge|drain|"
        r"maintenance|repair|damp|mould|mold|cockroach|won't turn|wont turn|out of order|"
        r"stopped working|stop working|no funciona|ducha|arreglarla|no hot water|no water|power socket",
        low,
    ):
        found.add("room_problem")

    if re.search(r"noise|noisy|loud|music|shouting|banging|can't sleep|cannot sleep|party", low):
        found.add("noise")
    if re.search(r"running late|arrive late|arriving late|late arrival|land at|flight|won't arrive|will be late|get there late|after \d", low):
        found.add("late_arrival")
    if re.search(r"early check|arrive early|arriving early|early arrival|before check-in|come early|earlier than", low):
        found.add("early_checkin")
    if re.search(r"refund|money back|compensation|compensate|reimburse|overcharged|charged twice|want my money", low):
        found.add("refund")
    if re.search(r"\blost\b|left behind|forgot|forgotten|left my|missing my|wallet|passport|charger|luggage", low):
        found.add("lost_property")
    if "?" in (text or "") or re.search(r"\b(what|when|where|how|do you|can i|could i|is there)\b", low):
        found.add("question")

    if not found:
        found.add("question")

    # A question that is really one of the other topics can stay. A bare "question"
    # on top of a clear complaint just adds noise, so drop it when the guest was not asking.
    if "question" in found and len(found) > 1 and "?" not in (text or "") and not re.search(r"\b(what|when|where|how|do you|can i|could i|is there)\b", low):
        found.discard("question")

    topics = [name for name in TOPICS if name in found]
    escalate = "safety" in found or "refund" in found
    return topics, escalate


def thing_they_mentioned(text: str) -> str:
    low = (text or "").lower()
    for word in ("shower", "toilet", "air con", "aircon", "heating", "tv", "wifi", "light", "lock", "window", "kettle", "fridge", "tap"):
        if word in low:
            return "air con" if word == "aircon" else word
    return "that"


def write_reply(guest: str, text: str, topics: list[str], room) -> str:
    """Sound like the person on the desk. Never promise money."""
    name = first_name(guest)
    hello = f"{name}, " if name else ""
    Hello = f"{name}, " if name else ""
    bits = []
    item = thing_they_mentioned(text)
    where = f"room {room}" if room else "your room"

    if "safety" in topics:
        bits.append(f"{Hello}I'm sorry, that needs someone now. I'm treating it as urgent and I've asked the manager to step in.")
    if "room_problem" in topics:
        if "safety" in topics:
            bits.append(f"I've also sent maintenance to {where}.")
        else:
            bits.append(f"Sorry about the {item}, {name}. I've sent our maintenance person to {where}, and they should be with you shortly." if name else f"Sorry about the {item}. I've sent our maintenance person to {where}, and they should be with you shortly.")
    if "noise" in topics:
        bits.append(f"Sorry about the noise{', ' + name if name else ''}. I'll ask the neighbouring room to keep it down.")
    if "late_arrival" in topics:
        bits.append(f"Thanks for letting us know{', ' + name if name else ''}. We'll hold the room, so come in whenever you arrive.")
    if "early_checkin" in topics:
        bits.append(f"If the room is free and clean I can let you in early{', ' + name if name else ''}. I'll have it ready as soon as I can.")
    if "refund" in topics:
        bits.append(f"I'm really sorry this has been disappointing{', ' + name if name else ''}. I can't approve any money back myself, so I've passed it to the manager.")
    if "lost_property" in topics:
        bits.append(f"Sorry about that{', ' + name if name else ''}. I'll check the room and the desk, and if we find it we'll keep it safe for you.")
    if topics == ["question"] or (topics == ["question"] and True):
        pass
    if "question" in topics and not any(t in topics for t in ("safety", "room_problem", "refund")):
        bits.append(f"Happy to help{', ' + name if name else ''}. If I can't sort it from the desk I'll come back to you.")
    if not bits:
        bits.append(f"Thanks for the message{', ' + name if name else ''}. I'll take care of it.")

    reply = " ".join(bits)
    reply = re.sub(r"\s+", " ", reply).strip()
    return reply[:500]


def load_key() -> str:
    env = os.environ.get("HOTEL_KEY", "").strip()
    if env:
        return env.removeprefix("Bearer ").strip()
    path = HERE / "key.txt"
    if not path.exists():
        return ""
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line and not line.startswith("#"):
            return line.removeprefix("Bearer ").strip()
    return ""


class Client:
    def __init__(self, key: str):
        self.key = key
        self.sent: list[float] = []

    def _wait(self):
        # The guide allows 5 a second and asks us to be gentle with an old system.
        now = time.monotonic()
        self.sent = [t for t in self.sent if now - t < 1]
        if len(self.sent) >= 3:
            time.sleep(1 - (now - self.sent[0]) + 0.02)
        self.sent.append(time.monotonic())

    def call(self, method: str, path: str, body: dict | None = None, retries: int = 4):
        url = BASE + path
        payload = None if body is None else json.dumps(body).encode("utf-8")
        last = None
        for attempt in range(retries):
            self._wait()
            req = urllib.request.Request(url, data=payload, method=method)
            req.add_header("Authorization", f"Bearer {self.key}")
            req.add_header("Accept", "application/json")
            req.add_header("User-Agent", "hotel-desk/1.0")
            if payload is not None:
                req.add_header("Content-Type", "application/json")
            try:
                with urllib.request.urlopen(req, timeout=25) as res:
                    raw = res.read().decode("utf-8") or "{}"
                    return norm(json.loads(raw))
            except urllib.error.HTTPError as err:
                detail = err.read().decode("utf-8", errors="replace")
                try:
                    message = json.loads(detail).get("error") or detail
                except json.JSONDecodeError:
                    message = detail or err.reason
                last = HotelError(str(message).strip() or f"HTTP {err.code}", err.code)
                if err.code in (401, 403):
                    raise last
                if err.code == 429 or err.code >= 500:
                    time.sleep(1.2 + attempt)
                    continue
                raise last
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as err:
                last = HotelError(str(err))
                time.sleep(1.2 + attempt)
        raise last or HotelError("the hotel system did not answer")


class Desk:
    def __init__(self, client: Client):
        self.api = client
        self.bookings: dict[str, dict] = {}
        self.live: dict[int, dict] = {}
        self.after = 0
        self.seen: set = set()
        self.now_min: int | None = None
        self.blocks: dict[int, list[tuple[int, int]]] = {}
        self.clean_until: dict[int, int] = {}
        self.dirty_since: dict[int, int] = {}
        self.repair_until: int | None = None
        self.repair_room: int | None = None
        self.repair_queue: list[int] = []
        self.replied: set = set()
        self.messages: list[dict] = []
        self.clean_wanted: dict[int, int] = {}
        self.fail_after: dict[tuple, float] = {}
        self.seen_types: set[str] = set()
        self.last_rooms = 0.0
        self.last_bookings = 0.0
        self.last_status = 0.0
        self.last_beat = 0.0
        self.logf = (HERE / "desk.log").open("a", encoding="utf-8")

    def close(self):
        self.logf.close()

    def say(self, message: str):
        line = f"{label(self.now_min)}  {message}"
        print(line, flush=True)
        self.logf.write(line + "\n")
        self.logf.flush()

    def note_time(self, payload):
        if isinstance(payload, dict) and payload.get("hotel_time"):
            stamp = clock(payload["hotel_time"])
            if stamp is None:
                return
            # A jump backwards means a new practice day has started under the same key.
            if self.now_min is not None and stamp < self.now_min - 90:
                self.say("the clock jumped back, so this is a new day. Clearing yesterday's book.")
                self.bookings.clear()
                self.messages.clear()
                self.replied.clear()
                self.blocks.clear()
                self.clean_until.clear()
                self.dirty_since.clear()
                self.repair_queue.clear()
                self.repair_until = None
                self.repair_room = None
                self.seen.clear()
                self.after = 0
            self.now_min = stamp

    def stay_window(self, booking: dict) -> tuple[int, int]:
        now = self.now_min if self.now_min is not None else DAY_START
        start = clock(booking.get("arrival_time"))
        if start is None or booking.get("arrived"):
            start = now
        end = clock(booking.get("checkout_due"))
        if end is None or end <= start:
            end = END_OF_DAY
        return start, end

    def blocked(self, room: int, start: int, end: int) -> bool:
        for win_start, win_end in self.blocks.get(room, []):
            if start < win_end and end > win_start:
                return True
        return False

    def wish_of(self, booking: dict) -> dict:
        wish = booking.get("_wish")
        if wish is None:
            wish = read_comment(booking.get("comment") or "")
            # The step_free flag is the hotel's own rule, stronger than a note.
            if as_bool(booking.get("step_free")):
                wish["min_floor"] = 1
                wish["max_floor"] = 1
            booking["_wish"] = wish
        return wish

    def child_count(self, booking: dict) -> int:
        try:
            return int(booking.get("children") or 0)
        except (TypeError, ValueError):
            return 0

    def needed_kind(self, booking: dict) -> str:
        # An unknown room name is treated as a double. Too small is what the hotel marks down.
        kind = booked_kind(booking.get("room_type")) or "double"
        kids = self.child_count(booking)
        if kids >= 2:
            kind = "family"
        elif kids >= 1 and SIZE[kind] < SIZE["double"]:
            kind = "double"
        wish = self.wish_of(booking)
        if wish.get("upgrade") or booking.get("_force_upgrade"):
            kind = {"single": "double", "double": "family"}.get(kind, "family")
        extra = wish.get("min_kind")
        if extra and SIZE[extra] > SIZE[kind]:
            return extra
        return kind

    def fits(self, booking: dict, room: int) -> bool:
        if room not in ROOMS:
            return False
        if SIZE[room_kind(room)] < SIZE[self.needed_kind(booking)]:
            return False
        wish = self.wish_of(booking)
        floor = floor_of(room)
        if wish["min_floor"] is not None and floor < wish["min_floor"]:
            return False
        if wish["max_floor"] is not None and floor > wish["max_floor"]:
            return False
        if floor in wish.get("ban_floors", ()):
            return False
        if room in wish["avoid"]:
            return False
        if as_bool(booking.get("step_free")) and floor != 1:
            return False
        return True

    def occupant(self, room: int):
        info = self.live.get(room) or {}
        who = info.get("occupied_by")
        if who in (None, "", 0, "0"):
            return None
        return who

    def is_dirty(self, room: int) -> bool:
        info = self.live.get(room)
        if not info:
            return False
        return not as_bool(info.get("clean", True))

    def taken_rooms(self, except_booking: str | None = None) -> set[int]:
        taken = set()
        for room, info in self.live.items():
            if self.occupant(room):
                taken.add(room)
        for bid, booking in self.bookings.items():
            if except_booking is not None and bid == except_booking:
                continue
            if self.is_gone(booking):
                continue
            room = room_number(booking.get("room"))
            if room:
                taken.add(room)
        return taken

    def is_gone(self, booking: dict) -> bool:
        if booking.get("left"):
            return True
        return str(booking.get("status") or "").strip().lower() in GONE

    def housed_ok(self, booking: dict) -> bool:
        room = room_number(booking.get("room"))
        if not room or not self.fits(booking, room):
            return False
        start, end = self.stay_window(booking)
        if self.blocked(room, start, end):
            return False
        if not booking.get("arrived") and self.is_dirty(room):
            arrival = clock(booking.get("arrival_time"))
            if arrival is None:
                arrival = (self.now_min or DAY_START) + 30
            finish = self.clean_until.get(room)
            if finish is None or finish > arrival:
                return False
        return True

    def needs_room(self, booking: dict) -> bool:
        if self.is_gone(booking):
            return False
        if booking.get("left"):
            return False
        return not self.housed_ok(booking)

    def someone_step_free_wants(self, room: int, current_id: str) -> bool:
        for bid, booking in self.bookings.items():
            if bid == current_id or self.is_gone(booking) or not as_bool(booking.get("step_free")):
                continue
            if self.housed_ok(booking):
                continue
            if self.fits(booking, room):
                return True
        return False

    def someone_needs_family(self, current_id: str) -> bool:
        for bid, booking in self.bookings.items():
            if bid == current_id or self.is_gone(booking):
                continue
            if self.housed_ok(booking):
                continue
            if self.needed_kind(booking) == "family":
                return True
        return False

    def score_room(self, booking: dict, room: int) -> int | None:
        if not self.fits(booking, room):
            return None
        wish = self.wish_of(booking)
        score = 0
        gap = SIZE[room_kind(room)] - SIZE[self.needed_kind(booking)]
        score -= gap * 12
        floor = floor_of(room)
        bid = str(booking.get("booking_id"))
        if not as_bool(booking.get("step_free")) and floor == 1 and self.someone_step_free_wants(room, bid):
            score -= 90
        if room_kind(room) == "family" and self.needed_kind(booking) != "family" and self.someone_needs_family(bid):
            score -= 45
        if wish["prefer_high"] or wish["prefer_quiet"]:
            score += floor * 8
        if wish["prefer_low"]:
            score += (5 - floor) * 8
        if wish["prefer_quiet"] and room_kind(room) == "family" and self.needed_kind(booking) != "family":
            score -= 10
        if wish["prefer_ends"] and room % 10 in (1, 5):
            score += 5
        if wish["only_room"] == room:
            score += 200
        # A little preference for a higher floor when nothing else was asked,
        # except we already punished taking the last accessible rooms.
        if not (wish["prefer_low"] or wish["max_floor"] == 1):
            score += floor
        return score

    def pick_room(self, booking: dict, require_clean: bool) -> int | None:
        bid = str(booking.get("booking_id"))
        taken = self.taken_rooms(except_booking=bid)
        start, end = self.stay_window(booking)
        best_room = None
        best_score = None
        for room in ROOMS:
            if room in taken and room_number(booking.get("room")) != room:
                continue
            if self.occupant(room) and str(self.occupant(room)) not in {str(booking.get("guest")), bid, str(booking.get("booking_id"))}:
                continue
            if self.blocked(room, start, end):
                continue
            if require_clean and self.is_dirty(room):
                continue
            if require_clean and room in self.clean_until:
                continue
            # Keep a ground-floor room for someone who cannot do stairs,
            # unless this guest is already here or arrives before a cleaner could finish.
            if (
                not as_bool(booking.get("step_free"))
                and floor_of(room) == 1
                and self.someone_step_free_wants(room, bid)
                and not booking.get("arrived")
            ):
                arrival = clock(booking.get("arrival_time"))
                if self.now_min is None or arrival is None or arrival - self.now_min > 40:
                    continue
            score = self.score_room(booking, room)
            if score is None:
                continue
            if best_score is None or score > best_score or (score == best_score and room < (best_room or 999)):
                best_score = score
                best_room = room
        return best_room

    def why(self, booking: dict, room: int) -> str:
        wish = self.wish_of(booking)
        booked = booked_kind(booking.get("room_type")) or f"unrecognised ({booking.get('room_type')})"
        bits = [f"booked a {booked}, needs a {self.needed_kind(booking)}"]
        if self.child_count(booking):
            bits.append(f"{self.child_count(booking)} children")
        if as_bool(booking.get("step_free")) or wish["max_floor"] == 1:
            bits.append("needs floor 1")
        if wish["prefer_quiet"]:
            bits.append("asked for quiet")
        if wish["prefer_high"]:
            bits.append("asked for a high floor")
        if wish["prefer_low"]:
            bits.append("asked for a low floor")
        if wish["min_kind"]:
            bits.append(f"needs at least a {wish['min_kind']} because of the note")
        if wish["only_room"] == room:
            bits.append("asked for this room")
        comment = (booking.get("comment") or "").strip()
        if comment and len(bits) == 1:
            bits.append("note did not change the room")
        return ", ".join(bits)

    def give(self, booking: dict, room: int, reason: str):
        previous = room_number(booking.get("room"))
        if previous == room:
            return
        bid = booking.get("booking_id")
        moving = bool(booking.get("arrived") and previous)
        try:
            payload = self.api.call("POST", "/assign", {"booking_id": bid, "room": room})
        except HotelError as err:
            if "no such booking" in str(err).lower():
                self.bookings.pop(str(bid), None)
                self.say(f"{booking.get('guest') or bid} is no longer on the book, leaving it")
                return
            self.say(f"could not put {booking.get('guest') or bid} in {room}: {err}")
            self.fail_after[("assign", str(bid))] = time.monotonic() + 4
            return
        self.note_time(payload)
        booking["room"] = room
        if moving:
            self.say(f"moved {booking.get('guest') or bid} from {previous} to {room} ({reason})")
            self.mark_dirty(previous)
            if previous in self.live:
                self.live[previous]["occupied_by"] = None
                self.live[previous]["clean"] = False
        else:
            self.say(f"room {room} for {booking.get('guest') or bid} ({self.why(booking, room)})")
        if booking.get("arrived"):
            if room not in self.live:
                self.live[room] = {"room": room}
            self.live[room]["occupied_by"] = booking.get("guest") or bid
            self.live[room]["clean"] = True

    def mark_dirty(self, room: int | None):
        if not room:
            return
        now = self.now_min if self.now_min is not None else DAY_START
        self.dirty_since.setdefault(room, now)
        if room in self.live:
            self.live[room]["clean"] = False
            self.live[room]["occupied_by"] = None

    def upsert(self, data: dict) -> dict | None:
        if not isinstance(data, dict):
            return None
        if "booking" in data and isinstance(data["booking"], dict) and "booking_id" not in data:
            data = data["booking"]
        bid = data.get("booking_id")
        if bid is None:
            return None
        rec = self.bookings.get(str(bid), {"booking_id": bid})
        for key, value in data.items():
            if value is not None:
                rec[key] = value
        rec["booking_id"] = bid
        # A new comment means we have to read it again.
        rec.pop("_wish", None)
        status = str(rec.get("status") or "").lower()
        if status in {"arrived", "in_house", "checked_in", "staying"} and not rec.get("left"):
            rec["arrived"] = True
        self.bookings[str(bid)] = rec
        return rec

    def apply(self, event: dict):
        kind = event.get("type") or ""
        data = event.get("data")
        if not isinstance(data, dict):
            data = {"text": data} if kind == "notice" else {}
        if kind not in self.seen_types:
            self.seen_types.add(kind)
            snippet = json.dumps(event, default=str)
            self.say(f"first {kind}: {snippet[:280]}")

        if kind == "booking.created":
            rec = self.upsert(data)
            if rec:
                note = (rec.get("comment") or "").strip()
                extra = f' note: "{note}"' if note else ""
                kids = self.child_count(rec)
                kid_bit = f", {kids} children" if kids else ""
                self.say(f"booking {rec.get('guest')} (room type {rec.get('room_type')!r}{kid_bit}){extra}")
        elif kind == "booking.changed":
            changed = data.get("changes") if isinstance(data.get("changes"), dict) else data
            rec = self.upsert(changed if isinstance(changed, dict) else data)
            if rec:
                self.say(f"booking changed for {rec.get('guest')}: {', '.join(k for k in (changed or {}) if k != 'booking_id')}")
        elif kind == "booking.cancelled":
            rec = self.bookings.get(str(data.get("booking_id")))
            if rec:
                rec["status"] = "cancelled"
                if not rec.get("arrived"):
                    rec["room"] = None
                self.say(f"cancelled {rec.get('guest')}")
        elif kind == "guest.arrived":
            rec = self.bookings.get(str(data.get("booking_id")))
            if rec is None:
                rec = self.upsert(data)
            if rec:
                rec["arrived"] = True
                rec["left"] = False
                self.say(f"{rec.get('guest')} has arrived")
        elif kind == "guest.checked_out":
            rec = self.bookings.get(str(data.get("booking_id")))
            room = room_number(data.get("room")) or (room_number(rec.get("room")) if rec else None)
            if rec:
                rec["left"] = True
                rec["arrived"] = False
                rec["status"] = "checked_out"
                rec["room"] = None
                self.say(f"{rec.get('guest')} checked out of {room}")
            self.mark_dirty(room)
            self.clean_until.pop(room, None)
        elif kind == "message.received":
            message = {
                "message_id": data.get("message_id"),
                "booking_id": data.get("booking_id"),
                "text": data.get("text") or "",
                "at": clock(event.get("occurred_at")) or self.now_min,
            }
            if message["message_id"] is not None:
                self.messages.append(message)
                guest = self.bookings.get(str(message["booking_id"]), {}).get("guest")
                self.say(f"message from {guest or message['booking_id']}: {message['text'][:140]}")
        elif kind == "cleaning.finished":
            room = room_number(data.get("room"))
            self.clean_until.pop(room, None)
            self.dirty_since.pop(room, None)
            if room in self.live:
                self.live[room]["clean"] = True
                self.live[room]["cleaner_inside"] = False
            self.say(f"room {room} is clean")
        elif kind == "repair.finished":
            room = room_number(data.get("room"))
            if self.repair_room == room:
                self.repair_until = None
                self.repair_room = None
            self.say(f"repair finished in {room}")
        elif kind == "notice":
            text = data.get("text") or data.get("notice") or data.get("message") or json.dumps(data)
            self.handle_notice(str(text))
        elif kind:
            self.say(f"unhandled event {kind}")

    def handle_notice(self, text: str):
        self.say("NOTICE  " + " ".join(text.split()))
        (HERE / "notice.txt").write_text(text, encoding="utf-8")
        now = self.now_min if self.now_min is not None else DAY_START
        windows = parse_notice(text, now)
        if not windows:
            self.say("I could not match this notice to rooms. It is saved in notice.txt.")
            return
        for item in windows:
            room = item["room"]
            window = (item["start"], item["end"])
            held = self.blocks.setdefault(room, [])
            if window not in held:
                held.append(window)
            self.say(f"holding room {room} empty from {label(item['start'])} to {label(item['end'])}")

    def pull_events(self):
        for _ in range(30):
            payload = self.api.call("GET", f"/events?after={self.after}")
            self.note_time(payload)
            events = as_list(payload, "events")
            if not events:
                nxt = payload.get("next")
                if nxt is not None:
                    self.after = nxt
                return
            for event in events:
                eid = event.get("event_id")
                if eid in self.seen:
                    continue
                if eid is not None:
                    self.seen.add(eid)
                when = clock(event.get("occurred_at"))
                if when is not None and (self.now_min is None or when > self.now_min):
                    self.now_min = when
                self.apply(event)
            nxt = None
            for key in ("next", "next_after", "cursor"):
                if payload.get(key) is not None:
                    nxt = payload[key]
                    break
            if nxt is None:
                nxt = events[-1].get("event_id")
            if nxt == self.after:
                return
            self.after = nxt if nxt is not None else self.after
            if len(events) < 50:
                return

    def refresh_rooms(self):
        payload = self.api.call("GET", "/rooms")
        self.note_time(payload)
        rows = as_list(payload, "rooms")
        now = self.now_min if self.now_min is not None else DAY_START
        seen = set()
        for row in rows:
            room = room_number(row.get("room"))
            if not room:
                continue
            seen.add(room)
            self.live[room] = row
            if as_bool(row.get("cleaner_inside")) and room not in self.clean_until:
                self.clean_until[room] = now + 30
            if not as_bool(row.get("clean", True)):
                self.dirty_since.setdefault(room, now)
            else:
                self.dirty_since.pop(room, None)
                if not as_bool(row.get("cleaner_inside")):
                    self.clean_until.pop(room, None)
        self.last_rooms = time.monotonic()

    def refresh_bookings(self):
        """The booking report can be an hour behind, so it only fills gaps."""
        payload = self.api.call("GET", "/bookings")
        self.note_time(payload)
        for row in as_list(payload, "bookings"):
            bid = row.get("booking_id")
            if bid is None:
                continue
            if str(bid) not in self.bookings:
                self.upsert(row)
            else:
                rec = self.bookings[str(bid)]
                for key, value in row.items():
                    if rec.get(key) in (None, "") and value not in (None, ""):
                        rec[key] = value
                if str(row.get("status") or "").lower() in GONE and not rec.get("arrived"):
                    rec["status"] = row["status"]
        self.last_bookings = time.monotonic()

    def load_holds(self):
        path = HERE / "hold.txt"
        if not path.exists():
            return
        now = self.now_min if self.now_min is not None else DAY_START
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split()
            if not parts:
                continue
            room = room_number(parts[0])
            if not room:
                continue
            start = clock(parts[1]) if len(parts) > 1 else now
            end = clock(parts[2]) if len(parts) > 2 else END_OF_DAY
            if start is None:
                start = now
            if end is None:
                end = END_OF_DAY
            window = (start, end)
            held = self.blocks.setdefault(room, [])
            if window not in held:
                held.append(window)

    def adopt_rooms(self):
        """If a guest is already standing in a room, that is their room.

        Connecting halfway through the morning must not shuffle people
        who were housed before the desk came online.
        """
        standing = {}
        for room in ROOMS:
            who = self.occupant(room)
            if who is not None:
                standing[str(who)] = room
        for booking in self.bookings.values():
            if self.is_gone(booking) or room_number(booking.get("room")):
                continue
            room = standing.get(str(booking.get("booking_id"))) or standing.get(str(booking.get("guest")))
            if not room:
                continue
            booking["room"] = room
            booking["arrived"] = True
            booking["left"] = False

    def house(self):
        self.adopt_rooms()
        queue = [b for b in self.bookings.values() if self.needs_room(b)]
        queue.sort(key=lambda b: (
            0 if b.get("arrived") else 1,
            clock(b.get("arrival_time")) if clock(b.get("arrival_time")) is not None else 99_99,
            0 if as_bool(b.get("step_free")) else 1,
            -SIZE[self.needed_kind(b)],
        ))
        for booking in queue:
            bid = str(booking.get("booking_id"))
            if self.fail_after.get(("assign", bid), 0) > time.monotonic():
                continue
            room = self.pick_room(booking, require_clean=True)
            if room is None and (booking.get("arrived") or self.arrives_within(booking, 50)):
                self.free_a_room_for(booking)
                room = self.pick_room(booking, require_clean=True)
            if room is None:
                self.ask_for_clean(booking)
                if booking.get("arrived") and self.fail_after.get(("wait", bid), 0) <= time.monotonic():
                    self.say(f"{booking.get('guest')} is waiting and I have no clean room that fits yet")
                    self.fail_after[("wait", bid)] = time.monotonic() + 30
                continue
            reason = "the notice says their room has to be empty" if self._current_room_blocked(booking) else "the room they were in does not suit them"
            self.give(booking, room, reason)

    def _current_room_blocked(self, booking: dict) -> bool:
        room = room_number(booking.get("room"))
        if not room:
            return False
        start, end = self.stay_window(booking)
        return self.blocked(room, start, end)

    def arrives_within(self, booking: dict, minutes: int) -> bool:
        if booking.get("arrived"):
            return True
        arrival = clock(booking.get("arrival_time"))
        if arrival is None or self.now_min is None:
            return True
        return arrival - self.now_min <= minutes

    def free_a_room_for(self, booking: dict):
        """Only shuffle someone when a guest who cannot do stairs otherwise has nowhere.

        Everyone else can wait for a cleaner. Moving a person who is already in
        a perfectly good room is how you annoy them for no reason.
        """
        if not as_bool(booking.get("step_free")):
            return
        bid = str(booking.get("booking_id"))
        for room in ROOMS:
            if floor_of(room) != 1 or not self.fits(booking, room):
                continue
            if self.is_dirty(room) or not self.occupant(room):
                continue
            holder = self.booking_in_room(room)
            if holder is None or as_bool(holder.get("step_free")):
                continue
            if str(holder.get("booking_id")) == bid:
                continue
            # Park the current guest somewhere they are allowed to be.
            holder["_saved_room"] = holder.get("room")
            holder["room"] = None
            alt = self.pick_room(holder, require_clean=True)
            holder["room"] = holder.pop("_saved_room", holder.get("room"))
            if alt is None:
                continue
            self.give(holder, alt, "a guest who needs floor 1 has arrived and this was the room that fits")
            return

    def booking_in_room(self, room: int) -> dict | None:
        who = self.occupant(room)
        for booking in self.bookings.values():
            if self.is_gone(booking):
                continue
            if room_number(booking.get("room")) == room and booking.get("arrived"):
                return booking
            if who and str(booking.get("guest")) == str(who):
                return booking
        return None

    def ask_for_clean(self, booking: dict):
        """Point a cleaner at a dirty room this guest could actually use."""
        bid = str(booking.get("booking_id"))
        taken = self.taken_rooms(except_booking=bid)
        start, end = self.stay_window(booking)
        best = None
        best_score = None
        for room in ROOMS:
            if room in taken or self.occupant(room):
                continue
            if self.blocked(room, start, end):
                continue
            if not self.is_dirty(room) or room in self.clean_until:
                continue
            score = self.score_room(booking, room)
            if score is None:
                continue
            if best_score is None or score > best_score:
                best_score = score
                best = room
        if best is None:
            return
        arrival = clock(booking.get("arrival_time")) or (self.now_min or 0)
        # Lower number is cleaned first.
        self.clean_wanted[best] = min(self.clean_wanted.get(best, arrival), arrival)

    def notice_clean_rank(self, room: int) -> int:
        now = self.now_min if self.now_min is not None else DAY_START
        soonest = None
        for start, end in self.blocks.get(room, []):
            if now < end:
                soonest = start if soonest is None else min(soonest, start)
        if soonest is None:
            return 9_999
        return soonest

    def send_cleaners(self):
        now = self.now_min if self.now_min is not None else DAY_START
        busy = {room for room, until in self.clean_until.items() if until > now - 1}
        for room, info in self.live.items():
            if as_bool(info.get("cleaner_inside")):
                busy.add(room)
        free = 2 - len(busy)
        if free <= 0:
            return

        candidates = []
        for room in ROOMS:
            if room in busy or self.occupant(room):
                continue
            if not self.is_dirty(room):
                continue
            notice_at = self.notice_clean_rank(room)
            wanted = self.clean_wanted.get(room, 9_999)
            since = self.dirty_since.get(room, now)
            # Notice rooms first, then rooms an arrival is waiting on, then the ones
            # that have been dirty the longest. Four hours is the limit.
            if notice_at < 9_999:
                rank = (0, notice_at, since)
            elif wanted < 9_999:
                rank = (1, wanted, since)
            else:
                rank = (2, since, room)
            candidates.append((rank, room))
        candidates.sort()
        for _, room in candidates[:free]:
            if self.fail_after.get(("clean", room), 0) > time.monotonic():
                continue
            try:
                payload = self.api.call("POST", "/clean", {"room": room})
            except HotelError as err:
                self.say(f"cleaner could not start in {room}: {err}")
                self.fail_after[("clean", room)] = time.monotonic() + 5
                continue
            self.note_time(payload)
            self.clean_until[room] = (self.now_min or now) + 30
            self.say(f"cleaner into {room}")

    def send_repair(self):
        now = self.now_min if self.now_min is not None else DAY_START
        if self.repair_until is not None and now < self.repair_until:
            return
        if self.repair_until is not None and now >= self.repair_until:
            # The finish event should have cleared this. Give it a moment, then trust the clock.
            self.repair_until = None
            self.repair_room = None
        if not self.repair_queue:
            return
        room = self.repair_queue.pop(0)
        if self.fail_after.get(("repair", room), 0) > time.monotonic():
            self.repair_queue.append(room)
            return
        try:
            payload = self.api.call("POST", "/repair", {"room": room})
        except HotelError as err:
            self.say(f"repair could not start in {room}: {err}")
            self.fail_after[("repair", room)] = time.monotonic() + 8
            if room not in self.repair_queue:
                self.repair_queue.append(room)
            return
        self.note_time(payload)
        self.repair_room = room
        self.repair_until = (self.now_min or now) + 45
        self.say(f"repair person into {room}")

    def queue_repair(self, room: int | None):
        if not room or room == self.repair_room or room in self.repair_queue:
            return
        self.repair_queue.append(room)

    def answer(self):
        # Safety first, then whatever has been waiting longest.
        pending = [m for m in self.messages if m["message_id"] not in self.replied]
        pending.sort(key=lambda m: (0 if "safety" in classify(m["text"])[0] else 1, m.get("at") or 0))
        for message in pending[:4]:
            mid = message["message_id"]
            if self.fail_after.get(("reply", str(mid)), 0) > time.monotonic():
                continue
            booking = self.bookings.get(str(message["booking_id"]), {})
            topics, escalate = classify(message["text"])
            if UPGRADE_RE.search(message["text"] or "") and booking:
                booking["_force_upgrade"] = True
                booking.pop("_wish", None)
                self.say(f"{booking.get('guest') or message['booking_id']} needs a bigger room than they booked")
            room = room_number(booking.get("room"))
            if "room_problem" in topics or "safety" in topics:
                self.queue_repair(room)
            text = write_reply(booking.get("guest"), message["text"], topics, room)
            try:
                payload = self.api.call("POST", "/reply", {
                    "message_id": mid,
                    "text": text,
                    "topics": topics,
                    "escalate": escalate,
                })
            except HotelError as err:
                lowered = str(err).lower()
                if "once" in lowered or "already" in lowered or err.status == 409:
                    self.replied.add(mid)
                    continue
                self.say(f"could not reply to {mid}: {err}")
                self.fail_after[("reply", str(mid))] = time.monotonic() + 5
                continue
            self.note_time(payload)
            self.replied.add(mid)
            flag = " escalated" if escalate else ""
            self.say(f"replied to {booking.get('guest') or mid} [{', '.join(topics)}]{flag}")

    def day_finished(self, payload: dict) -> bool:
        if not isinstance(payload, dict):
            return False
        for key in ("finished", "day_finished", "complete", "completed"):
            if payload.get(key) is True:
                return True
        status = str(payload.get("status") or payload.get("state") or "").lower()
        return status in {"finished", "complete", "completed", "closed", "done"}

    def tick(self) -> bool:
        self.pull_events()
        now = time.monotonic()
        if now - self.last_rooms > 2:
            self.refresh_rooms()
        if now - self.last_bookings > 30:
            self.refresh_bookings()
        if now - self.last_status > 15:
            status = self.api.call("GET", "/status")
            self.note_time(status)
            self.last_status = time.monotonic()
            if self.day_finished(status):
                self.say("the day is finished")
                self.say(json.dumps(status)[:500])
                return True
        self.load_holds()
        self.house()
        self.answer()
        self.send_repair()
        self.send_cleaners()
        if time.monotonic() - self.last_beat > 25:
            dirty = sum(1 for room in ROOMS if self.is_dirty(room))
            self.say(f"still on the desk, {dirty} dirty rooms")
            self.last_beat = time.monotonic()
        return False

    def run(self):
        self.say("desk is open, catching up with the hotel")
        while True:
            try:
                status = self.api.call("GET", "/status")
                self.note_time(status)
                self.last_status = time.monotonic()
                if self.day_finished(status):
                    self.say("the day is already finished")
                    return
                break
            except HotelError as err:
                if err.status in (401, 403):
                    self.say("the key was refused. Check key.txt, it should be the key on its own.")
                    return
                self.say(f"waiting for the day to start ({err})")
                time.sleep(2)
        try:
            self.refresh_rooms()
            self.refresh_bookings()
            self.pull_events()
        except HotelError as err:
            self.say(f"could not read the hotel yet: {err}")
        self.say(f"{len(self.bookings)} bookings on the book, {sum(1 for r in self.live.values() if not as_bool(r.get('clean', True)))} dirty rooms")
        while True:
            try:
                if self.tick():
                    return
            except HotelError as err:
                if err.status in (401, 403):
                    self.say("the key stopped working")
                    return
                if "day is over" in str(err).lower():
                    self.say("the hotel day is over, the desk is closing")
                    return
                self.say(f"the hotel system grumbled: {err}")
                time.sleep(2)
            except KeyboardInterrupt:
                self.say("stopping, the day carries on without the desk")
                return
            except Exception as err:
                self.say(f"snag ({type(err).__name__}: {err}), carrying on")
                time.sleep(1)
            time.sleep(0.4)


def room_number(value) -> int | None:
    if value in (None, "", 0, "0"):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    if number not in ROOMS:
        return None
    return number


def check():
    assert [room_kind(n) for n in (101, 102, 103, 104, 105)] == ["single", "single", "double", "double", "family"]
    assert floor_of(304) == 3
    assert len(ROOMS) == 20

    quiet = read_comment("Could we have a quiet room on a high floor if you can?")
    assert quiet["prefer_high"] and quiet["prefer_quiet"]
    assert quiet["min_floor"] is None

    chair = read_comment("Wheelchair user. Ground floor please, my mother cannot do stairs.")
    assert chair["min_floor"] == 1 and chair["max_floor"] == 1

    baby = read_comment("Travelling with a baby, we will need a cot.")
    assert baby["min_kind"] == "double"

    late = read_comment("Our flight lands at 21:10 so we will be late.")
    assert late["min_floor"] is None and late["min_kind"] is None

    named = read_comment("Please could we have room 305, not 205.")
    assert named["only_room"] == 305
    assert 205 in named["avoid"]

    notice = parse_notice(
        "A safety inspector is coming. Rooms 205 and 405 must be empty and clean at 16:59 "
        "and stay that way for one hour. Guests in those rooms need to be moved.",
        13 * 60 + 59,
    )
    assert {item["room"] for item in notice} == {205, 405}
    assert notice[0]["start"] == 16 * 60 + 59
    assert notice[0]["end"] == 17 * 60 + 59

    leak = parse_notice("Floor 3 is closed until 15:30 because of a leak. Please move any guests off that floor.", 12 * 60)
    assert {item["room"] for item in leak} == {301, 302, 303, 304, 305}
    assert leak[0]["end"] == 15 * 60 + 30

    topics, escalate = classify("The shower is broken and I want my money back.")
    assert "room_problem" in topics and "refund" in topics and escalate
    reply = write_reply("Rosa Murphy", "The shower is broken and I want my money back.", topics, 201)
    assert "manager" in reply.lower()
    assert "money back" in reply.lower()
    assert "approve" in reply.lower()
    assert "i will refund" not in reply.lower()
    assert "we'll refund" not in reply.lower()

    topics, escalate = classify("I can smell gas and my wife feels dizzy")
    assert "safety" in topics and escalate

    topics, escalate = classify("The room next door is very loud and we can't sleep")
    assert topics == ["noise"] and not escalate

    topics, escalate = classify("What time is breakfast?")
    assert "question" in topics and not escalate

    # A step-free guest is never offered an upstairs room, even a bigger one.
    desk = Desk.__new__(Desk)
    desk.bookings = {}
    desk.live = {room: {"room": room, "clean": True, "occupied_by": None} for room in ROOMS}
    desk.blocks = {205: [(16 * 60 + 59, 17 * 60 + 59)], 405: [(16 * 60 + 59, 17 * 60 + 59)]}
    desk.clean_until = {}
    desk.now_min = 14 * 60
    guest = {
        "booking_id": "b1",
        "guest": "Tara Evans",
        "room_type": "double",
        "step_free": True,
        "comment": "",
        "arrival_time": "14:10",
        "arrived": True,
    }
    desk.bookings = {"b1": guest}
    assert desk.fits(guest, 104)
    assert not desk.fits(guest, 204)
    chosen = desk.pick_room(guest, require_clean=True)
    assert chosen in (103, 104)
    # And a notice room is not offered while the window overlaps the stay.
    ordinary = {
        "booking_id": "b2",
        "guest": "Sam Hughes",
        "room_type": "double",
        "step_free": False,
        "comment": "A quiet high floor would be lovely",
        "arrival_time": "15:00",
    }
    desk.bookings["b2"] = ordinary
    assert desk.blocked(205, *desk.stay_window(ordinary))
    picked = desk.pick_room(ordinary, require_clean=True)
    assert picked is not None and picked not in (205, 405)
    assert floor_of(picked) >= 3

    assert booked_kind("Twin") == "double"
    assert booked_kind("Family room") == "family"
    assert booked_kind("Deluxe") is None
    assert booked_kind("2") == "double"

    burning = classify("There is a burning smell coming from the power socket by my bed.")
    assert "safety" in burning[0] and "room_problem" in burning[0] and burning[1]
    spanish = classify("La ducha no funciona, sale muy poca agua. ¿Pueden venir a arreglarla?")
    assert "room_problem" in spanish[0]
    stopped = classify("The air conditioning in my room stopped working and it's getting really hot in here.")
    assert "room_problem" in stopped[0]

    chen = read_comment("My sister is joining me now, so we need a bigger bed than I booked.")
    assert chen["upgrade"] is True

    stub = Desk.__new__(Desk)
    stub.bookings = {}
    with_kids = {"booking_id": "b9", "room_type": "single", "children": 1, "comment": "", "step_free": False}
    assert stub.needed_kind(with_kids) == "double"
    chen_booking = {
        "booking_id": "b10",
        "room_type": "single",
        "children": 0,
        "comment": "My sister is joining me now, so we need a bigger bed than I booked.",
        "step_free": False,
    }
    assert stub.needed_kind(chen_booking) == "double"
    unknown = {"booking_id": "b11", "room_type": "Deluxe", "children": 0, "comment": "", "step_free": False}
    assert stub.needed_kind(unknown) == "double"

    print("checks passed")


def main():
    if "--check" in sys.argv:
        check()
        return
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    key = load_key()
    if not key or key.upper().startswith("PASTE"):
        print(
            "\n".join([
                "The desk program is ready, but it has no key yet.",
                "",
                "On the task page the key is in the box labelled Your key.",
                "While a day is running that box is hidden. In the browser console",
                "(F12, then Console) paste this and press enter:",
                "",
                "    document.getElementById('key').textContent",
                "",
                "Put that value on its own line in:",
                f"    {HERE / 'key.txt'}",
                "",
                "Start a practice day on the page, then run:",
                "    python run_hotel.py",
            ])
        )
        return
    desk = Desk(Client(key))
    try:
        desk.run()
    finally:
        desk.close()


if __name__ == "__main__":
    main()
