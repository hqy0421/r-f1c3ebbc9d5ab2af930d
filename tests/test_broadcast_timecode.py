"""Acceptance tests for 29.97 drop-frame broadcast timecode.

Covers the TV-distribution requirements:
* DF labels run from a non-zero episode start while in-program relative
  ticks/frames are preserved;
* ordinary minutes skip exactly the ;00/;01 labels without removing frames
  from a caption crossing the boundary, and the tenth minute is continuous;
* VFR half-frame boundaries map to one distribution frame through the same
  mapping used by the workbench and the delivery evidence;
* an invalid episode start stops the whole package and names the problem.
"""

import contextlib
import hashlib
import io
import json
import importlib.util
from itertools import accumulate
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, mock

from cutcaption.broadcast import (
    BroadcastClock,
    BroadcastSettings,
    df_label,
    distribution_frame,
    drop_frame_timecode,
    label_sequence,
    parse_timecode,
    timecode_frame,
)
from cutcaption.cues import Cue, load_project, save_project
from cutcaption.model.project import Project, Track
from cutcaption.release.inspection import inspect_release
from cutcaption.release.package import publish
from cutcaption.timeline import Media, Shot, Timeline
from cutcaption.workspace.commands import main

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"
CLOCK = 120000
FRAME_TICKS = CLOCK * 1001 // 30000  # 4004 ticks per 29.97 distribution frame


def grid_project(frame_count=18300, *, cues=()):
    """A project whose render frames line up exactly with the 29.97 grid."""
    durations = (FRAME_TICKS,) * frame_count
    media = Media("grid", "Grid film", "#112233", (30000, 1001),
                  tuple(accumulate(durations, initial=0)))
    timeline = Timeline(CLOCK, (media,), (Shot("grid-a", "grid", 0, durations),))
    return Project(
        "Grid rehearsal", "cut-grid", timeline,
        (("guide", "Guide"),), (Track("en", "English", 20, 42, 2),),
        tuple(cues), (),
    )


def vfr_half_project():
    """A VFR cut whose first boundary sits exactly on a half distribution frame."""
    durations = (2002, 4004)  # first boundary at half of grid frame 0/1
    media = Media("vfr", "VFR film", "#223344", (3, 1),
                  (0, 2002, 6006, 10010))
    timeline = Timeline(CLOCK, (media,), (Shot("vfr-a", "vfr", 0, durations),))
    return Project(
        "Half frame", "cut-half", timeline,
        (("guide", "Guide"),), (Track("en", "English", 20, 42, 2),),
        (Cue("half", "en", "guide", 1, 2, "On the half frame"),), (),
    )


class DropFrameLabelTests(TestCase):
    def test_ordinary_minute_skips_two_labels_and_tenth_is_continuous(self):
        anchors = {
            0: "00:00:00;00",
            29: "00:00:00;29",
            1799: "00:00:59;29",
            1800: "00:01:00;02",   # the two skipped labels are ;00 and ;01
            1801: "00:01:00;03",
            16184: "00:09:00;02",
            17981: "00:09:59;29",
            17982: "00:10:00;00",  # tenth minute: no skip, continuous labels
            17983: "00:10:00;01",
            19781: "00:10:59;29",
            19782: "00:11:00;02",  # the next ordinary minute skips again
            107892: "01:00:00;00",  # hour boundary is a decadal minute
        }
        for index, wanted in anchors.items():
            self.assertEqual(df_label(index), wanted, f"frame {index}")

    def test_labels_are_unique_and_round_trip_over_three_hours(self):
        labels = [df_label(n) for n in range(108000)]
        self.assertEqual(len(set(labels)), len(labels))
        for index in range(0, 108000, 13):
            self.assertEqual(timecode_frame(df_label(index)), index)

    def test_contiguous_frame_axis_has_no_holes_across_drops(self):
        around_first_drop = tuple(label_sequence(1798, 1802))
        self.assertEqual(around_first_drop, (
            "00:00:59;28", "00:00:59;29", "00:01:00;02", "00:01:00;03"))
        around_tenth = tuple(label_sequence(17980, 17985))
        self.assertEqual(around_tenth, (
            "00:09:59;28", "00:09:59;29", "00:10:00;00",
            "00:10:00;01", "00:10:00;02"))
        # Every emitted label maps back to the contiguous requested index.
        self.assertEqual([timecode_frame(label) for label in around_first_drop],
                         list(range(1798, 1802)))

    def test_nonzero_start_runs_from_episode_origin_with_relative_time_kept(self):
        self.assertEqual(drop_frame_timecode(0, "01:00:00;00"), "01:00:00;00")
        self.assertEqual(drop_frame_timecode(1799, "01:00:00;00"), "01:00:59;29")
        self.assertEqual(drop_frame_timecode(1800, "01:00:00;00"), "01:01:00;02")
        # A start inside the first minute still crosses the ordinary drop correctly.
        self.assertEqual(drop_frame_timecode(29, "00:00:59;00"), "00:00:59;29")
        self.assertEqual(drop_frame_timecode(30, "00:00:59;00"), "00:01:00;02")
        # Relative frame spacing is preserved: offset labels differ by exactly n.
        origin = timecode_frame("01:00:00;00")
        for n in (0, 1, 30, 1799, 1800, 17982):
            self.assertEqual(timecode_frame(drop_frame_timecode(n, "01:00:00;00")),
                             origin + n)

    def test_parse_accepts_colon_form_and_rejects_invalid_starts(self):
        self.assertEqual(str(parse_timecode("01:00:00:00")), "01:00:00;00")
        for bad in ("midnight", "1:2:3", "00:00:00.583", "00:01:00;00",
                    "00:23:00;01", "00:00:60;00", "00:00:00;30", "99:99:99;99"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    parse_timecode(bad)
        # Decadal boundaries are legal even with ;00/;01.
        self.assertEqual(str(parse_timecode("00:10:00;00")), "00:10:00;00")
        self.assertEqual(str(parse_timecode("01:00:00;01")), "01:00:00;01")


class HalfFrameMappingTests(TestCase):
    def test_exact_half_frame_ties_up_and_grid_lines_are_stable(self):
        self.assertEqual(distribution_frame(0, CLOCK), 0)
        self.assertEqual(distribution_frame(FRAME_TICKS, CLOCK), 1)
        self.assertEqual(distribution_frame(2002, CLOCK), 1)   # exact half -> next frame
        self.assertEqual(distribution_frame(2001, CLOCK), 0)   # just before half
        self.assertEqual(distribution_frame(7_205_198, CLOCK), 1800)  # half near first drop

    def test_workbench_and_evidence_use_one_mapping(self):
        project = vfr_half_project()
        spec = BroadcastClock.create(CLOCK)
        tick = project.timeline.tick(1)
        self.assertEqual(tick, 2002)
        shared = spec.label_at_tick(tick)
        self.assertEqual(shared, "00:00:00;01")
        with TemporaryDirectory() as directory:
            package = Path(directory) / "release"
            evidence = publish(project, package, ("en",))
            audit = json.loads((package / "review.json").read_text("utf-8"))
        cue_evidence = next(c for c in audit["tracks"]["en"]["cues"] if c["id"] == "half")
        self.assertEqual(cue_evidence["timecode"][0], shared)
        self.assertEqual(cue_evidence["distribution_frames"][0], 1)
        self.assertEqual(audit["broadcast"]["start_timecode"], "00:00:00;00")
        self.assertEqual(audit["broadcast"]["frame_rate"], [30000, 1001])


class DeliveryIntegrationTests(TestCase):
    def setUp(self):
        self.project = load_project(EXAMPLES / "pilot.json")

    def test_caption_crossing_drop_keeps_all_frames_and_tenth_minute_is_continuous(self):
        project = grid_project(cues=(
            Cue("cross-drop", "en", "guide", 1790, 1810, "Across the ordinary minute"),
            Cue("tenth-minute", "en", "guide", 17978, 17986, "Across the tenth minute"),
        ))
        with TemporaryDirectory() as directory:
            package = Path(directory) / "tv-release"
            evidence = publish(project, package, ("en",),
                              start_timecode="01:00:00;00")
            audit = json.loads((package / "review.json").read_text("utf-8"))
            self.assertEqual(audit["broadcast"]["start_timecode"], "01:00:00;00")
            cues = {cue["id"]: cue for cue in audit["tracks"]["en"]["cues"]}

            cross = cues["cross-drop"]
            self.assertEqual(cross["distribution_frames"], [1790, 1810])
            self.assertEqual(cross["distribution_frame_count"], 20)
            self.assertEqual(cross["timecode"], [
                drop_frame_timecode(1790, "01:00:00;00"),
                drop_frame_timecode(1810, "01:00:00;00"),
            ])
            # The crossing range really contains the skipped-label jump and the
            # evidence labels match the canonical contiguous frame axis.
            self.assertEqual(cross["timecode"][0], "01:00:59;20")
            self.assertEqual(cross["timecode"][1], "01:01:00;12")

            tenth = cues["tenth-minute"]
            self.assertEqual(tenth["distribution_frames"], [17978, 17986])
            self.assertEqual(tenth["distribution_frame_count"], 8)
            self.assertEqual(tenth["timecode"][0], "01:09:59;26")
            self.assertEqual(tenth["timecode"][1], "01:10:00;04")

            # The released WebVTT remains millisecond WebVTT with real timings.
            vtt = (package / "en.vtt").read_bytes()
            self.assertTrue(vtt.startswith(b"WEBVTT"))
            self.assertIn(b"--> ", vtt)
            # Verification against the evidence still passes.
            check = inspect_release(package)
            self.assertTrue(check.valid, [row.result for row in check.tracks])
            self.assertEqual(evidence["tracks"]["en"]["cues"][0]["id"], "cross-drop")

    def test_invalid_start_aborts_whole_package_without_files(self):
        with TemporaryDirectory() as directory:
            parent = Path(directory)
            target = parent / "cannot-release"
            for bad in ("not-a-timecode", "00:01:00;00", "00:23:00;00"):
                with self.subTest(bad=bad):
                    with self.assertRaisesRegex(ValueError, "start timecode"):
                        publish(self.project, target, ("en",), start_timecode=bad)
                    self.assertFalse(target.exists())
                    self.assertEqual(list(parent.iterdir()), [])
            # The start alias spellings are validated too.
            with self.assertRaises(ValueError):
                publish(self.project, parent / "again", ("en",), start="garbage")
            self.assertEqual(list(parent.iterdir()), [])

    def test_cli_invalid_start_returns_2_and_reports_problem(self):
        with TemporaryDirectory() as directory:
            target = Path(directory) / "cli-release"
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                rc = main(["publish", str(EXAMPLES / "pilot.json"), str(target),
                           "--start", "99:99:99;99"])
            self.assertEqual(rc, 2)
            self.assertIn("start timecode", stderr.getvalue())
            self.assertIn("99:99:99;99", stderr.getvalue())
            self.assertFalse(target.exists())

    def test_cli_timecode_register_and_publish_verify_with_start(self):
        with TemporaryDirectory() as directory:
            directory = Path(directory)
            csv_out = directory / "tc.csv"
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                rc = main(["timecode", str(EXAMPLES / "pilot.json"), "--language", "en",
                           "--start", "01:00:00;00", "--out", str(csv_out)])
            self.assertEqual(rc, 0)
            csv_text = csv_out.read_text("utf-8-sig")
            self.assertIn("start_timecode", csv_text)
            self.assertIn("01:00:00;00", csv_text)
            self.assertIn("01:00:04;15", csv_text)  # turn marker tick / street sign region

            package = directory / "pkg"
            self.assertEqual(main(["publish", str(EXAMPLES / "pilot.json"), str(package),
                                   "--language", "en", "--start-timecode", "00:10:00;00"]), 0)
            verify_csv = directory / "verify.csv"
            self.assertEqual(main(["verify", str(package), "--out", str(verify_csv)]), 0)
            self.assertIn("en,en.vtt,valid", verify_csv.read_text("utf-8-sig"))
            audit = json.loads((package / "review.json").read_text("utf-8"))
            self.assertEqual(audit["broadcast"]["start_timecode"], "00:10:00;00")
            self.assertEqual(audit["broadcast"]["start_frame"], 17982)

    def test_project_broadcast_start_round_trips_and_invalid_file_fails_load(self):
        project = replace_broadcast(self.project, "01:00:00;00")
        with TemporaryDirectory() as directory:
            path = Path(directory) / "project.json"
            save_project(project, path)
            reopened = load_project(path)
            self.assertEqual(reopened, project)
            self.assertEqual(reopened.broadcast, BroadcastSettings("01:00:00;00"))

            bad = Path(directory) / "bad.json"
            data = json.loads(path.read_text("utf-8"))
            data["broadcast"] = {"start": "00:01:00;00"}
            bad.write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "start timecode"):
                load_project(bad)

    def test_publish_uses_project_stored_start_without_argument(self):
        project = replace_broadcast(self.project, "01:00:00;00")
        with TemporaryDirectory() as directory:
            package = Path(directory) / "pkg"
            publish(project, package, ("en",))
            audit = json.loads((package / "review.json").read_text("utf-8"))
            self.assertEqual(audit["broadcast"]["start_timecode"], "01:00:00;00")
            welcome = next(c for c in audit["tracks"]["en"]["cues"] if c["id"] == "en-welcome")
            self.assertEqual(welcome["timecode"][0], "01:00:00;00")
            turn = next(m for m in audit["markers"] if m["id"] == "turn")
            self.assertEqual(turn["timecode"], "01:00:04;15")


def replace_broadcast(project, start):
    from dataclasses import replace
    return replace(project, broadcast=BroadcastSettings(start))


class WorkbenchTimecodeConsistencyTests(TestCase):
    def setUp(self):
        if importlib.util.find_spec("tkinter") is None:
            self.skipTest("Tkinter not installed")
        try:
            import tkinter as tk
        except ImportError as error:
            self.skipTest(f"Tkinter unavailable: {error}")
        try:
            self.root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(f"Tk display unavailable: {error}")
        self.addCleanup(self.root.destroy)
        self.root.withdraw()

    def test_workbench_clock_matches_delivery_evidence_at_half_frame(self):
        from cutcaption.desktop import Workbench

        project = vfr_half_project()
        workbench = Workbench(self.root, project)
        self.root.update()
        workbench.seek(1)
        self.root.update()
        self.assertEqual(workbench.broadcast_timecode(), "00:00:00;01")
        self.assertIn("00:00:00;01", workbench.clock_label.cget("text"))
        with TemporaryDirectory() as directory:
            package = Path(directory) / "release"
            publish(project, package, ("en",))
            audit = json.loads((package / "review.json").read_text("utf-8"))
        cue = next(c for c in audit["tracks"]["en"]["cues"] if c["id"] == "half")
        self.assertEqual(cue["timecode"][0], workbench.broadcast_timecode())


if __name__ == "__main__":
    import unittest

    unittest.main()
