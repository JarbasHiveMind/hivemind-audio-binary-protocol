"""Does a transcription read as a complete request? (config ``release_on_complete``)

A satellite that listens without a key (a Thalovant Mini) closes its upload after a short quiet and asks for the
words, then holds them until a longer quiet is confirmed, in case the person goes on. When the words come back
sooner than that, the wait is the cost. If the hub says the words are a complete request, the satellite may act on
them at once (``"complete": true`` in the ``recognizer_loop:transcribe.response`` data, see ``docs/release.md``).

The rule is cheap and text only, so it can run on the STT thread after the words are sent:

1. the text is not empty and has at least ``min_words`` words (``min_chars`` characters for a language written
   without spaces);
2. it ends with a sentence-final mark the recogniser put there (``. ? !`` and their full-width, Arabic and Devanagari
   forms), and not with an ellipsis, which is a voice trailing off;
3. its last word (the last particle, for zh, ja, ko) is not a word that cannot end a request in that language (an article, preposition, conjunction,
   auxiliary, possessive, question word: "what is the weather in", "quelle heure est"), and not a bare number
   ("set a timer for 5"; the unit is still to come).

4. when ``min_confidence`` is set, the transcription's confidence is at least that. The STT plugin's confidence is
   1.0 for every answer today, so this only has an effect once the STT server reports a real one (the probability
   of the sentence-final token is the signal the measurements in ``docs/release.md`` found: it halves the
   mid-question false releases at a cost of a fifth of the coverage).

The rule only ever says no more often than it needs to: a request that ends in a stop-listed word loses the saving,
it is never released early for it. A language with no list here is never released (``supported``), and so is a
language outside ``release_langs`` (by default the eleven it was measured on, ``MEASURED_LANGS``).

What the rule cannot know: "turn on the lights" is complete, and so is the first half of "turn on the lights in the
kitchen". Measured numbers are in ``docs/release.md``. An intent match (``intent_matched``, from the early skill's
probe) can only take a yes back: it never turns a no into a yes.
"""
import os
import re
from dataclasses import dataclass
from typing import Any, Dict, FrozenSet, Iterable, Mapping, Optional

#: Sentence-final marks: Latin, full-width (CJK), Arabic question mark and full stop, Devanagari danda.
TERMINAL = ".?!。？！．｡؟۔।"
#: What a recogniser may put after the final mark.
CLOSERS = "\"'”’»›)]}"
#: A voice trailing off, not an end.
ELLIPSIS = ("...", "…", "‥")
#: Languages written without spaces between words: counted in characters.
UNSPACED = frozenset({"zh", "ja", "th"})
#: Languages whose particles are written onto the word before: the text ends with one, not with it as a word.
SUFFIXED = frozenset({"zh", "ja", "ko"})

# Words that cannot end a request, per language (lower case). Written from the languages' grammar, then
# checked against the made-up questions of docs/release.md: a word here that ends real requests only costs saving.
_STOP: Dict[str, str] = {
    "en": "a an the of to in on at for with from by about and or but nor my your his her its our their these those "
          "some any every each is are am was were be been being can could will would shall should may might must do "
          "does did have has had if when while because than as into onto over under between through during before "
          "after until near around toward towards how what who whom whose which where why whether not off many much "
          "more",
    "fr": "le la les l un une des du de d à au aux en dans sur sous avec sans pour par chez et ou mais donc ni que qu "
          "qui quoi dont où quand comment pourquoi si mon ma mes ton ta tes son sa ses notre nos votre vos leur leurs "
          "ce cet cette ces est suis es sont êtes sommes a ont as avez avons ai ne quel quelle quels quelles combien "
          "j n s m t c",
    "de": "der die das den dem des ein eine einen einem einer eines und oder aber denn dass daß wenn weil ob als wie "
          "wo was wer wen wem wessen welche welcher welches welchen in im an am auf aus bei mit nach von vom zu zum "
          "zur über unter vor für gegen ohne um durch bis seit mein meine meinen meinem meiner dein deine sein seine "
          "ihr ihre unser unsere ist sind bin bist war waren wird werden kann können soll sollen muss müssen hat "
          "haben nicht viel viele wieviel",
    "es": "el la los las un una unos unas de del a al en con sin por para sobre entre hasta desde y e o u pero que "
          "qué quién quiénes cuál cuáles cuándo cómo dónde cuánto cuánta cuántos cuántas porque si mi mis tu tus su "
          "sus nuestro nuestra ha han he hemos",
    "it": "il lo la i gli le un uno una di del dello della dei degli delle a al allo alla ai agli alle da dal dallo "
          "dalla in nel nello nella nei negli nelle con su sul sullo sulla per tra fra e ed o ma che chi cosa come "
          "dove quando perché se mio mia miei mie tuo tua suo sua nostro nostra ha hanno ho non "
          "quale quali quanto quanta quanti quante",
    "pt": "o a os as um uma uns umas de do da dos das em no na nos nas por pelo pela para com sem sobre entre até "
          "desde e ou mas que quem qual quais quando onde como porque se meu minha meus minhas teu tua seu sua nosso "
          "nossa ao aos à às não quanto quanta quantos quantas",
    "nl": "de een van in op aan met voor naar bij uit over onder door om en of maar wat wie waar "
          "wanneer hoe waarom als mijn jouw zijn haar ons onze hun is ben bent was waren heeft hebben niet te",
    "pl": "i a oraz albo lub ale że żeby czy jak co kto gdzie kiedy dlaczego który która które w we na z ze do od po "
          "przy za pod nad przed o u dla bez przez mój moja moje twój twoja jego jej nasz wasz ich jest są był była "
          "było nie",
    "ru": "и а но или что как кто где когда почему зачем какой какая какое какие который в во на с со к ко по из от "
          "до за под над при о об для без через мой моя моё мои твой его её наш ваш их не бы",
    "uk": "і й та а але або чи що як хто де коли чому який яка яке які в у на з із зі до від по при за під над про "
          "для без через мій моя моє мої твій його її наш ваш їх не",
    "cs": "a i nebo ale že aby jestli zda jak co kdo kde kdy proč který která které v ve na z ze do od po při za pod "
          "nad před o u pro bez přes s se k ke mezi můj moje tvůj jeho její náš váš jejich je jsou byl byla bylo "
          "není",
    "sl": "in ali pa ampak da kako kaj kdo kje kdaj zakaj kateri katera katero v na z s iz do od po pri za pod nad "
          "pred o brez čez k h med moj moja moje tvoj njegov njen naš vaš njihov je so bil ni",
    "sv": "en ett den det de och eller men att om som vad vem var när hur varför vilken vilket vilka i på av till från "
          "med utan för över under mellan efter mot genom hos min mitt mina din ditt dina hans hennes vår vårt våra "
          "deras är har inte",
    "da": "en et den det de og eller men at om som hvad hvem hvor hvornår hvordan hvorfor hvilken hvilket hvilke i på "
          "af til fra med uden for over under mellem efter mod gennem hos min mit mine din dit dine hans hendes "
          "vores jeres deres er har ikke",
    "et": "ja ning või aga kuid et kui kas mis kes kus millal kuidas miks milline mu minu sinu tema meie teie nende "
          "on oli ei",
    "ca": "el la els les un una uns unes de del dels a al als en amb sense per sobre entre fins des i o però que qui "
          "què on quan com perquè si meu meva meus meves teu teva seu seva nostre vostre ha han "
          "no",
    "gl": "o a os as un unha uns unhas de do da dos das ao á aos ás en no na nos nas con sen por para sobre entre "
          "ata desde e ou pero que quen cal cales cando onde como porque se meu miña meus miñas teu túa seu súa noso "
          "nosa non",
    "id": "yang dan atau tetapi tapi karena untuk dengan di ke dari pada dalam oleh akan apa siapa kapan bagaimana "
          "mengapa kenapa adalah ialah sebuah suatu sang para tidak bukan belum sudah sedang",
    "tr": "ve veya ama fakat ile için gibi kadar çünkü ki eğer göre karşı ayrıca hem",
    "vi": "và hoặc nhưng vì nên để của cho với trong ngoài trên dưới từ đến tại ở về bởi theo như khi nếu thì là",
    "he": "של את על עם אל מן או אבל כי אם גם עד לפני אחרי בין ליד תחת מעל ללא בלי מה מי איפה מתי למה איך איזה כמה",
    "ar": "في من إلى على عن مع أو لكن أن إن ثم حتى بين قبل بعد عند تحت فوق ما ماذا متى أين كيف لماذا هل كم أي",
    "fa": "را از در به با برای تا بر بدون مثل چون اگر که چه چرا کی کجا چگونه",
    "az": "və ya amma çünki əgər ilə üçün kimi qədər görə",
    # Particles written onto the word before (see SUFFIXED): the end of the text, not its last word.
    "zh": "和 与 及 在 把 被 给 对 从 到 向 跟 或 但 而 并 还 就 是 要 会 能 可 比 用 让 的",
    "ja": "は が を に で と の も へ や から まで より ので のに けど",
    "ko": "을 를 은 는 이 가 에 에서 으로 로 와 과 의 도 만 까지 부터 에게 한테 보다 하고",
}
STOPWORDS: Mapping[str, FrozenSet[str]] = {lang: frozenset(words.split()) for lang, words in _STOP.items()}

#: The languages the rule was measured on (made-up speech, parakeet reads them well, 40 sentences each): what
#: ``release_langs`` means when it is empty. ``*`` there follows every language that has a rule.
MEASURED_LANGS = frozenset("en fr de es it pt nl pl ru cs uk".split())

#: A language with no usable list: written without word breaks and no way to tell a last word (Thai).
#: Not in STOPWORDS, so never released.

_NUMBER = re.compile(r"^[\d][\d.,:/%]*$")
_EDGE = re.compile(r"^[\W_]+|[\W_]+$")


@dataclass(frozen=True)
class Verdict:
    """The rule's answer and why (``reason`` is a short code, safe to log: never the words)."""

    complete: bool
    reason: str


def language_of(lang: Optional[str]) -> str:
    """The language part of a tag, lower case: ``fr`` for ``fr-CA``, ``fr_FR`` or ``FR``."""
    return (lang or "").replace("_", "-").split("-")[0].strip().lower()


def supported(lang: Optional[str]) -> bool:
    """True when this module has a rule for the language."""
    return language_of(lang) in STOPWORDS


def _last_word(body: str) -> str:
    """The text's last word, without marks around it, lower case (``l'`` is ``l``)."""
    parts = body.split()
    return _EDGE.sub("", parts[-1]).casefold() if parts else ""


def is_complete(text: str, lang: Optional[str], *, min_words: int = 2, min_chars: int = 4,
                require_terminal: bool = True, intent_matched: Optional[bool] = None,
                confidence: Optional[float] = None, min_confidence: float = 0.0) -> Verdict:
    """Whether ``text`` reads as a complete request.

    Args:
        text: The best transcription.
        lang: Its language tag (``fr-FR``).
        min_words: Fewest words (spaced languages).
        min_chars: Fewest characters (languages written without spaces).
        require_terminal: Demand a sentence-final mark. Off, a trailing comma or dash still says no.
        intent_matched: What an intent probe said, when one ran: ``False`` (nothing matched) says no; ``True`` or
            ``None`` change nothing.
        confidence: The STT's confidence for ``text``, when it gave one.
        min_confidence: Lowest ``confidence`` accepted; 0 ignores it. A missing confidence fails a set minimum.

    Returns:
        The verdict; ``reason`` is ``complete`` or the first rule that failed.
    """
    code = language_of(lang)
    if code not in STOPWORDS:
        return Verdict(False, "unsupported_language")
    t = (text or "").strip()
    if not t:
        return Verdict(False, "empty")
    if intent_matched is False:
        return Verdict(False, "no_intent")
    if min_confidence > 0 and (confidence is None or confidence < min_confidence):
        return Verdict(False, "low_confidence")
    t = t.rstrip(CLOSERS + " ")
    if t.endswith(ELLIPSIS):
        return Verdict(False, "ellipsis")
    terminal = bool(t) and t[-1] in TERMINAL
    if require_terminal and not terminal:
        return Verdict(False, "no_terminal")
    body = t.rstrip(TERMINAL + CLOSERS + " ")
    if not require_terminal and body and body[-1] in ",;:-–—":
        return Verdict(False, "trailing_mark")
    if code in UNSPACED:
        if len(body) < min_chars:
            return Verdict(False, "too_short")
    elif len(body.split()) < min_words:
        return Verdict(False, "too_short")
    last = _last_word(body)
    if not last:
        return Verdict(False, "empty")
    if code not in UNSPACED and _NUMBER.match(last):
        return Verdict(False, "trailing_number")
    if code in SUFFIXED:
        if body.endswith(tuple(STOPWORDS[code])):
            return Verdict(False, "trailing_function_word")
    elif last in STOPWORDS[code]:
        return Verdict(False, "trailing_function_word")
    return Verdict(True, "complete")


def _truthy(value: Any) -> bool:
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _langs(value: Any) -> FrozenSet[str]:
    if isinstance(value, str):
        value = value.split(",")
    return frozenset(language_of(str(x)) for x in (value or []) if str(x).strip())


@dataclass(frozen=True)
class ReleasePolicy:
    """The ``release_*`` settings of the plugin's config block, and the rule they apply."""

    enabled: bool = False
    #: Languages released; empty means every language that has a rule (``*``).
    langs: FrozenSet[str] = MEASURED_LANGS
    min_words: int = 2
    require_terminal: bool = True
    min_confidence: float = 0.0

    @classmethod
    def from_config(cls, cfg: Mapping[str, Any], env: Optional[Mapping[str, str]] = None) -> "ReleasePolicy":
        """Read ``release_on_complete`` (env ``HIVEMIND_AUDIO_RELEASE_ON_COMPLETE``, off), ``release_langs``
        (``HIVEMIND_AUDIO_RELEASE_LANGS``, a list or comma string; empty: ``MEASURED_LANGS``; ``*``: every language
        with a rule),
        ``release_min_words`` (2), ``release_require_punctuation`` (true) and ``release_min_confidence`` (0)."""
        env = os.environ if env is None else env
        enabled = cfg.get("release_on_complete", env.get("HIVEMIND_AUDIO_RELEASE_ON_COMPLETE", ""))
        if not _truthy(enabled):
            return cls(enabled=False)  # off: a malformed setting of a feature that is not used must not break the STT
        listed = _langs(cfg.get("release_langs") or env.get("HIVEMIND_AUDIO_RELEASE_LANGS", ""))
        return cls(enabled=True,
                   langs=frozenset() if "*" in listed else (listed or MEASURED_LANGS),
                   min_words=int(cfg.get("release_min_words", 2)),
                   require_terminal=_truthy(cfg.get("release_require_punctuation", True)),
                   min_confidence=float(cfg.get("release_min_confidence", 0.0)))

    def check(self, transcriptions: Iterable[Any], lang: Optional[str],
              intent_matched: Optional[bool] = None) -> Optional[bool]:
        """``True``/``False`` for the best transcription's completeness, or ``None`` when the policy says nothing
        (off, a language not released, no words): the reply then carries no ``complete`` key at all."""
        if not self.enabled:
            return None
        code = language_of(lang)
        if self.langs and code not in self.langs:
            return None
        best = next(iter(transcriptions), None)
        text = best[0] if isinstance(best, (list, tuple)) and best else best
        if not isinstance(text, str) or not text.strip():
            return None
        confidence = best[1] if isinstance(best, (list, tuple)) and len(best) > 1 else None
        if not isinstance(confidence, (int, float)):
            confidence = None
        return is_complete(text, lang, min_words=self.min_words, require_terminal=self.require_terminal,
                           intent_matched=intent_matched, confidence=confidence,
                           min_confidence=self.min_confidence).complete
