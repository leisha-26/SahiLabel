"""
Text to speech.

Amazon Polly speaks Hindi and Indian English. For every other language the phone's own voice is used
(browser speech synthesis: free, works offline, depends on the voices installed on the phone).
"""
POLLY = {"en": ("Aditi", "en-IN"), "hi": ("Aditi", "hi-IN")}
MAX_CHARS = 1200


def polly_supported(code):
    return code in POLLY


def synthesize(text, code, polly_client, engine="standard"):
    """Returns MP3 bytes, or None if Polly has no voice for this language."""
    if code not in POLLY:
        return None
    voice, lang_code = POLLY[code]
    r = polly_client.synthesize_speech(Text=(text or "")[:MAX_CHARS], OutputFormat="mp3",
                                       VoiceId=voice, LanguageCode=lang_code, Engine=engine)
    return r["AudioStream"].read()
