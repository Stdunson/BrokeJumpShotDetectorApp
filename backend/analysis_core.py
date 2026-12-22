import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np
import torch
import torch.nn as nn

sys.path.insert(0, str(Path(__file__).parent.parent))
from pose_classifier import PoseClassifier
from video_processor import VideoProcessor


class PoseMLP(nn.Module):
    def __init__(self, input_dim=135, hidden_dim1=128, hidden_dim2=64, dropout=0.2, output_dim=1):
        super().__init__()
        self.net = nn.Sequential(
            nn.Linear(input_dim, hidden_dim1),
            nn.BatchNorm1d(hidden_dim1),
            nn.ReLU(),
            nn.Dropout(dropout),
            nn.Linear(hidden_dim1, hidden_dim2),
            nn.BatchNorm1d(hidden_dim2),
            nn.ReLU(),
            nn.Dropout(dropout),
            nn.Linear(hidden_dim2, output_dim)
        )

    def forward(self, x):
        return self.net(x).squeeze(-1)


def detect_pose(frame, pose_detector):
    image_rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
    results = pose_detector.detect_pose(image_rgb)

    if not results or not results.pose_landmarks:
        return None

    return results


def extract_keypoints(results):
    if not results or not results.pose_landmarks:
        return None

    keypoints = []
    for landmark in results.pose_landmarks.landmark:
        keypoints.append([landmark.x, landmark.y, landmark.z, landmark.visibility])

    return np.array(keypoints, dtype=np.float32).flatten()


def predict_shot_quality(model, device, keypoints):
    with torch.no_grad():
        input_tensor = torch.tensor(keypoints, dtype=torch.float32).to(device)
        logit = model(input_tensor.unsqueeze(0)).squeeze()
        prob = torch.sigmoid(logit).cpu().item()

    prediction = 1 if prob > 0.5 else 0
    confidence = max(prob, 1 - prob)
    return prediction, confidence


def select_best_frames_from_video(video_path, output_dir, pose_classifier):
    vp = VideoProcessor(video_path, str(output_dir), classifier=pose_classifier)
    vp.extract_frames(sample_rate=1)
    sequence = vp.find_best_sequence(max_candidates=8)

    if sequence is None:
        return None

    kind, data = sequence
    if kind == "triplet":
        candidates = [
            (data["pocket"], "shot pocket"),
            (data["set"], "set point"),
            (data["ft"], "follow through")
        ]
    elif kind == "pair":
        _, payload = data
        candidates = [
            (candidate, label.replace("_", " "))
            for label, candidate in payload.items()
            if label != "score"
        ]
    else:
        candidates = [(data["single"], "unknown")]

    frames = vp.read_frames(candidate["frame_idx"] for candidate, _ in candidates)
    return [
        (frames[candidate["frame_idx"]], phase_name, candidate["frame_idx"], candidate["conf"])
        for candidate, phase_name in candidates
        if candidate["frame_idx"] in frames
    ]


def analyze_video(video_path):
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    pose_classifier = PoseClassifier()

    try:
        default_weights_path = Path(__file__).parent.parent / "MLweights" / "broke_jump_shot_detector_weights_v5.pth"
        weights_path = Path(os.getenv("MODEL_WEIGHTS_PATH", default_weights_path))
        if not weights_path.exists():
            raise RuntimeError(f"Model weights not found at {weights_path}")

        model = PoseMLP(input_dim=135, hidden_dim1=128, hidden_dim2=64, dropout=0.2, output_dim=1).to(device)
        state_dict = torch.load(weights_path, map_location=device, weights_only=False)
        model.load_state_dict(state_dict)
        model.eval()

        with tempfile.TemporaryDirectory() as temp_dir:
            results_dir = Path(temp_dir) / "results"
            results_dir.mkdir()
            best_frames = select_best_frames_from_video(video_path, results_dir, pose_classifier)

            results = {
                "shot_pocket": {"prediction": None, "confidence": 0.0, "phase": "shot pocket"},
                "set_point": {"prediction": None, "confidence": 0.0, "phase": "set point"},
                "follow_through": {"prediction": None, "confidence": 0.0, "phase": "follow through"}
            }
            phase_mapping = {
                "shot pocket": "shot_pocket",
                "set point": "set_point",
                "follow through": "follow_through"
            }

            if best_frames:
                for i, (frame, phase_name, frame_idx, phase_confidence) in enumerate(best_frames):
                    pose_results = detect_pose(frame, pose_classifier)
                    if pose_results is None:
                        print(f"Warning: No pose detected in selected frame {i} ({phase_name})")
                        continue

                    keypoints = extract_keypoints(pose_results)
                    if keypoints is None:
                        continue

                    phase_vector = np.zeros(3, dtype=np.float32)
                    phase_idx = {"shot pocket": 0, "set point": 1, "follow through": 2}.get(phase_name, 0)
                    phase_vector[phase_idx] = 1.0
                    input_vector = np.concatenate([keypoints, phase_vector])
                    prediction, confidence = predict_shot_quality(model, device, input_vector)

                    if prediction is not None:
                        phase_key = phase_mapping.get(phase_name, "shot_pocket")
                        results[phase_key]["prediction"] = int(prediction)
                        results[phase_key]["confidence"] = float(confidence)
                        results[phase_key]["phase_name"] = phase_name
                        results[phase_key]["phase_confidence"] = float(phase_confidence)

                        frame_filename = f"{phase_key}_{frame_idx}_conf{confidence:.2f}.jpg"
                        cv2.imwrite(str(results_dir / frame_filename), frame)
                        results[phase_key]["saved_frame"] = frame_filename
            else:
                print("Warning: No best frames selected from video, defaulting all phases to broke (0)")
                for phase_key in results:
                    results[phase_key]["prediction"] = 0
                    results[phase_key]["confidence"] = 0.0

            score = 0
            broke_phases = []
            for phase_key, points, phase_label in [
                ("shot_pocket", 2, "shot pocket"),
                ("set_point", 3, "set point"),
                ("follow_through", 4, "follow through")
            ]:
                if results[phase_key]["prediction"] == 1:
                    score += points
                else:
                    broke_phases.append(phase_label)

            is_broke = score < 9
            if is_broke:
                feedback = f"Shot is BROKE. Score: {score}/9. "
                feedback += "All phases need improvement." if len(broke_phases) == 3 else f"Improve: {', '.join(broke_phases)}."
            else:
                feedback = f"Shot is BUTTER! Score: {score}/9. Good form!"

            return {
                "score": score,
                "is_broke": is_broke,
                "max_score": 9,
                "phases": results,
                "message": feedback,
                "timestamp": datetime.now().isoformat()
            }
    finally:
        pose_classifier.close()
