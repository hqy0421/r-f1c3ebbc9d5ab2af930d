"""29.97 drop-frame broadcast timecode and exact program-time mapping.

TV distribution labels run on the SMPTE drop-frame grid (nominal 30 fps,
actual rate 30000/1001).  At every ordinary minute (minutes not divisible by
10) the two labels ``MM:00:00;00`` and ``MM:00:00;01`` are skipped; the tenth
minute and every later decadal minute keep continuous labels
(``...:59;29`` -> ``MM:00:00;00``).

The project clock (ticks per second) and its frame boundaries stay the
source of truth for in-program relative time.  A broadcast start timecode is
only an epoch label: program frame zero is assigned that label and every
later distribution frame advances the actual 29.97 frame axis by one.  The
same :class:`BroadcastClock` mapping is used by the workbench positioning
readout and by the delivery evidence, so a half-frame VFR boundary lands on
exactly one distribution frame in both places.
"""

from dataclasses import dataclass, field
import re

from .timeline import integer

DF_RATE_NUM = 30000
DF_RATE_DEN = 1001
"""Actual broadcast frame rate as ``numerator / denominator`` frames/second."""

NOMINAL_FPS = 30
DROP_FRAMES_PER_ORDINARY_MINUTE = 2
"""Labels skipped at the start of each non-decadal minute."""

FRAMES_PER_NOMINAL_MINUTE = 1800
FRAMES_PER_NOMINAL_TEN_MINUTES = 18000
ACTUAL_FRAMES_PER_TEN_MINUTES = 17982
"""18000 nominal labels minus the 18 labels dropped in nine ordinary minutes."""

_TIMECODE_RE = re.compile(
    r"^\s*(\d{1,3}):([0-5]?\d):([0-5]?\d)([;:])(\d{1,2})\s*$"
)


class BroadcastTimecodeError(ValueError):
    """A broadcast start timecode or frame mapping is invalid."""


@dataclass(frozen=True)
class Timecode:
    """A parsed ``HH:MM:SS;FF`` label on the nominal 30 fps grid."""

    hours: int
    minutes: int
    seconds: int
    frames: int
    drop_frame: bool = True

    @property
    def total_minutes(self):
        return self.hours * 60 + self.minutes

    def nominal_frames(self):
        """Label position counted as if the grid ran at a constant 30 fps."""
        return ((self.total_minutes * 60 + self.seconds) * NOMINAL_FPS
                + self.frames)

    def actual_frames(self):
        """Zero-based index of the real 29.97 frame carrying this label.

        The standard drop-frame relation is
        ``n = L - 2 * (M - M // 10)`` where ``L`` is the nominal label
        count and ``M`` the total minute count.
        """
        count = self.nominal_frames()
        if self.drop_frame:
            minute = self.total_minutes
            count -= DROP_FRAMES_PER_ORDINARY_MINUTE * (minute - minute // 10)
        return count

    def render(self, separator=";"):
        frame_sep = separator if self.drop_frame else ":"
        return (f"{self.hours:02d}:{self.minutes:02d}:{self.seconds:02d}"
                f"{frame_sep}{self.frames:02d}")

    def __str__(self):
        return self.render()


# A few domain aliases used across the public facades and reports.
BroadcastTimecode = Timecode


def parse_timecode(value, *, title="start timecode", drop_frame=True,
                   validate_drop=True):
    """Parse a broadcast timecode string.

    Accepts the canonical drop-frame form ``HH:MM:SS;FF`` and the
    colon-separated form ``HH:MM:SS:FF``.  Range checks and drop-frame
    label legality are enforced so an invalid episode start aborts the whole
    package instead of producing a shifted manifest.
    """
    if isinstance(value, Timecode):
        return value
    if not isinstance(value, str):
        raise BroadcastTimecodeError(
            f"invalid {title}: expected a timecode string such as "
            f"01:00:00;00, got {value!r}")
    match = _TIMECODE_RE.fullmatch(value)
    if match is None:
        raise BroadcastTimecodeError(
            f"invalid {title} {value!r}: expected HH:MM:SS;FF at 29.97 "
            f"drop-frame (for example 01:00:00;00)")
    hours, minutes, seconds, _separator, frames = match.groups()
    hours, minutes, seconds, frames = map(int, (hours, minutes, seconds, frames))
    if minutes >= 60 or seconds >= 60:
        raise BroadcastTimecodeError(
            f"invalid {title} {value!r}: minutes and seconds must be in "
            f"the range 0..59")
    if frames >= NOMINAL_FPS:
        raise BroadcastTimecodeError(
            f"invalid {title} {value!r}: frame {frames} is outside the "
            f"0..{NOMINAL_FPS - 1} frame range")
    if hours > 999:
        raise BroadcastTimecodeError(
            f"invalid {title} {value!r}: hours must be at most 999")
    tc = Timecode(hours, minutes, seconds, frames, drop_frame)
    minute = tc.total_minutes
    if (drop_frame and validate_drop and seconds == 0 and frames < 2
            and minute % 10 != 0):
        skipped_hour, skipped_minute = divmod(minute, 60)
        skipped = (f"{skipped_hour:02d}:{skipped_minute:02d}:00;00 and "
                   f"{skipped_hour:02d}:{skipped_minute:02d}:00;01")
        first_label = f"{skipped_hour:02d}:{skipped_minute:02d}:00;02"
        raise BroadcastTimecodeError(
            f"invalid {title} {value!r}: drop-frame timecode skips labels "
            f"{skipped} at an ordinary minute; use the first real label "
            f"({first_label}) or start on a tenth-minute boundary")
    return tc


# Convenience aliases.
parse_df_timecode = parse_timecode
parse_broadcast_timecode = parse_timecode
validate_start_timecode = parse_timecode


def df_label(frame_index):
    """Format a zero-based actual 29.97 frame index as a DF label.

    The index runs on the real frame axis (one increment per delivered
    frame); the returned label applies the ordinary-minute skips and keeps
    every tenth minute continuous.
    """
    if type(frame_index) is not int or frame_index < 0:
        raise BroadcastTimecodeError("distribution frame index must be a non-negative integer")
    block, remainder = divmod(frame_index, ACTUAL_FRAMES_PER_TEN_MINUTES)
    minute_base = 10 * block
    if remainder < FRAMES_PER_NOMINAL_MINUTE:
        # Minute 0 of the ten-minute block: every label is used.
        minute_in_block = 0
        within_minute = remainder
        seconds, frames = divmod(within_minute, NOMINAL_FPS)
    else:
        # Ordinary minutes 1..9 of the block lose their first two labels.
        after_first_minute = remainder - FRAMES_PER_NOMINAL_MINUTE
        minute_offset, label_offset = divmod(
            after_first_minute, FRAMES_PER_NOMINAL_MINUTE - DROP_FRAMES_PER_ORDINARY_MINUTE)
        minute_in_block = minute_offset + 1
        nominal_within_minute = label_offset + DROP_FRAMES_PER_ORDINARY_MINUTE
        seconds, frames = divmod(nominal_within_minute, NOMINAL_FPS)
    total_minutes = minute_base + minute_in_block
    hours, minutes = divmod(total_minutes, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d};{frames:02d}"


# Domain aliases for the formatter.
drop_frame_label = df_label
format_drop_frame = df_label


def drop_frame_timecode(frame_index, start=None):
    """Return the broadcast DF label for a program distribution frame.

    ``frame_index`` is the relative frame index measured from program zero.
    When ``start`` is a timecode string or :class:`Timecode`, that label is
    the epoch of program frame zero and the returned label runs from the
    non-zero episode start while preserving relative frame order.
    """
    base = 0
    if start is not None:
        origin = parse_timecode(start, title="broadcast start timecode") \
            if isinstance(start, str) else start
        base = origin.actual_frames() if origin.drop_frame else origin.nominal_frames()
    return df_label(base + frame_index)


def timecode_frame(label):
    """Inverse of :func:`df_label` for a legal DF label string."""
    return parse_timecode(label).actual_frames()


def distribution_frame(tick, clock, rate_num=DF_RATE_NUM, rate_den=DF_RATE_DEN):
    """Snap exact program time ``tick / clock`` seconds to a distribution frame.

    The 29.97 grid is ``rate_num / rate_den`` frames per second and the
    mapping is nearest-frame with exact half-frame ties rounded up, matching
    the project's millisecond tie-up convention.  Integer rational
    arithmetic keeps VFR half-frame boundaries deterministic on every code
    path (workbench and delivery evidence share this function).
    """
    integer(tick, "program tick", 0)
    integer(clock, "time base", 1)
    integer(rate_num, "frame rate numerator", 1)
    integer(rate_den, "frame rate denominator", 1)
    # frame position x = tick * rate_num / (clock * rate_den)
    numerator = tick * rate_num
    denominator = clock * rate_den
    return (2 * numerator + denominator) // (2 * denominator)


broadcast_frame = distribution_frame
snap_distribution_frame = distribution_frame


def frame_grid_tick(frame_index, clock, rate_num=DF_RATE_NUM, rate_den=DF_RATE_DEN):
    """Exact start tick of distribution frame ``frame_index`` on the grid."""
    integer(frame_index, "distribution frame", 0)
    return frame_index * clock * rate_den // rate_num


@dataclass(frozen=True)
class BroadcastClock:
    """Bind a project clock to the episode's broadcast timecode epoch."""

    clock: int
    start: Timecode = field(default_factory=lambda: Timecode(0, 0, 0, 0))
    rate_num: int = DF_RATE_NUM
    rate_den: int = DF_RATE_DEN

    def __post_init__(self):
        integer(self.clock, "time base", 1)
        if not isinstance(self.start, Timecode):
            raise BroadcastTimecodeError("broadcast start must be a Timecode")
        integer(self.rate_num, "frame rate numerator", 1)
        integer(self.rate_den, "frame rate denominator", 1)

    @classmethod
    def create(cls, clock, start=None, *, drop_frame=True,
               rate=(DF_RATE_NUM, DF_RATE_DEN)):
        if start is None:
            origin = Timecode(0, 0, 0, 0, drop_frame)
        elif isinstance(start, Timecode):
            origin = start
        else:
            origin = parse_timecode(start, title="start timecode",
                                    drop_frame=drop_frame)
        numerator, denominator = rate
        return cls(clock, origin, numerator, denominator)

    @property
    def start_frame(self):
        return self.start.actual_frames() if self.start.drop_frame else self.start.nominal_frames()

    def frame_at_tick(self, tick):
        return distribution_frame(tick, self.clock, self.rate_num, self.rate_den)

    def label_at_frame(self, frame_index):
        return df_label(self.start_frame + frame_index) if self.start.drop_frame \
            else _non_drop_label(self.start_frame + frame_index)

    def label_at_tick(self, tick):
        return self.label_at_frame(self.frame_at_tick(tick))

    # Readable alias used by the workbench readout.
    def timecode_at_tick(self, tick):
        return self.label_at_tick(tick)

    def range_at_ticks(self, start_tick, end_tick):
        start_frame = self.frame_at_tick(start_tick)
        end_frame = self.frame_at_tick(end_tick)
        return BroadcastRange(
            start_frame=start_frame,
            end_frame=end_frame,
            start_timecode=self.label_at_frame(start_frame),
            end_timecode=self.label_at_frame(end_frame),
            frame_count=end_frame - start_frame,
        )

    def evidence(self):
        return {
            "standard": "SMPTE 29.97 drop-frame",
            "frame_rate": [self.rate_num, self.rate_den],
            "nominal_fps": NOMINAL_FPS,
            "display_fps": round(self.rate_num / self.rate_den, 3),
            "drop_frame": self.start.drop_frame,
            "start_timecode": self.start.render(),
            "start_frame": self.start_frame,
            "clock": self.clock,
        }


@dataclass(frozen=True)
class BroadcastRange:
    """A cue or marker interval snapped onto the distribution frame grid."""

    start_frame: int
    end_frame: int
    start_timecode: str
    end_timecode: str
    frame_count: int


def _non_drop_label(frame_index):
    """Format a contiguous 30 fps label (used only when DF is disabled)."""
    if type(frame_index) is not int or frame_index < 0:
        raise BroadcastTimecodeError("frame index must be a non-negative integer")
    minutes, frames = divmod(frame_index, FRAMES_PER_NOMINAL_MINUTE)
    hours, minute = divmod(minutes, 60)
    seconds, frame = divmod(frames, NOMINAL_FPS)
    return f"{hours:02d}:{minute:02d}:{seconds:02d}:{frame:02d}"


@dataclass(frozen=True)
class BroadcastSettings:
    """Per-episode broadcast configuration stored in the project JSON."""

    start: str = "00:00:00;00"

    def __post_init__(self):
        if not isinstance(self.start, str):
            raise BroadcastTimecodeError("broadcast start must be a timecode string")
        # Validate eagerly so an invalid episode start stops the package.
        parse_timecode(self.start, title="broadcast start timecode")

    @classmethod
    def from_dict(cls, data):
        if not isinstance(data, dict):
            raise BroadcastTimecodeError("broadcast settings must be an object")
        start = (data.get("start") or data.get("start_timecode")
                 or data.get("broadcast_start") or data.get("timecode")
                 or "00:00:00;00")
        return cls(start if isinstance(start, str) else str(start))


def broadcast_for_project(project, start_timecode=None):
    """Resolve the shared broadcast clock for a project and optional override.

    Precedence: an explicit publish/CLI start, then the project's stored
    broadcast settings, then the zero origin ``00:00:00;00``.  The start is
    validated here, before any delivery directory or staging area is created.
    """
    clock = project.timeline.clock
    settings = getattr(project, "broadcast", None)
    if start_timecode is not None:
        return BroadcastClock.create(clock, start_timecode)
    if isinstance(settings, dict):
        settings = BroadcastSettings.from_dict(settings)
    if settings is not None:
        return BroadcastClock.create(clock, settings.start)
    return BroadcastClock(clock)


def label_sequence(first_frame, last_frame_exclusive, start=None):
    """Yield DF labels for a contiguous run of relative distribution frames.

    The index axis is contiguous: at a skipped minute the label numbers jump
    by the two dropped names but no frame is absent, and the tenth minute
    carries continuous labels.
    """
    if type(first_frame) is not int or type(last_frame_exclusive) is not int:
        raise BroadcastTimecodeError("frame bounds must be integers")
    if last_frame_exclusive < first_frame:
        raise BroadcastTimecodeError("frame range must not be reversed")
    base = 0
    if start is not None:
        origin = parse_timecode(start, title="broadcast start timecode") \
            if isinstance(start, str) else start
        base = origin.actual_frames()
    for index in range(first_frame, last_frame_exclusive):
        yield df_label(base + index)


def broadcast_rows(project, languages, clock=None):
    """Build register rows for every cue of the requested languages."""
    spec = clock or broadcast_for_project(project)
    rows = []
    for language in languages:
        project.track(language)
        for cue in project.track_cues(language):
            start_tick = project.timeline.tick(cue.start)
            end_tick = project.timeline.tick(cue.end)
            span = spec.range_at_ticks(start_tick, end_tick)
            rows.append({
                "cut": project.version,
                "language": language,
                "cue": cue.id,
                "start_frame": cue.start,
                "end_frame": cue.end,
                "start_tick": start_tick,
                "end_tick": end_tick,
                "distribution_start_frame": span.start_frame,
                "distribution_end_frame": span.end_frame,
                "start_timecode": span.start_timecode,
                "end_timecode": span.end_timecode,
            })
    return tuple(rows)
