import re
import unicodedata

LOOKALIKES = str.maketrans("авсенкмортху", "abcehkmoptxy")
EN = "qwertyuiop[]asdfghjkl;'zxcvbnm,."
RU = "йцукенгшщзхъфывапролджэячсмитьбю"
SWAP = str.maketrans(EN + RU, RU + EN)
SKU = re.compile(r"(?<![а-яa-z0-9])([a-z]{1,6}(?:[-_ .]+[a-z]{1,5}){0,2})[-_ .]*(\d+)(?![а-яa-z0-9])")
SIZE = re.compile(r"(?<!\d)\d{2,5}\s*[xх×]\s*\d{2,5}(?!\d)")


def normalize(text):
    return " ".join(re.findall(r"[a-zа-я0-9]+", text.translate(LOOKALIKES)))


def keys(value):
    text = unicodedata.normalize("NFKC", value).casefold().replace("ё", "е")
    stem = normalize(text)
    text = SIZE.sub(" ", text)
    match = SKU.search(text.translate(LOOKALIKES))
    if not match:
        return stem, "", normalize(text)
    sku = normalize(match[1]).replace(" ", "") + match[2]
    title = normalize(text[: match.start()] + " " + text[match.end() :])
    return stem, sku, title
