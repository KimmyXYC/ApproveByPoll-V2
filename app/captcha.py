"""Local CAPTCHA challenges and Telegram photo uploads."""

from io import BytesIO
from random import SystemRandom

from PIL import Image, ImageDraw, ImageFont
from telebot import types

ATTEMPTS = 3
REFRESHES = 3
EMOJI = ("🍎", "🍋", "🍇", "🍉", "🐱", "🐶", "🐼", "🐸", "🚗", "🚲", "🚀", "🚂")
RANDOM = SystemRandom()


def math_question():
    left, right = RANDOM.randint(2, 19), RANDOM.randint(2, 19)
    answer = left + right
    distractors = [
        value for value in range(max(2, answer - 6), answer + 7) if value != answer
    ]
    return f"{left} + {right}", answer, distractors


def emoji_question():
    answer = RANDOM.choice(EMOJI)
    return answer, answer, [value for value in EMOJI if value != answer]


def image_question():
    answer = RANDOM.randint(1000, 9999)
    # Vary each position across the distractors, including the first digit.
    distractors = RANDOM.sample(range(1000, 9999), 5)
    return str(answer), answer, [value + (value >= answer) for value in distractors]


GENERATORS = {
    "math": math_question,
    "emoji": emoji_question,
    "image": image_question,
}


def new_round(captcha):
    generate = GENERATORS[captcha["mode"]]
    prompt, answer, distractors = generate()
    while prompt == captcha.get("prompt"):
        prompt, answer, distractors = generate()
    answer = str(answer)
    options = [answer, *map(str, RANDOM.sample(distractors, 5))]
    RANDOM.shuffle(options)
    return dict(
        captcha,
        prompt=prompt,
        options=options,
        answer_index=options.index(answer),
        round=captcha.get("round", 0) + 1,
    )


def render_image(code):
    width, height = 320, 120
    image = Image.new("RGB", (width, height), "#f5f1e7")
    draw = ImageDraw.Draw(image)
    for _ in range(480):
        draw.point(
            (RANDOM.randrange(width), RANDOM.randrange(height)),
            fill=RANDOM.choice(("#c3bab1", "#cbcfe0", "#d0c9bd")),
        )
    for _ in range(5):
        draw.line(
            (0, RANDOM.randrange(height), width, RANDOM.randrange(height)),
            fill="#aaa7bb",
            width=2,
        )
    font = ImageFont.load_default(size=70)
    for index, digit in enumerate(code):
        glyph = Image.new("RGBA", (78, 105))
        ImageDraw.Draw(glyph).text(
            (39, 50), digit, fill="#252e48", font=font, anchor="mm"
        )
        glyph = glyph.rotate(RANDOM.randint(-23, 23), resample=Image.Resampling.BICUBIC)
        image.paste(glyph, (21 + 66 * index, RANDOM.randint(0, 15)), glyph)
    output = BytesIO()
    image.save(output, format="PNG")
    output.seek(0)
    return output


async def upload_photo(method, *, code, caption, **params):
    # Operation parameters stay JSON-serializable. Re-render the same code
    # each time Telegram needs the upload, including after process restart.
    with render_image(code) as image:
        photo = types.InputFile(image, file_name="captcha.png")
        if "message_id" in params:
            return await method(media=types.InputMediaPhoto(photo, caption), **params)
        return await method(photo=photo, caption=caption, **params)
