"""Opt-in cloud smoke test. Only the four built-in synthetic fixtures can be sent."""

import argparse
import base64
import io
import json
import time

from PIL import Image, ImageDraw

from phase3.quality import sample
from pilot import advice_model as model
from pilot.dossier_pack import picture


def samples():
    label = Image.new("RGB", (620, 196), "white")
    draw = ImageDraw.Draw(label)
    draw.rectangle((12, 12, 607, 183), outline="black", width=4)
    draw.text((50, 55), "SIM-R00000007", fill="black", font_size=60)
    blank = Image.new("RGB", (400, 320), (5, 5, 5))

    def png(image):
        f = io.BytesIO()
        image.save(f, "PNG")
        return f.getvalue()

    return [png(label), sample(302)[0], sample(306)[0], png(blank)]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--cloud", action="store_true", help="Send one request of four synthetic images to DeepSeek"
    )
    args = parser.parse_args()
    images = [model.jpeg(picture(base64.b64encode(raw).decode())[0], [0, 0, 100, 100]) for raw in samples()]
    start = time.monotonic()
    try:
        result = (model.cloud if args.cloud else model.simulate)(images)
    except model.ProviderError as error:
        raise SystemExit(str(error)) from None
    print(
        json.dumps(
            dict(
                result,
                cloud=args.cloud,
                simulated_input=True,
                elapsed_ms=round(1000 * (time.monotonic() - start)),
                prompt=model.PROMPT,
            )
        )
    )


if __name__ == "__main__":
    main()
