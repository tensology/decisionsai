"""Remove enclosed white backing before the avatar is scaled for display."""

from pathlib import Path

from PySide6.QtGui import QImage


# Reviewed motion envelopes in 512px coordinates, including the travel of
# fingers and loose strands. Never apply a global white key to a character.
_GAPS = {
    "eric": {
        "*": ((154, 8, 344, 94), (154, 94, 204, 142), (304, 94, 342, 134)),
        "hands-free-listening": ((163, 134, 221, 221),),
        "ptt-active": ((163, 134, 221, 221),),
    },
    "anime-heroine": {
        # Between outer strands and between the bob and the collar.
        "*": ((130, 25, 210, 134), (321, 75, 363, 141), (194, 182, 232, 219)),
        "running-action": ((205, 198, 240, 231),),
        "hands-free-listening": ((136, 118, 164, 159), (169, 179, 205, 226), (153, 232, 179, 257)),
        "file-drop-success": ((132, 348, 166, 401), (347, 348, 383, 401)),
        "drop": ((132, 348, 166, 401), (347, 348, 383, 401)),
    },
    "kung-fu-fighter": {
        "hands-free-listening": ((155, 168, 222, 249),),
        "ptt-active": ((172, 169, 222, 236),),
    },
    "layla": {"ptt-active": ((148, 212, 201, 271),)},
    "ninja": {
        "snippet-copied": ((94, 230, 126, 250),),
        "talking": ((62, 284, 98, 314), (414, 298, 450, 326)),
    },
    "potato": {
        "hands-free-listening": ((155, 175, 183, 210),),
        "ptt-active": ((140, 166, 182, 225),),
    },
    "superhero": {
        "hands-free-listening": ((160, 130, 177, 144), (162, 158, 229, 253)),
        "ptt-active": ((166, 159, 229, 255),),
        "snippet-copied": ((101, 219, 131, 236),),
        "ticket-dictation": ((333, 344, 388, 414),),
    },
    "tarzan": {
        "hands-free-listening": ((162, 215, 200, 267),),
        "ptt-active": ((158, 214, 202, 278),),
        "snippet-copied": ((132, 213, 199, 298),),
        "thinking": ((294, 222, 332, 257),),
        "running-action": ((315, 208, 338, 232),),
        "file-drop-success": ((294, 232, 314, 264),),
        "drop": ((294, 232, 314, 264),),
    },
}


def clear_avatar_matte(image: QImage, path: str) -> QImage:
    asset = Path(path)
    if asset.parent.parent.name != "avatars" or image.isNull():
        return image
    skin = asset.parent.name
    poses = _GAPS.get(skin, {})
    regions = poses.get("*", ()) + poses.get(asset.stem, ())
    if not regions:
        return image

    import numpy as np

    img = image.convertToFormat(QImage.Format.Format_ARGB32)
    w, h = img.width(), img.height()
    pixels = np.frombuffer(img.bits(), np.uint8).reshape(h, w, 4)
    for left, top, right, bottom in regions:
        patch = pixels[top * h // 512 : bottom * h // 512, left * w // 512 : right * w // 512]
        b, g, r, alpha = patch.transpose(2, 0, 1)
        low = np.minimum(np.minimum(b, g), r).astype(np.int16)
        chroma = np.maximum(np.maximum(b, g), r) - low
        if skin == "eric":
            opacity = np.where((chroma < 46) | (low >= 175), (175 - low) * 3, 255)
        else:
            # Follow the actual gap as it moves. Feather only two pixels
            # around a white core, so passing fur and cream sleeves stay solid.
            # The narrow tip between Tarzan's paw and ear is compressed grey.
            threshold = 194 if (skin, asset.stem) == ("tarzan", "hands-free-listening") else 218
            core = (low >= threshold) & (chroma <= 32)
            if not core.any():
                continue
            near = core
            for _ in range(2):
                padded = np.pad(near, 1)
                horizontal = padded[:, :-2] | padded[:, 1:-1] | padded[:, 2:]
                near = horizontal[:-2] | horizontal[1:-1] | horizontal[2:]
            white = low - np.maximum(chroma - 18, 0)
            opacity = np.where(near, (179 - white) * 2, 255).clip(0, 255)
            # Unmix the white used to antialias each line. Merely changing
            # alpha leaves a dotted pale fringe on dark desktops.
            edge = (opacity > 0) & (opacity < 255)
            if edge.any():
                rgb = patch[edge, :3].astype(np.float32)
                weight = opacity[edge, None] / 255.0
                patch[edge, :3] = np.clip(255 + (rgb - 255) / weight, 0, 255)
        np.minimum(alpha, opacity.clip(0, 255), out=alpha, casting="unsafe")
    return img
