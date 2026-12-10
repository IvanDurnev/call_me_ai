"""Voices and roles supported by Speech Realtime Max TTS Live."""

DEFAULT_VOICE = "denis"
VOICES = {
    "denis": ("Денис", ("neutral", "casual", "formal", "sales")),
    "vasily": ("Василий", ("support", "sales")),
    "sergey": ("Сергей", ("support", "sales")),
    "sofia": ("Софья", ("support", "casual")),
    "vera": ("Вера", ("support", "casual")),
    "irina": ("Ирина", ("neutral", "formal", "support", "narrator", "sales")),
}


def voice_options():
    return [
        {"value": voice, "label": name, "roles": roles}
        for voice, (name, roles) in VOICES.items()
    ]
