import base64
import io
import warnings

from PIL import Image, ImageOps


def inline_image(data: bytes) -> str:
    if len(data) > 10_000_000:
        raise ValueError("Изображение больше 10 МБ")
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        with Image.open(io.BytesIO(data)) as original:
            if original.format not in {"PNG", "JPEG", "WEBP", "GIF"}:
                raise ValueError("Unsupported image format")
            image = ImageOps.exif_transpose(original).convert("RGB")
            image.thumbnail((1600, 1600))
            output = io.BytesIO()
            image.save(output, format="JPEG", quality=90)
            return (
                "data:image/jpeg;name=manifestation.jpg;base64,"
                + base64.b64encode(output.getvalue()).decode()
            )
