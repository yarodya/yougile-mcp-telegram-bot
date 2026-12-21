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
            image = ImageOps.exif_transpose(original).convert("RGB")
            image.thumbnail((1600, 1600))
            for size in (1600, 1200, 800, 500):
                image.thumbnail((size, size))
                output = io.BytesIO()
                image.save(output, format="JPEG", quality=75)
                if output.tell() <= 35_000:
                    return (
                        "data:image/jpeg;name=manifestation.jpg;base64,"
                        + base64.b64encode(output.getvalue()).decode()
                    )
    raise ValueError("Не удалось уменьшить изображение для YouGile")
