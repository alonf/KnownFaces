import numpy as np
from PIL import Image

from knownfaces.person_detection import anchors, decode, regional_faces
from knownfaces.vision import Face


def test_decode_clips_edges_discards_padding_and_other_classes_and_keeps_group():
    grid, strides = anchors()
    rows = np.zeros((len(grid), 85), np.float32)

    def candidate(index, box, category=0):
        x, y, w, h = box
        rows[index, :2] = (
            np.array([x + w / 2, y + h / 2]) / strides[index] - grid[index]
        )
        rows[index, 2:4] = np.log(np.array([w, h]) / strides[index])
        rows[index, 4] = 0.95
        rows[index, 5] = 0.7
        rows[index, 5 + category] = 0.9

    candidate(0, (-8, 8, 32, 64))
    candidate(1, (-8, 8, 32, 64))
    candidate(2, (600, 64, 64, 128))
    candidate(3, (150, 364, 32, 64))
    candidate(4, (200, 20, 32, 64), category=7)
    assert decode(rows, 1280, 720, 0.5, 0.5) == [[0, 16, 48, 128], [1200, 128, 80, 256]]


def test_only_new_face_inside_target_is_added_in_original_coordinates():
    frame = Image.new("RGB", (1200, 800))
    face = Face([30, 48, 22, 24], 0.96, np.ones(2), b"test")
    existing = Face([150, 150, 32, 32], 0.96, np.ones(2), b"existing")
    targets = [[110, 120, 90, 220], [400, 80, 120, 240]]
    calls = []

    def inspect(data):
        calls.append(len(data))
        outside = Face([0, 0, 4, 4], 0.99, np.ones(2), b"outside")
        return "image/jpeg", [outside, face, face]

    result = regional_faces(frame, targets, [existing], inspect)
    assert len(calls) == 1
    assert result[0] is existing
    assert [f.box for f in result[1:]] == [[415, 98, 22, 24]]
    assert result[1].vector is face.vector and face.box == [30, 48, 22, 24]


def test_marked_empty_regions_do_not_invent_matches_or_exceed_budget():
    frame = Image.new("RGB", (1600, 900))
    boxes = [[200 * i, 200, 96, 200] for i in range(7)]
    calls = []

    def inspect(data):
        calls.append(len(data))
        return "image/jpeg", []

    assert regional_faces(frame, [boxes[0], *boxes], [], inspect) == []
    assert len(calls) == 4
    assert regional_faces(frame.resize((640, 360)), boxes, [], inspect) == []
    assert len(calls) == 4


def test_face_inside_a_manual_person_keeps_the_target_only_when_unambiguous():
    from knownfaces.photo_store import observation, reconcile_manual

    manual = observation([38, 20, 100, 180], "manual")
    face = observation([70, 30, 22, 22], "face")
    face["faceId"] = "detected"
    regions = {"detected": face["box"]}
    merged = reconcile_manual([manual.copy()], [face], regions)
    assert len(merged) == 1
    assert merged[0]["personObservationId"] == manual["personObservationId"]
    assert merged[0]["faceId"] == "detected"
    neighbor = observation([55, 20, 120, 190], "manual")
    ambiguous = reconcile_manual([manual, neighbor], [face], regions)
    assert len(ambiguous) == 3
    assert not manual["faceId"] and not neighbor["faceId"]
