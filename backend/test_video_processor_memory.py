import tempfile
import unittest
from unittest.mock import patch

import numpy as np

from video_processor import VideoProcessor


class FakeCapture:
    def __init__(self, frames):
        self.frames = frames
        self.index = 0
        self.released = False

    def isOpened(self):
        return True

    def get(self, prop):
        return 30.0

    def read(self):
        if self.index >= len(self.frames):
            return False, None
        frame = self.frames[self.index]
        self.index += 1
        return True, frame

    def set(self, prop, value):
        self.index = int(value)
        return True

    def release(self):
        self.released = True


class FakeClassifier:
    def detect_pose(self, frame):
        return None

    def classify_shot_phase(self, results):
        return "Unknown", 0.0


class VideoProcessorMemoryTests(unittest.TestCase):
    def test_extract_keeps_metadata_and_reload_reads_selected_frames(self):
        source_frames = [
            np.full((4, 4, 3), index, dtype=np.uint8)
            for index in range(3)
        ]
        captures = []

        def make_capture(_):
            capture = FakeCapture(source_frames)
            captures.append(capture)
            return capture

        with tempfile.TemporaryDirectory() as output_dir:
            with patch("video_processor.cv2.VideoCapture", side_effect=make_capture):
                processor = VideoProcessor("video.mp4", output_dir, classifier=FakeClassifier())
                records = processor.extract_frames()
                selected_frames = processor.read_frames([2, 0])

        self.assertEqual(len(records), 3)
        self.assertTrue(all("frame" not in record for record in records))
        self.assertEqual(sorted(selected_frames), [0, 2])
        np.testing.assert_array_equal(selected_frames[0], source_frames[0])
        np.testing.assert_array_equal(selected_frames[2], source_frames[2])
        self.assertTrue(all(capture.released for capture in captures))


if __name__ == "__main__":
    unittest.main()
