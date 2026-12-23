"""Зіставлення назв кімнат з реєстрами Home Assistant."""

import re

_ROOM_FORMS = {
    "вітальня": "вітальня вітальні вітальню зал зала залі залу livingroom",
    "кухня": "кухня кухні кухню kitchen",
    "спальня": "спальня спальні спальню bedroom",
    "ванна": "ванна ванній ванної ванну bathroom vanna vannaya vannaia ванная ванной",
    "дитяча": "дитяча дитячій дитячої дитячу nursery",
    "кабінет": "кабінет кабінеті кабінету office",
    "коридор": "коридор коридорі коридору corridor",
    "гараж": "гараж гаражі гаража garage",
    "балкон": "балкон балконі балкона balcony",
    "підвал": "підвал підвалі підвалу basement",
    "тераса": "тераса терасі тераси терасу terrace",
    "передпокій": "передпокій передпокої передпокою hallway",
    "санвузол": "санвузол санвузлі санвузла санвузлу restroom",
    "комора": "комора коморі комори комору pantry",
}
_FORMS = {word: room for room, forms in _ROOM_FORMS.items() for word in forms.split()}


def _phrase(text):
    text = re.sub(r"\bliving[ -]+room\b", "livingroom", text.casefold().replace("_", " "))
    phrase = " ".join(_FORMS.get(word, word) for word in re.findall(r"[^\W_]+", text))
    return re.sub(r"\bванна (?:кімнат[аіиу]|комнат[аеыу])\b", "ванна", phrase)


def _normalize_search(value):
    return re.sub(r"[\s_-]+", "", value.casefold())


class Areas:
    def __init__(self, areas=(), devices=(), entities=()):
        self.names = {}
        self.aliases = {}
        self.by_entity = {}
        for area in areas:
            key, name = area["area_id"], area["name"]
            aliases = area.get("aliases") or []
            if not isinstance(key, str) or not key or not isinstance(aliases, list):
                raise ValueError
            self.names[key] = name
            for label in [name, *aliases]:
                if not isinstance(label, str):
                    raise ValueError
                if phrase := _phrase(label):
                    self.aliases.setdefault(phrase, set()).add(key)
        for room in _ROOM_FORMS:
            self.aliases.setdefault(room, {f"fallback:{room}"})
        # Спочатку шукаємо довші назви, щоб «Зимовий сад» не збігався ще й із «Сад».
        phrases = sorted(self.aliases, key=len, reverse=True)
        self.pattern = re.compile(r"\b(?:" + "|".join(map(re.escape, phrases)) + r")\b")
        parents = {d["id"]: d.get("area_id") for d in devices}
        for entity in entities:
            area_id = entity.get("area_id") or parents.get(entity.get("device_id"))
            if area_id in self.names:
                self.by_entity[entity["entity_id"]] = area_id

    def mentions(self, text):
        return [self.aliases[phrase] for phrase in self.pattern.findall(_phrase(text))]

    def locations(self, key, name):
        if key in self.by_entity:
            return {self.by_entity[key]}
        return set().union(*self.mentions(key.partition(".")[2]), *self.mentions(name))

    def matches(self, search, key, name):
        query = re.sub(r"^(?:у|в|на)\s+", "", search.strip().casefold())
        if rooms := self.aliases.get(_phrase(search)) or self.aliases.get(_phrase(query)):
            return bool(rooms & self.locations(key, name))
        needle = _normalize_search(query)
        return needle in _normalize_search(key) or needle in _normalize_search(name)

    def metadata(self, key):
        if key in self.by_entity:
            return {"area": self.names[self.by_entity[key]]}
        return {}
