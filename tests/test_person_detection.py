import numpy as np
import pytest
from PIL import Image

from knownfaces.person_detection import (
    anchors,
    decode,
    regional_faces,
    within_people,
)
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


def test_overlapping_search_windows_keep_faces_only_inside_the_second_target():
    frame = Image.new("RGB", (1200, 800))
    targets = [[400, 200, 80, 160], [410, 200, 80, 160]]
    # Both padded crops see the face centered at x=480 in original pixels.
    positions = iter([82, 72])

    def inspect(_):
        return "image/jpeg", [
            Face([next(positions), 50, 16, 20], 0.96, np.ones(2), b"face")
        ]

    faces = regional_faces(frame, targets, [], inspect)
    assert [f.box for f in faces] == [[472, 230, 16, 20]]


def test_marked_empty_regions_do_not_invent_matches_or_exceed_budget():
    frame = Image.new("RGB", (1600, 900))
    boxes = [[200 * i, 200, 96, 200] for i in range(7)]
    calls = []

    def inspect(data):
        calls.append(len(data))
        return "image/jpeg", []

    assert regional_faces(frame, [boxes[0], *boxes], [], inspect) == []
    assert len(calls) == 4
    # A small still is searched as well. Its regions are enlarged by the caller.
    assert regional_faces(frame.resize((640, 360)), boxes, [], inspect) == []
    assert len(calls) == 8


@pytest.mark.parametrize(
    "prior",
    [
        Face([416, 100, 15, 15], 0.99, np.ones(2), b"tiny"),
        Face([412, 96, 24, 24], 0.99, np.zeros(2), b"zero"),
        Face([412, 96, 24, 24], 0.99, np.array([np.nan, 1]), b"invalid"),
        Face([412, 96, 24, 24], 0.99, np.ones(2), b""),
    ],
)
def test_regional_retry_replaces_only_the_unusable_face(prior):
    frame = Image.new("RGB", (1200, 800))
    target = [400, 80, 120, 240]
    neighbor = Face([580, 110, 22, 24], 0.96, np.ones(2), b"neighbor")
    recovered = Face([26, 44, 28, 28], 0.90, np.ones(2), b"recovered")
    result = regional_faces(
        frame, [target], [prior, neighbor], lambda _: ("image/jpeg", [recovered])
    )
    assert [f.crop for f in result] == [b"recovered", b"neighbor"]
    assert result[0].box == [411, 94, 28, 28]
    assert result[1] is neighbor
    assert regional_faces(frame, [target], [prior], lambda _: ("image/jpeg", [])) == [
        prior
    ]


def test_regional_retry_replaces_an_unclear_face_only_with_a_clear_one():
    frame = Image.new("RGB", (1200, 800))
    target = [400, 80, 120, 240]
    weak = Face([412, 96, 30, 30], 0.65, np.ones(2), b"weak")
    recovered = Face([26, 44, 28, 28], 0.90, np.ones(2), b"recovered")
    (found,) = regional_faces(
        frame, [target], [weak], lambda _: ("image/jpeg", [recovered])
    )
    assert found.crop == b"recovered" and found.box == [411, 94, 28, 28]
    # A retry that is no clearer leaves the first detection as it was.
    again = Face([26, 44, 28, 28], 0.66, np.ones(2), b"again")
    for retry in ([again], []):
        assert regional_faces(
            frame, [target], [weak], lambda _: ("image/jpeg", retry)
        ) == [weak]
    # A person who already has a clear face is not searched again.
    calls = []
    clear = Face([412, 96, 30, 30], 0.9, np.ones(2), b"clear")
    assert regional_faces(frame, [target], [clear], calls.append) == [clear]
    assert not calls


def test_weak_face_counts_only_inside_a_person_region():
    strong = Face([900, 50, 30, 30], 0.9, np.ones(2), b"strong")
    inside = Face([120, 130, 30, 30], 0.62, np.ones(2), b"inside")
    stray = Face([600, 400, 30, 30], 0.75, np.ones(2), b"stray")
    person = [100, 120, 90, 220]
    assert within_people([strong, inside, stray], [person], 0.82) == [strong, inside]
    assert within_people([inside, stray], [], 0.82) == []


@pytest.mark.parametrize(
    "box,score,clear",
    [
        ([0, 0, 24, 30], 0.7, True),
        ([0, 0, 23, 30], 0.99, False),
        ([0, 0, 40, 40], 0.69, False),
    ],
)
def test_only_a_large_confident_face_is_clear(box, score, clear):
    face = Face(box, score, np.ones(2), b"crop")
    assert face.usable and face.clear is clear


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
