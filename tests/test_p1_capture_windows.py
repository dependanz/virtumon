"""Portable regression tests for P1 identity, coordinate and input guards."""

from pathlib import Path
import sys
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

TOOLS = Path(__file__).resolve().parents[1] / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))
import p1_capture_windows as p1


PHYSICAL = dict(device=r"\\.\DISPLAY1", x=0, y=0, width=2560, height=1600, primary=True)
VIRTUAL = dict(device=r"\\.\DISPLAY2", x=-1080, y=-120, width=1080, height=1920, primary=False)
OWNED = dict(VIRTUAL, name="chat", id="test-uuid", status="active", backend="sudovda")


class P1CaptureWindowsTests(TestCase):
    def test_portrait_corners_account_for_negative_desktop_origin(self):
        desktop = (-1080, -120, 3640, 1920)
        width, height = p1.rectangle(VIRTUAL)[2:]
        expected = [(-1040, -80), (-41, -80), (-1040, 1759), (-41, 1759)]
        for frame, target in zip(p1.corners(width, height), expected):
            self.assertEqual(p1.desktop_point(frame, p1.rectangle(VIRTUAL)), target)
            for axis, pixel in enumerate(target):
                origin, extent = desktop[axis], desktop[axis + 2]
                value = p1.absolute_axis(pixel, origin, extent)
                self.assertTrue(0 <= value <= 65535)
                self.assertEqual(origin + value * extent // 65536, pixel)
        with self.assertRaisesRegex(p1.AcceptanceFailure, "outside"):
            p1.desktop_point((width, height), p1.rectangle(VIRTUAL))

    def test_target_selection_refuses_stale_or_overlapping_binding(self):
        targets = p1.select_targets([PHYSICAL, VIRTUAL], [OWNED], PHYSICAL["device"], "chat")
        self.assertEqual(targets[1][2], OWNED)
        with self.assertRaisesRegex(p1.AcceptanceFailure, "not active"):
            p1.select_targets([PHYSICAL, VIRTUAL], [dict(OWNED, status="stale")],
                              PHYSICAL["device"], "chat")
        with self.assertRaisesRegex(p1.AcceptanceFailure, "disagrees"):
            p1.select_targets([PHYSICAL, VIRTUAL], [dict(OWNED, x=0)],
                              PHYSICAL["device"], "chat")
        with self.assertRaisesRegex(p1.AcceptanceFailure, "distinct rectangles"):
            p1.select_targets([PHYSICAL, dict(VIRTUAL, x=0)], [dict(OWNED, x=0)],
                              PHYSICAL["device"], "chat")

    def test_click_refuses_guards_and_records_test_app_readback(self):
        desktop = (-1080, -120, 3640, 1920)
        frame = (40, 40)
        actual = (-1040, -80)
        win = Mock()
        win.desktop.return_value = desktop
        win.async_key.return_value = 0
        win.cursor.return_value = actual

        def wait(condition, *_):
            self.assertTrue(condition())

        app = SimpleNamespace(win=win, rect=p1.rectangle(VIRTUAL), tag=164767,
                              events=[], wait=wait, guard=Mock())
        app.guard.side_effect = p1.AcceptanceFailure("different window")
        with self.assertRaisesRegex(p1.AcceptanceFailure, "different window"):
            p1.click_corner(app, frame, desktop, {})
        win.inject.assert_not_called()

        app.guard.side_effect = None

        def inject(*items):
            if len(items) == 2:
                app.events.extend([(p1.LEFT_DOWN, frame), (p1.LEFT_UP, frame)])

        win.inject.side_effect = inject
        result = {}
        p1.click_corner(app, frame, desktop, result)
        self.assertEqual(result["outcome"], "pass")
        self.assertEqual(result["cursor_desktop_pixel"], actual)
        self.assertEqual(result["app_events"], [(p1.LEFT_DOWN, frame), (p1.LEFT_UP, frame)])

    def test_partial_input_retries_only_the_release(self):
        win = SimpleNamespace(send=Mock(side_effect=[1, 1]))
        down, up = p1.key_f8(0, 123), p1.key_f8(2, 123)
        with (
            patch.object(p1.C, "get_last_error", return_value=0, create=True),
            self.assertRaisesRegex(p1.AcceptanceFailure, "accepted 1/2"),
        ):
            p1.Windows.inject(win, down, up)
        self.assertEqual([call.args[0] for call in win.send.call_args_list], [2, 1])
        retried = win.send.call_args.args[1]._obj
        self.assertIs(retried, up)
