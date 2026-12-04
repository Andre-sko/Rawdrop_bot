"""Reading parcel labels from photos (OCR with Tesseract)."""

import io
import re

from PIL import Image, ImageOps

from sources import STREET_WORDS

try:
    import pytesseract
except ImportError:  # the bot keeps working without OCR
    pytesseract = None

RE_POSTCODE = re.compile(r"^(?:CH[- ]?)?(\d{4})\s+([A-Za-zÀ-ÿ][\wÀ-ÿ\-\.' /]*)$")
RE_PHONE = re.compile(r"(\+41[\s\d]{9,13}|\b0\d{2}[\s/]?\d{3}[\s]?\d{2}[\s]?\d{2}\b)")
# "Recipient" headings as printed on labels (DE/FR/IT/EN)
RE_RECIPIENT = re.compile(
    r"(empf[äa]nger|lieferadresse|destinataire|livrer\s+[àa]|adresse\s+de\s+livraison|"
    r"destinatario|recipient|ship\s+to|deliver\s+to)",
    re.IGNORECASE,
)
RE_NOISE = re.compile(r"(tracking|sendung|colis|paket|gewicht|poids|weight|kg\b|www\.|@|\d{10,})", re.I)


def ocr_available() -> bool:
    if not pytesseract:
        return False
    try:
        pytesseract.get_tesseract_version()
        return True
    except Exception:
        return False


def _languages() -> str:
    try:
        have = set(pytesseract.get_languages(config=""))
    except Exception:
        have = set()
    chosen = [l for l in ("fra", "deu", "ita") if l in have]
    return "+".join(chosen) or "eng"


def read_image(data: bytes) -> str:
    img = Image.open(io.BytesIO(data))
    img = ImageOps.exif_transpose(img).convert("L")
    if max(img.size) < 1800:
        f = 1800 / max(img.size)
        img = img.resize((int(img.width * f), int(img.height * f)))
    img = ImageOps.autocontrast(img)
    lang = _languages()
    text = pytesseract.image_to_string(img, lang=lang, config="--psm 6")
    if not RE_POSTCODE.search("\n".join(l.strip() for l in text.splitlines())):
        text = pytesseract.image_to_string(img, lang=lang, config="--psm 4") or text
    return text


def _clean(line: str) -> str:
    line = re.sub(r"[|_~©®™•·«»“”\"]", " ", line)
    return re.sub(r"\s+", " ", line).strip(" ,;:-")


def _looks_like_street(l: str) -> bool:
    return bool(STREET_WORDS.search(l)) or bool(re.search(r"[A-Za-zÀ-ÿ]{3,}.*\s\d{1,4}[a-zA-Z]?$", l))


def parse(text: str) -> dict | None:
    """Extracts name, street, postcode and phone from a label's text."""
    lines = [l for l in (_clean(x) for x in text.splitlines()) if len(l) >= 2]
    if not lines:
        return None

    postcode_idx = [i for i, l in enumerate(lines) if RE_POSTCODE.match(l)]
    if not postcode_idx:
        return None

    recipient_idx = next((i for i, l in enumerate(lines) if RE_RECIPIENT.search(l)), None)
    if recipient_idx is not None:
        after = [i for i in postcode_idx if i > recipient_idx]
        i = after[0] if after else postcode_idx[-1]
        start = recipient_idx + 1
    else:
        i = postcode_idx[-1]  # the recipient is usually the last block
        start = 0

    m = RE_POSTCODE.match(lines[i])
    postcode, locality = m.group(1), m.group(2).strip()

    above = [l for l in lines[start:i] if not RE_NOISE.search(l) and not RE_RECIPIENT.search(l)]
    street, name = "", ""
    if above:
        if _looks_like_street(above[-1]):
            street = above[-1]
            if len(above) >= 2:
                name = above[-2]
        else:
            name = above[-1]

    phone = RE_PHONE.search("\n".join(lines[start:]))
    return {
        "name": name,
        "street": street,
        "postcode": postcode,
        "locality": locality,
        "phone": re.sub(r"\s+", " ", phone.group(1)).strip() if phone else "",
    }
