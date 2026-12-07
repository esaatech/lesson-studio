"""A silent hold after a pause line. Same picture, no speech."""

HOLD_SECONDS = 2.0
HOLD_SUFFIX = "-hold"


def is_hold_beat(beat: dict) -> bool:
    if beat.get("hold"):
        return True
    if str(beat.get("hold_for") or "").strip():
        return True
    return str(beat.get("id") or "").endswith(HOLD_SUFFIX)


def is_hold_for(beat: dict, beat_id: str) -> bool:
    if not is_hold_beat(beat):
        return False
    marked = str(beat.get("hold_for") or "").strip()
    if marked:
        return marked == beat_id
    return str(beat.get("id") or "") == hold_id_for(beat_id)


def hold_id_for(beat_id: str) -> str:
    base = beat_id[: 64 - len(HOLD_SUFFIX)] or "b"
    return f"{base}{HOLD_SUFFIX}"


def beats_without(beats: list[dict], beat_id: str) -> list[dict]:
    return [
        beat
        for beat in beats
        if str(beat.get("id")) != beat_id and str(beat.get("hold_for") or "") != beat_id
    ]


def insert_after_id(beats: list[dict], after_id: str | None) -> str | None:
    if not after_id:
        return None
    for index, beat in enumerate(beats):
        if str(beat.get("id")) != after_id:
            continue
        nxt = beats[index + 1] if index + 1 < len(beats) else None
        if nxt is not None and is_hold_for(nxt, after_id):
            return str(nxt.get("id"))
        return after_id
    return after_id


def sync_hold_beat(beats: list[dict], index: int, checkpoint: bool) -> list[dict]:
    current = beats[index]
    nxt = beats[index + 1] if index + 1 < len(beats) else None
    ours = nxt is not None and is_hold_for(nxt, str(current.get("id")))
    if checkpoint:
        hold = hold_from(current)
        if ours:
            old_end = float(nxt.get("end") or 0)
            beats[index + 1] = hold
            _shift(beats, index + 2, round(float(hold["end"]) - old_end, 3))
        else:
            beats.insert(index + 1, hold)
            _shift(beats, index + 2, HOLD_SECONDS)
        return beats
    if ours:
        removed = beats.pop(index + 1)
        _shift(beats, index + 1, -_span(removed))
    return beats


def hold_from(parent: dict) -> dict:
    from app.lesson_store import copy_layout

    start = round(float(parent.get("end") or 0), 3)
    settings = parent.get("settings")
    return {
        "id": hold_id_for(str(parent.get("id"))),
        "hold": True,
        "still": True,
        "hold_for": str(parent.get("id")),
        "text": str(parent.get("text") or ""),
        "visual": str(parent.get("visual") or ""),
        "kind": parent.get("kind") or "wording",
        "checkpoint": False,
        "audio_file": "",
        "words": [],
        "component": parent.get("component") or "",
        "settings": dict(settings) if isinstance(settings, dict) else {},
        "layout": copy_layout(parent.get("layout") if isinstance(parent.get("layout"), dict) else None),
        "duration": HOLD_SECONDS,
        "start": start,
        "end": round(start + HOLD_SECONDS, 3),
        "pause_after": 0.0,
    }


def _shift(beats: list[dict], start_index: int, delta: float) -> None:
    if not delta:
        return
    for later in beats[start_index:]:
        later["start"] = round(float(later.get("start") or 0) + delta, 3)
        later["end"] = round(float(later.get("end") or 0) + delta, 3)


def _span(beat: dict) -> float:
    duration = float(beat.get("duration") or 0)
    if duration <= 0:
        duration = max(0.0, float(beat.get("end") or 0) - float(beat.get("start") or 0))
    return duration + float(beat.get("pause_after") or 0)
