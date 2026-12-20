"""One transparent, untransformed clip; Astrid owns encoding and placement."""


def check():
    import PIL
    return f"hello-square 1; Pillow {PIL.__version__}"


def render(job):
    from PIL import Image, ImageDraw
    size = max(1, min(job.width, job.height) // 3)
    for frame in range(job.frame_count):
        image = Image.new("RGBA", (job.width, job.height), (0, 0, 0, 0))
        x = round((job.width - size) * frame / max(1, job.frame_count - 1))
        ImageDraw.Draw(image).rectangle((x, size, x + size - 1, 2 * size - 1),
                                       fill=job.params.get("color", "#f0d214"))
        yield image.tobytes()
