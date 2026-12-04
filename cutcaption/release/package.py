"""Publish per-language captions and evidence from the same project snapshot."""

from dataclasses import asdict
from html import escape
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from ..model.project import project_data
from ..quality.checks import inspect
from ..timing.broadcast import BroadcastClock, broadcast_for_project
from ..timing.timeline import milliseconds, timecode


def digest(data):
    return hashlib.sha256(data).hexdigest()


def caption_text(value):
    return escape(value, quote=False)


def render_track(project, language, broadcast=None):
    timeline = project.timeline
    if broadcast is None:
        spec = broadcast_for_project(project)
    elif isinstance(broadcast, str):
        spec = BroadcastClock.create(timeline.clock, broadcast)
    else:
        spec = broadcast
    speaker_names = dict(project.speakers)
    lines = ["WEBVTT", ""]
    entries = []
    for cue in project.track_cues(language):
        start_tick, end_tick = timeline.tick(cue.start), timeline.tick(cue.end)
        start = milliseconds(start_tick, timeline.clock)
        end = milliseconds(end_tick, timeline.clock)
        if start == end:
            raise ValueError(f"{cue.id}: nonempty interval collapses at millisecond precision")
        span = spec.range_at_ticks(start_tick, end_tick)
        voice = caption_text(" ".join(speaker_names[cue.speaker].split()))
        # A literal blank would terminate a WebVTT cue, so encode it as a space entity.
        body = "\n".join(caption_text(line) if line.strip() else "&#32;"
                         for line in cue.text.splitlines())
        position = "line:0%" if cue.lane == "top" else "line:90%"
        ordinal = len(entries) + 1
        lines.extend((str(ordinal), f"{timecode(start)} --> {timecode(end)} {position}",
                      f"<v {voice}>{body}</v>", ""))
        entries.append({"id": cue.id, "ordinal": ordinal, "parent": cue.parent, "speaker": cue.speaker,
                        "lane": cue.lane, "frames": [cue.start, cue.end],
                        "ticks": [start_tick, end_tick], "milliseconds": [start, end],
                        # Broadcast evidence uses the same canonical mapping as the workbench.
                        "timecode": [span.start_timecode, span.end_timecode],
                        "distribution_frames": [span.start_frame, span.end_frame],
                        "distribution_frame_count": span.frame_count})
    return ("\n".join(lines) + "\n").encode("utf-8"), entries


def publish(project, destination, languages=None, start_timecode=None, *, start=None,
           broadcast_start=None):
    """Publish a new named output directory in an existing parent.

    The episode's 29.97 drop-frame start may be given as ``start_timecode``
    (or the ``start`` / ``broadcast_start`` aliases); it overrides the
    per-episode broadcast start stored in the project.  An invalid start is
    rejected before any output directory or staging area is created.
    """
    supplied = [value for value in (start_timecode, start, broadcast_start) if value is not None]
    if len(set(supplied)) > 1:
        raise ValueError("pass the broadcast start under only one of start_timecode, start or broadcast_start")
    start_timecode = supplied[0] if supplied else None
    destination = Path(destination)
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(f"{destination.name} already exists")
    languages = tuple(track.language for track in project.tracks) if languages is None else tuple(languages)
    if not languages or len(set(languages)) != len(languages):
        raise ValueError("select one or more distinct tracks")
    # Resolve and validate the broadcast epoch first: a bad episode start
    # must stop the whole package without leaving files behind.
    broadcast = broadcast_for_project(project, start_timecode)
    serialized = json.dumps(project_data(project), sort_keys=True, ensure_ascii=False).encode("utf-8")
    timeline = project.timeline
    evidence = {
        "title": project.title, "version": project.version, "project_sha256": digest(serialized),
        "clock": timeline.clock, "render_frames": len(timeline.frames),
        "render_ticks": timeline.boundaries[-1], "cuts": list(timeline.cuts),
        "broadcast": broadcast.evidence(), "tracks": {},
        "markers": [{**asdict(marker), "tick": timeline.tick(marker.frame),
                     "timecode": broadcast.label_at_tick(timeline.tick(marker.frame)),
                     "distribution_frame": broadcast.frame_at_tick(timeline.tick(marker.frame))}
                    for marker in project.markers],
        "losses": [asdict(loss) for loss in project.losses],
        "findings": [asdict(finding) for finding in inspect(project, languages)],
    }
    with TemporaryDirectory(prefix=".cutcaption-", dir=destination.parent) as staging:
        package = Path(staging) / "package"
        package.mkdir()
        for language in languages:
            data, entries = render_track(project, language, broadcast)
            name = language + ".vtt"
            (package / name).write_bytes(data)
            evidence["tracks"][language] = {"file": name, "sha256": digest(data), "cues": entries}
        audit = json.dumps(evidence, ensure_ascii=False, indent=2) + "\n"
        (package / "review.json").write_bytes(audit.encode("utf-8"))
        if destination.exists() or destination.is_symlink():
            raise FileExistsError(f"{destination.name} already exists")
        package.rename(destination)
    return evidence
