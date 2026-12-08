"""Tools the WhatsApp assistant's model may call.

Same contract as the call-time tools in ``tools.py`` (JSON Schema arguments, a
handler returning a JSON-serialisable dict), with two differences: handlers are
async, and each receives a :class:`ToolContext` holding the user's session, the
Maps client and the confirmation gate.

``create_call_request`` never takes a phone number from the model. It dials the
number Place Details returned for the place last looked up, and only after the
user has said YES to the confirmation summary.

Place ids stay out of the model's view entirely. ``google_places`` returns
numbered results and keeps the ids in the session, so the model can only refer
to a place it was actually shown, and has nothing to leak into a reply.
"""

from __future__ import annotations

import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import Any, Protocol

from maps import TRAVEL_MODES, Maps, MapsError, Place, PlaceDetails, RouteStep
from phone import PhoneNumberError, find_numbers, region_of, whatsapp_to_e164
from session import Session
from state_machine import MAX_ATTEMPTS_PER_NUMBER
from tasks import Task, create_task
from tools import Tool, ToolError

MAX_LOCATION_CHARS = 200
MAX_QUERY_CHARS = 120


class Confirmer(Protocol):
    async def ask_to_confirm(self, task: Task) -> None:
        """Send the who / what / when summary; nothing is dialled until YES."""
        ...


@dataclass
class ToolContext:
    session: Session
    maps: Maps
    gate: Confirmer | None = None
    # Set when a tool sent the user a confirmation summary during this turn.
    confirmation_opened: bool = False
    # reminders.ReminderStore, when the gateway has one.
    reminders: Any = None


@dataclass(frozen=True)
class AssistantTool(Tool):
    handler: Callable[..., Awaitable[dict[str, Any]]]


def _text(value: Any, name: str, limit: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ToolError(f"{name} must not be empty")
    value = " ".join(value.split())
    if len(value) > limit:
        raise ToolError(f"{name} is longer than {limit} characters")
    return value


# ---------------------------------------------------------------------------
# set_user_location
# ---------------------------------------------------------------------------

SET_USER_LOCATION_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "address": {
            "type": "string",
            "description": (
                "The address or area exactly as the user gave it, e.g. "
                "'950 Main St, Worcester, MA' or 'Back Bay, Boston'."
            ),
            "maxLength": MAX_LOCATION_CHARS,
        },
    },
    "required": ["address"],
    "additionalProperties": False,
}


async def set_user_location(ctx: ToolContext, address: str) -> dict[str, Any]:
    """Save the user's address as the default for "near me" searches."""
    ctx.session.location = _text(address, "address", MAX_LOCATION_CHARS)
    return {"status": "saved", "location": ctx.session.location}


# ---------------------------------------------------------------------------
# google_places
# ---------------------------------------------------------------------------

GOOGLE_PLACES_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "query": {
            "type": "string",
            "description": "What to look for, e.g. 'pharmacy' or 'vegan bakery'.",
            "maxLength": MAX_QUERY_CHARS,
        },
        "near": {
            "type": "string",
            "description": (
                "Where to search. Leave out for 'near me' so the user's saved address is used."
            ),
            "maxLength": MAX_LOCATION_CHARS,
        },
    },
    "required": ["query"],
    "additionalProperties": False,
}


def _result(number: int, place: Place) -> dict[str, Any]:
    result: dict[str, Any] = {"result_number": number, "name": place.name}
    if place.address:
        result["address"] = place.address
    if place.rating is not None:
        result["rating"] = place.rating
    if place.ratings_total is not None:
        result["ratings_total"] = place.ratings_total
    if place.open_now is not None:
        result["open_now"] = place.open_now
    return result


async def google_places(ctx: ToolContext, query: str, near: str | None = None) -> dict[str, Any]:
    """Places Text Search around ``near``, or the saved address."""
    query = _text(query, "query", MAX_QUERY_CHARS)
    location = _text(near, "near", MAX_LOCATION_CHARS) if near else ctx.session.location
    if not location:
        return {
            "status": "need_location",
            "message": "No saved address. Ask the user where they are, then save it.",
        }
    try:
        places = await ctx.maps.text_search(f"{query} near {location}")
    except MapsError:
        return {"status": "error", "message": "Places search is unavailable right now."}
    ctx.session.places = places
    if not places:
        return {"status": "no_results", "query": query, "near": location}
    return {
        "status": "ok",
        "near": location,
        "results": [_result(number, place) for number, place in enumerate(places, start=1)],
    }


# ---------------------------------------------------------------------------
# place_details
# ---------------------------------------------------------------------------

NOT_AVAILABLE = "Not available"
MAX_REVIEW_CHARS = 200
_PRICE_LEVELS = {0: "Free", 1: "$", 2: "$$", 3: "$$$", 4: "$$$$"}

PLACE_DETAILS_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "place": {
            "type": "string",
            "description": (
                "Which place from the last google_places search: its result number "
                "(e.g. '1' for 'the first one') or its name as listed."
            ),
            "maxLength": MAX_QUERY_CHARS,
        },
    },
    "required": ["place"],
    "additionalProperties": False,
}

_ORDINALS = {"first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "last": -1}


def resolve_place(session: Session, place: str) -> Place | None:
    """The place from the last search that ``place`` refers to, if exactly one matches."""
    wanted = " ".join(place.lower().split())
    exact = [p for p in session.places if p.name.lower() == wanted]
    if exact:
        return exact[0]
    words = wanted.replace("#", " ").split()
    number = next((int(w) for w in words if w.isdigit()), None)
    if number is None:
        number = next((_ORDINALS[w] for w in words if w in _ORDINALS), None)
    if number is not None:
        if number == -1:
            return session.places[-1] if session.places else None
        return session.places[number - 1] if 1 <= number <= len(session.places) else None
    partial = [p for p in session.places if wanted in p.name.lower()]
    return partial[0] if len(partial) == 1 else None


def _or_not_available(value: Any) -> Any:
    return NOT_AVAILABLE if value in (None, "", ()) else value


def details_result(details: PlaceDetails) -> dict[str, Any]:
    """What the model is shown. Missing fields say "Not available", never a guess."""
    return {
        "status": "ok",
        "name": details.name,
        "address": _or_not_available(details.address),
        "phone": _or_not_available(details.phone),
        "website": _or_not_available(details.website),
        "opening_hours": list(details.opening_hours) or NOT_AVAILABLE,
        "rating": _or_not_available(details.rating),
        "price_level": _PRICE_LEVELS.get(details.price_level, NOT_AVAILABLE),
        "reviews": [
            {
                "author": review.author,
                "rating": _or_not_available(review.rating),
                "text": review.text[:MAX_REVIEW_CHARS],
            }
            for review in details.reviews
        ]
        or NOT_AVAILABLE,
        "maps_url": _or_not_available(details.maps_url),
    }


async def place_details(ctx: ToolContext, place: str) -> dict[str, Any]:
    """Phone, address, website, hours, rating, price level, reviews and Maps link."""
    place = _text(place, "place", MAX_QUERY_CHARS)
    found = resolve_place(ctx.session, place)
    if found is None:
        return {
            "status": "not_found",
            "message": f"No place in the last search matches {place!r}. Search first or ask.",
        }
    try:
        details = await ctx.maps.place_details(found.place_id)
    except MapsError:
        return {"status": "error", "message": "Place details are unavailable right now."}
    if not details.name:
        details = replace(details, name=found.name)
    ctx.session.current_place = details
    return details_result(details)


# ---------------------------------------------------------------------------
# create_call_request
# ---------------------------------------------------------------------------

MAX_TASK_CHARS = 300
MAX_DETAILS_CHARS = 1000

CREATE_CALL_REQUEST_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "task": {
            "type": "string",
            "description": (
                "What to get done on the call, in one line, e.g. 'Ask whether they have "
                "amoxicillin 500 mg in stock and hold it for pickup today'."
            ),
            "maxLength": MAX_TASK_CHARS,
        },
        "details": {
            "type": "string",
            "description": (
                "Everything the store may need, as the user gave it: the customer's name, "
                "the item or service, dates and times, preferences. Never invent any of it."
            ),
            "maxLength": MAX_DETAILS_CHARS,
        },
        "questions_asked": {
            "type": "boolean",
            "description": (
                "True once you have asked the user the 2-3 most important questions for this "
                "call and have their answers, or they told you to just call."
            ),
        },
    },
    "required": ["task", "details", "questions_asked"],
    "additionalProperties": False,
}


def max_attempts_from_env() -> int:
    return int(os.environ.get("MAX_ATTEMPTS_PER_NUMBER", MAX_ATTEMPTS_PER_NUMBER))


def dialable_number(details: PlaceDetails, user_phone: str) -> str | None:
    """The E.164 number Google lists for the place, or None. Never anything else."""
    try:
        region = region_of(whatsapp_to_e164(user_phone))
    except PhoneNumberError:
        region = None
    for listed in (details.international_phone, details.phone):
        if listed:
            numbers = find_numbers(listed, region)
            if numbers:
                return numbers[0]
    return None


async def create_call_request(
    ctx: ToolContext, task: str, details: str, questions_asked: bool
) -> dict[str, Any]:
    """Prepare a call to the place last looked up and ask the user to confirm it."""
    goal = _text(task, "task", MAX_TASK_CHARS)
    details = _text(details, "details", MAX_DETAILS_CHARS)
    if questions_asked is not True:
        return {
            "status": "ask_first",
            "message": (
                "Ask the user the 2-3 most important questions for this call in one message, "
                "then call create_call_request with their answers."
            ),
        }
    place = ctx.session.current_place
    if place is None:
        return {"status": "need_place", "message": "Look the store up with place_details first."}
    number = dialable_number(place, ctx.session.user_phone)
    if number is None:
        return {
            "status": "no_phone",
            "message": f"Google has no phone number for {place.name}, so it can't be called.",
        }
    if ctx.gate is None:
        return {"status": "error", "message": "Calling isn't available right now."}

    session = ctx.session
    call = create_task(session.user_phone, goal)
    call.goal, call.callee_name, call.numbers = goal, place.name, [number]
    call.details, call.place_id = details, place.place_id
    call.user_name, call.user_location = session.user_name, session.location
    call.max_attempts = max(1, max_attempts_from_env())
    if session.last_call_place_id == place.place_id:
        call.follow_up_of = session.last_call_task_id
    await ctx.gate.ask_to_confirm(call)
    ctx.confirmation_opened = True
    return {
        "status": "awaiting_confirmation",
        "message": "The user was sent the call summary and must reply YES before it is dialled.",
    }


# ---------------------------------------------------------------------------
# get_directions
# ---------------------------------------------------------------------------

GET_DIRECTIONS_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "destination": {
            "type": "string",
            "description": (
                "Where to go: 'there' for the place last discussed, a place from the last "
                "search (its number or name), or any address."
            ),
            "maxLength": MAX_LOCATION_CHARS,
        },
        "origin": {
            "type": "string",
            "description": "Where to start. Leave out to start from the user's saved address.",
            "maxLength": MAX_LOCATION_CHARS,
        },
        "mode": {
            "type": "string",
            "description": "How the user travels. Use driving unless the user names a mode.",
            "enum": list(TRAVEL_MODES),
        },
    },
    "required": ["destination"],
    "additionalProperties": False,
}

_THERE = {"there", "it", "them", "the store", "the place", "that place", "that store"}


def _is_there(destination: str) -> bool:
    return destination.lower().strip(" ?.!") in _THERE


def _destination(session: Session, destination: str) -> tuple[str, str]:
    """``(what to send Google, what to call it)``: found places go by place id."""
    current = session.current_place
    if current is not None and (
        _is_there(destination) or destination.lower().strip() == current.name.lower()
    ):
        return f"place_id:{current.place_id}", current.name
    if not _is_there(destination) and (found := resolve_place(session, destination)) is not None:
        return f"place_id:{found.place_id}", found.name
    return destination, destination


def _step(step: RouteStep) -> str:
    return f"{step.instruction} ({step.distance})" if step.distance else step.instruction


async def get_directions(
    ctx: ToolContext, destination: str, origin: str | None = None, mode: str = "driving"
) -> dict[str, Any]:
    """Distance, ETA and the first route steps, from the saved address by default."""
    destination = _text(destination, "destination", MAX_LOCATION_CHARS)
    if mode not in TRAVEL_MODES:
        raise ToolError(f"mode must be one of {', '.join(TRAVEL_MODES)}")
    start = _text(origin, "origin", MAX_LOCATION_CHARS) if origin else ctx.session.location
    if not start:
        return {
            "status": "need_location",
            "message": "No saved address. Ask the user where they're starting from.",
        }
    if _is_there(destination) and ctx.session.current_place is None:
        return {"status": "need_destination", "message": "Ask the user where they want to go."}
    target, label = _destination(ctx.session, destination)
    try:
        route = await ctx.maps.directions(start, target, mode)
    except MapsError:
        return {"status": "error", "message": "Directions are unavailable right now."}
    if route is None:
        return {"status": "no_route", "from": start, "to": label, "mode": mode}
    result: dict[str, Any] = {
        "status": "ok",
        "from": route.start_address or start,
        # A found place keeps its name; the id behind it never reaches the model.
        "to": label if target.startswith("place_id:") else route.end_address or label,
        "mode": mode,
        "distance": route.distance,
        "eta": route.duration,
        "steps": [_step(step) for step in route.steps],
    }
    if route.duration_in_traffic and route.duration_in_traffic != route.duration:
        result["eta_in_traffic"] = route.duration_in_traffic
    return result


# ---------------------------------------------------------------------------
# set_language
# ---------------------------------------------------------------------------

SET_LANGUAGE_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "language": {
            "type": "string",
            "description": "en = English, es = Spanish, hi = Hindi.",
            "enum": ["en", "es", "hi"],
        },
    },
    "required": ["language"],
    "additionalProperties": False,
}


async def set_language(ctx: ToolContext, language: str) -> dict[str, Any]:
    """Save the user's reply language; replies and reminders use it from now on."""
    from language import LANGUAGE_NAMES

    if language not in LANGUAGE_NAMES:
        raise ToolError("language must be one of en, es, hi")
    ctx.session.language = language
    name = LANGUAGE_NAMES[language]
    return {"status": "saved", "language": language, "message": f"Reply in {name} from now on."}


# ---------------------------------------------------------------------------
# set_reminder / list_reminders / cancel_reminder
# ---------------------------------------------------------------------------

SET_REMINDER_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "message": {"type": "string", "description": "What to remind the user about.",
                    "maxLength": 300},
        "remind_in_minutes": {"type": "integer", "minimum": 1, "maximum": 525600,
                              "description": "Minutes from now, e.g. 30, 120 or 1440."},
    },
    "required": ["message", "remind_in_minutes"],
    "additionalProperties": False,
}  # fmt: skip

LIST_REMINDERS_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "which": {"type": "string", "enum": ["pending"], "description": "Always 'pending'."}
    },
    "required": ["which"],
    "additionalProperties": False,
}

CANCEL_REMINDER_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {"number": {"type": "integer", "minimum": 1,
                              "description": "The reminder's number from list_reminders."}},
    "required": ["number"],
    "additionalProperties": False,
}  # fmt: skip


def _reminder_store(ctx: ToolContext) -> Any:
    if ctx.reminders is None:
        raise ToolError("reminders are not available")
    return ctx.reminders


async def set_reminder(ctx: ToolContext, message: str, remind_in_minutes: int) -> dict[str, Any]:
    import reminders

    store = _reminder_store(ctx)
    if not isinstance(remind_in_minutes, int) or not 1 <= remind_in_minutes <= 525600:
        raise ToolError("remind_in_minutes must be between 1 and 525600")
    when = reminders.utcnow() + reminders.timedelta(minutes=remind_in_minutes)
    language = ctx.session.language or "en"
    try:
        store.add(ctx.session.user_phone, message, when, language)
    except reminders.ReminderError as exc:
        return {"status": "error", "message": str(exc)}
    return {"status": "set", "in": reminders.describe_delay(remind_in_minutes), "message": message}


async def list_reminders(ctx: ToolContext, which: str = "pending") -> dict[str, Any]:
    import reminders

    pending = _reminder_store(ctx).pending_for(ctx.session.user_phone)
    now = reminders.utcnow()
    return {
        "status": "ok",
        "reminders": [
            {
                "number": number,
                "message": view.message,
                "in": reminders.describe_delay(
                    max(1, round((view.remind_at - now).total_seconds() / 60))
                ),
            }
            for number, view in enumerate(pending, start=1)
        ],
    }


async def cancel_reminder(ctx: ToolContext, number: int) -> dict[str, Any]:
    cancelled = _reminder_store(ctx).cancel(ctx.session.user_phone, int(number))
    if cancelled is None:
        return {"status": "not_found", "message": f"No pending reminder number {number}."}
    return {"status": "cancelled", "message": cancelled.message}


ASSISTANT_TOOLS: tuple[AssistantTool, ...] = (
    AssistantTool(
        name="set_user_location",
        description=(
            "Save the user's address so 'near me' searches use it. Call this whenever the "
            "user tells you where they are or where they live."
        ),
        parameters=SET_USER_LOCATION_PARAMETERS,
        handler=set_user_location,
    ),
    AssistantTool(
        name="google_places",
        description=(
            "Find real businesses with Google Places. ALWAYS use this to find or recommend a "
            "store, restaurant or service; never answer from memory. Results are numbered."
        ),
        parameters=GOOGLE_PLACES_PARAMETERS,
        handler=google_places,
    ),
    AssistantTool(
        name="place_details",
        description=(
            "Get a found place's phone number, address, website, opening hours, rating, price "
            "level, reviews and Google Maps link. Use for 'the first one', 'tell me more about "
            "X', or any question about a place from the last search."
        ),
        parameters=PLACE_DETAILS_PARAMETERS,
        handler=place_details,
    ),
    AssistantTool(
        name="create_call_request",
        description=(
            "Call the store from the last place_details lookup on the user's behalf. Only use "
            "it after asking the 2-3 key questions for the call. The user is sent a summary "
            "and nothing is dialled until they reply YES."
        ),
        parameters=CREATE_CALL_REQUEST_PARAMETERS,
        handler=create_call_request,
    ),
    AssistantTool(
        name="get_directions",
        description=(
            "Distance, travel time (ETA) and route steps to a place, from the user's saved "
            "address by default. Use for 'how far', 'how long to get there', 'directions'."
        ),
        parameters=GET_DIRECTIONS_PARAMETERS,
        handler=get_directions,
    ),
    AssistantTool(
        name="set_language",
        description=(
            "Set the user's reply language. Use it whenever the user asks you to speak "
            "English, Spanish or Hindi ('habla español', 'Hindi mein baat karo')."
        ),
        parameters=SET_LANGUAGE_PARAMETERS,
        handler=set_language,
    ),
    AssistantTool(
        name="set_reminder",
        description=(
            "Set a WhatsApp reminder. ALWAYS use it for 'remind me', 'alert me', "
            "'notify me in X'. Convert the time into minutes from now."
        ),
        parameters=SET_REMINDER_PARAMETERS,
        handler=set_reminder,
    ),
    AssistantTool(
        name="list_reminders",
        description="List the user's pending reminders, numbered, soonest first.",
        parameters=LIST_REMINDERS_PARAMETERS,
        handler=list_reminders,
    ),
    AssistantTool(
        name="cancel_reminder",
        description="Cancel a pending reminder by its number from list_reminders.",
        parameters=CANCEL_REMINDER_PARAMETERS,
        handler=cancel_reminder,
    ),
)

ASSISTANT_TOOL_REGISTRY: dict[str, AssistantTool] = {tool.name: tool for tool in ASSISTANT_TOOLS}


def assistant_tool_schemas() -> list[dict[str, Any]]:
    return [tool.as_openai_schema() for tool in ASSISTANT_TOOLS]


async def dispatch(ctx: ToolContext, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    tool = ASSISTANT_TOOL_REGISTRY.get(name)
    if tool is None:
        raise ToolError(f"unknown tool: {name!r}")
    return await tool.handler(ctx, **arguments)
