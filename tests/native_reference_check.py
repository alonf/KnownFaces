"""Offline release check with two original illustrations of a fictional subject and the shipped models."""

from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4
from PIL import Image, ImageDraw
from knownfaces.photo_store import PhotoStore, owner_id
from knownfaces.remote_policy import RemotePolicy
from knownfaces.store import timestamp
from knownfaces.vision import Vision


def portrait(take):
    im = Image.new("RGB", (400, 440), ("#90a9b5" if not take else "#a5ad96"))
    d = ImageDraw.Draw(im)
    dx = 5 * take
    d.ellipse((64, 336, 342, 558), fill=("#275376" if not take else "#754d52"))
    d.rounded_rectangle((165, 274, 236, 380), radius=23, fill="#c48b67")
    d.ellipse((95, 157, 131, 230), fill="#cd9271")
    d.ellipse((268, 157, 302, 230), fill="#c98c68")
    d.ellipse((106, 56, 288, 321), fill="#a36c51")
    for i in range(49):
        col = (int(198 + i * 0.63), int(146 + i * 0.67), int(111 + i * 0.57))
        d.ellipse(
            (108 + i * 0.52, 57 + i * 0.5, 285 - i * 0.68, 318 - i * 0.53), fill=col
        )
    d.pieslice((102, 39, 287, 194), 180, 353, fill="#43312e")
    d.polygon(
        [(108, 115), (117, 88), (255, 73), (218, 111), (147, 105), (119, 148)],
        fill="#493531",
    )
    for x in [155 + dx, 238 + dx]:
        d.arc((x - 21, 133, x + 22, 155), 185, 347, fill="#573d32", width=6)
        y = 165 + take * (1 if x > 180 else -1)
        d.ellipse((x - 18, y - 9, x + 18, y + 8), fill="#674d44")
        d.ellipse((x - 17, y - 7, x + 17, y + 7), fill="#e5d9bd")
        d.ellipse((x - 8, y - 7, x + 7, y + 7), fill="#64715c")
        d.ellipse((x - 4, y - 5, x + 4, y + 5), fill="#2c2826")
        d.ellipse((x - 3, y - 4, x, y - 1), fill="#fff9eb")
    d.line([(198 + dx, 172), (190 + dx, 214), (194 + dx, 220)], fill="#bd8c71", width=3)
    d.arc((185 + dx, 208, 213 + dx, 224), 22, 158, fill="#9c6d56", width=3)
    y = 254 + 3 * take
    d.polygon(
        [
            (170, y - 2),
            (190, y - 6),
            (198, y - 4),
            (206, y - 6),
            (228, y - 3),
            (210, y + 6),
            (196, y + 8),
            (181, y + 5),
        ],
        fill="#ad705e",
    )
    d.line(
        [(170, y - 2), (184, y), (198, y + 1), (214, y), (228, y - 3)],
        fill="#6c473e",
        width=2,
    )
    if take:
        im = im.rotate(3, Image.Resampling.BICUBIC, fillcolor="#a5ad96")
    out = BytesIO()
    im.save(out, "JPEG", quality=93)
    return out.getvalue()


def main():
    policy = RemotePolicy.model_validate(
        dict(
            tenant_id=uuid4(),
            api_id=uuid4(),
            connector_id=uuid4(),
            authorized_user_oid=uuid4(),
            resource="https://fixture.invalid/mcp",
            photo_review={
                "app_origin": "https://review.invalid",
                "permissions": ["enroll", "label"],
            },
        )
    )
    actor = owner_id(policy)
    with TemporaryDirectory() as directory:
        store = PhotoStore(Path(directory) / "synthetic.db", Vision(), policy)
        original, other = portrait(0), portrait(1)
        assert original != other
        source = store.save(actor, "fixture", "first", original, timestamp())
        probe = store.save(actor, "fixture", "second", other, timestamp())
        sid = source["snapshotId"]

        def analyze():
            return store.analyze(actor, probe["snapshotId"])["faces"][0]

        (face,) = store.analyze(actor, sid)["faces"]
        target = face["personObservationId"] or face["faceId"]
        tagged = store.change(
            actor,
            sid,
            source["imageRevision"],
            target,
            None,
            face["revision"],
            "Drawn visitor",
            True,
        )
        selected = tagged["faces"][0]
        assert selected["reference"] is None and analyze()["modelResult"] == "no_match"
        enrolled = store.reference(
            actor,
            {"knownfaces.enroll"},
            sid,
            source["imageRevision"],
            face["faceId"],
            selected["revision"],
            "add",
            True,
            consent=True,
        )
        reference = enrolled["faces"][0]
        hit = analyze()["modelMatch"]
        assert hit["personId"] == reference["reference"]["personId"]
        # A different wide shot contains a small portrait at a previously marked
        # position. The downsampled full-frame search misses it. Only current
        # pixels can match, and only the enlarged region search finds them.
        wide = Image.new("RGB", (3840, 2160), "#5a667a")
        out = BytesIO()
        wide.save(out, "JPEG", quality=92)
        blank = out.getvalue()
        earlier = store.save(actor, "fixed-camera", "marked", blank, timestamp())
        store.change(
            actor,
            earlier["snapshotId"],
            earlier["imageRevision"],
            None,
            [1720, 800, 60, 66],
            0,
            "Marked position",
            True,
        )
        for event in range(12):
            store.save(actor, "fixed-camera", f"unmarked-{event}", blank, timestamp())
        wide.paste(Image.open(BytesIO(other)).resize((60, 66)), (1720, 800))
        out = BytesIO()
        wide.save(out, "JPEG", quality=92)
        distant = out.getvalue()
        assert not store.vision.inspect(distant)[1]
        scene = store.save(actor, "fixed-camera", "wide", distant, timestamp())
        (small_face,) = store.analyze(actor, scene["snapshotId"])["faces"]
        assert (
            small_face["modelMatch"]["personId"] == reference["reference"]["personId"]
        )
        assert small_face["ownerLabel"] is None
        removed = store.reference(
            actor,
            {"knownfaces.enroll"},
            sid,
            source["imageRevision"],
            face["faceId"],
            reference["revision"],
            "remove",
            True,
        )
        assert (
            removed["faces"][0]["ownerLabel"] == "Drawn visitor"
            and analyze()["modelResult"] == "no_match"
        )
        with store.connection() as db:
            assert {
                bytes(r[0]) for r in db.execute("SELECT original FROM ring_photos")
            } == {original, other, blank, distant}
            assert db.execute("SELECT count(*) FROM samples").fetchone()[0] == 0
        print(
            f"Distinct synthetic portraits: no match, matched at {hit['similarity']:.3f}, no match after removal."
        )


if __name__ == "__main__":
    main()
