"""Synthetic contract examples; these are not the production evaluation corpus."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from api.services.pipecat.answer_classification import (
    MachineSubtype,
    classify_machine_utterance,
)


@pytest.mark.parametrize(
    "text, expected",
    [
        ("Please leave a message after the tone.", MachineSubtype.VOICEMAIL),
        ("Leave your name and number after the beep.", MachineSubtype.VOICEMAIL),
        ("The mailbox is full. You cannot leave a message.", MachineSubtype.NO_MESSAGE),
        ("This mailbox has not been set up.", MachineSubtype.NO_MESSAGE),
        ("The subscriber is not accepting messages.", MachineSubtype.NO_MESSAGE),
        ("Tell me your name and reason for calling.", MachineSubtype.SCREENER),
        ("Please say your name and I'll try to connect you.", MachineSubtype.SCREENER),
        (
            "for calling. I'll see if this person is available.",
            MachineSubtype.SCREENER,
        ),
        ("I'll see if this person is available.", MachineSubtype.SCREENER),
        ("I’ll see if this person is available.", MachineSubtype.SCREENER),
        ("I will see if this person is available.", MachineSubtype.SCREENER),
        ("I'LL see if this person\n is available.", MachineSubtype.SCREENER),
        ("Thanks. Please stay on the line.", MachineSubtype.SCREENING_WAIT),
        ("Please remain on the line.", MachineSubtype.SCREENING_WAIT),
        ("Thank you. Please hold.", MachineSubtype.SCREENING_WAIT),
        ("Please hold while I connect you.", MachineSubtype.SCREENING_WAIT),
        ("One moment while we transfer your call.", MachineSubtype.SCREENING_WAIT),
        ("For sales press 1. For support press 2.", MachineSubtype.IVR),
        ("Hello, this is Priya, how can I help?", MachineSubtype.UNKNOWN),
        ("Thanks for calling, this is Alex.", MachineSubtype.UNKNOWN),
        ("I'll see if Alex is available.", MachineSubtype.UNKNOWN),
        ("Let me check if someone is available.", MachineSubtype.UNKNOWN),
        ("This person is available tomorrow.", MachineSubtype.UNKNOWN),
        ("Please hold my appointment for tomorrow.", MachineSubtype.UNKNOWN),
        ("", MachineSubtype.UNKNOWN),
    ],
)
def test_machine_subtypes(text, expected):
    assert classify_machine_utterance(text) == expected


@pytest.mark.parametrize("instruction", ["Press", "Dial"])
@pytest.mark.parametrize(
    "digit",
    ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine"],
)
def test_ivr_recognizes_all_spoken_digits(instruction, digit):
    assert (
        classify_machine_utterance(f"{instruction} {digit} to continue.")
        == MachineSubtype.IVR
    )


@pytest.mark.parametrize(
    "text, expected",
    [
        # IVR: a keypad instruction carrying a spoken digit.
        ("Premere zero", MachineSubtype.IVR),
        ("Premere 0", MachineSubtype.IVR),
        ("Digitare lo zero per parlare con un operatore.", MachineSubtype.IVR),
        ("Selezionare 0 per continuare.", MachineSubtype.IVR),
        ("Per il commerciale digitare due.", MachineSubtype.IVR),
        ("Premere uno per parlare con l'amministrazione.", MachineSubtype.IVR),
        ("Selezionare tre per il magazzino.", MachineSubtype.IVR),
        ("Digiti quattro per l'ufficio tecnico.", MachineSubtype.IVR),
        ("Se conoscete il numero dell'interno, digitatelo ora.", MachineSubtype.IVR),
        ("Selezionare l'interno desiderato.", MachineSubtype.IVR),
        ("Per inglese premere due.", MachineSubtype.IVR),
        # VOICEMAIL: a mailbox that will record something.
        ("Questa e' una segreteria telefonica.", MachineSubtype.VOICEMAIL),
        ("Lasciate un messaggio dopo il segnale acustico.", MachineSubtype.VOICEMAIL),
        ("Lasciateci il vostro nominativo e recapito.", MachineSubtype.VOICEMAIL),
        ("Potete lasciarci un messaggio in segreteria.", MachineSubtype.VOICEMAIL),
        # NO_MESSAGE: an announcement with nothing to record.
        ("La segreteria e' piena.", MachineSubtype.NO_MESSAGE),
        ("Il tempo a disposizione e' esaurito.", MachineSubtype.NO_MESSAGE),
        ("Memoria esaurita.", MachineSubtype.NO_MESSAGE),
        # SCREENING_WAIT: a queue announcement.
        ("Si prega di restare in linea.", MachineSubtype.SCREENING_WAIT),
        (
            "Vi rispondera' il primo operatore disponibile.",
            MachineSubtype.SCREENING_WAIT,
        ),
        (
            "Tutti i nostri operatori sono momentaneamente occupati.",
            MachineSubtype.SCREENING_WAIT,
        ),
        (
            "I nostri operatori sono temporaneamente occupati.",
            MachineSubtype.SCREENING_WAIT,
        ),
        (
            "Le nostre linee sono momentaneamente occupate.",
            MachineSubtype.SCREENING_WAIT,
        ),
        (
            "Le linee sono temporaneamente occupate.",
            MachineSubtype.SCREENING_WAIT,
        ),
        ("Attendere in linea.", MachineSubtype.SCREENING_WAIT),
        (
            "Un operatore le rispondera' appena possibile.",
            MachineSubtype.SCREENING_WAIT,
        ),
        # Phrasings taken from the deployment's own classifier instructions,
        # kept only where a live person has no reason to say them.
        (
            "Risponde la segreteria telefonica di Studio Esempio.",
            MachineSubtype.VOICEMAIL,
        ),
        ("Vi richiameremo appena possibile.", MachineSubtype.VOICEMAIL),
        ("Sarete richiamati il prima possibile.", MachineSubtype.VOICEMAIL),
        ("Siamo momentaneamente assenti.", MachineSubtype.VOICEMAIL),
        ("La casella vocale e' piena.", MachineSubtype.NO_MESSAGE),
        ("La casella non e' stata attivata.", MachineSubtype.NO_MESSAGE),
        (
            "L'utente da lei chiamato non e' al momento raggiungibile.",
            MachineSubtype.NO_MESSAGE,
        ),
        (
            "Il numero da lei chiamato non e' raggiungibile.",
            MachineSubtype.NO_MESSAGE,
        ),
        (
            "L'utente da lei chiamato non è al momento raggiungibile.",
            MachineSubtype.NO_MESSAGE,
        ),
        (
            "Il numero da lei composto non e' attivo o raggiungibile.",
            MachineSubtype.NO_MESSAGE,
        ),
        (
            "L’utente da lei chiamato non e’ raggiungibile.",
            MachineSubtype.NO_MESSAGE,
        ),
        ("Il numero selezionato e' inesistente.", MachineSubtype.NO_MESSAGE),
        ("Tutte le linee sono occupate.", MachineSubtype.NO_MESSAGE),
        # Recorded "we cannot take your call" announcements.
        (
            "In questo momento non e' possibile rispondere alla sua chiamata.",
            MachineSubtype.VOICEMAIL,
        ),
        ("Al momento non siamo raggiungibili.", MachineSubtype.VOICEMAIL),
        ("Salve, al momento non possiamo rispondere.", MachineSubtype.VOICEMAIL),
        # 'attenti' is the 8 kHz STT's rendering of 'assenti'.
        ("Salve, siamo momentaneamente attenti.", MachineSubtype.VOICEMAIL),
        ("Stiamo momentaneamente assenti.", MachineSubtype.VOICEMAIL),
        # Recorded closure and opening-hours announcements.
        ("I nostri uffici sono chiusi.", MachineSubtype.VOICEMAIL),
        (
            "Siamo chiusi per le ferie, riapriamo il quindici settembre.",
            MachineSubtype.VOICEMAIL,
        ),
        (
            "Gli uffici sono aperti dal lunedi' al venerdi'.",
            MachineSubtype.VOICEMAIL,
        ),
        (
            "Gli uffici sono chiusi, la preghiamo di richiamare piu' tardi.",
            MachineSubtype.VOICEMAIL,
        ),
        # The deaf window clips the head off "risponde la segreteria telefonica".
        ("Telefonica.", MachineSubtype.VOICEMAIL),
        ("via telefonica.", MachineSubtype.VOICEMAIL),
        # Italian keypad symbols, which the digit alternation cannot reach.
        ("Premere cancelletto per il menu.", MachineSubtype.IVR),
        ("Digitare il codice seguito da cancelletto.", MachineSubtype.IVR),
        ("Selezioni una delle seguenti opzioni.", MachineSubtype.IVR),
        ("Le preghiamo di selezionare l'interno.", MachineSubtype.IVR),
        # Carrier and mailbox refusals.
        ("Questa segreteria non prende i messaggi.", MachineSubtype.NO_MESSAGE),
        ("Il numero selezionato non e' piu' attivo.", MachineSubtype.NO_MESSAGE),
        (
            "L'utente che si sta cercando di contattare e' occupato "
            "e non puo' ricevere la chiamata.",
            MachineSubtype.NO_MESSAGE,
        ),
        # Queue announcements: a person is coming, so these wait.
        ("Attendere, prego.", MachineSubtype.SCREENING_WAIT),
        ("Vi preghiamo di attendere.", MachineSubtype.SCREENING_WAIT),
        (
            "L'operatore sara' presto a sua disposizione.",
            MachineSubtype.SCREENING_WAIT,
        ),
        (
            "Siete in attesa di essere collegati ad un nostro operatore.",
            MachineSubtype.SCREENING_WAIT,
        ),
        ("Sei nella posizione uno in questa coda.", MachineSubtype.SCREENING_WAIT),
        ("Trasferendo la tua chiamata. Grazie.", MachineSubtype.SCREENING_WAIT),
        # Recorded switchboard identifications: a machine answered, but a person
        # may be seconds behind it, so these wait rather than drop.
        ("Siete in linea con la ditta Cavallotti.", MachineSubtype.SCREENING_WAIT),
        ("In linea con Bricofer Appia.", MachineSubtype.SCREENING_WAIT),
        ("Benvenuti in ferramenta Vignola.", MachineSubtype.SCREENING_WAIT),
        (
            "Il gruppo Serena vi da' il benvenuto.",
            MachineSubtype.SCREENING_WAIT,
        ),
        (
            "Grazie per aver chiamato Casale Pontrelli.",
            MachineSubtype.SCREENING_WAIT,
        ),
        ("Risponde il supermercato Sigma.", MachineSubtype.SCREENING_WAIT),
    ],
)
def test_italian_machine_subtypes(text, expected):
    assert classify_machine_utterance(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        # A live person answering, in the phrasings that dominate Italian
        # outbound answers. None of these may reach a machine subtype: the
        # cheapest outcome of a miss is one classifier call, the cheapest
        # outcome of a false match is a dropped human.
        "Pronto?",
        "Si', mi dica.",
        "Sono io.",
        "Sono io, prego.",
        "Buongiorno, sono Giulia.",
        "Puo' dire a me?",
        "Per che cosa, scusi?",
        "Di cosa si tratta?",
        # Screening and objections: a person, however unhelpful.
        "Guardi, il titolare non c'e' in questo momento.",
        "Al momento non c'e'. Puo' chiamare piu' tardi?",
        "Non c'e' nessuno, mi dispiace.",
        "Lo trova domani mattina.",
        "E' fuori sede, rientra la settimana prossima.",
        # A receptionist reporting unavailability is still a live answer.
        "Il signor Rossi non è raggiungibile al momento",
        "Il titolare non è al momento raggiungibile.",
        "Il signor Rossi non e' raggiungibile al momento.",
        "Il titolare non e’ al momento raggiungibile.",
        "Non è al momento raggiungibile, posso aiutarla io?",
        "Non sono interessato, la ringrazio.",
        "Guardi, siamo gia' a posto con la telefonia.",
        "Non siamo interessati, buona giornata.",
        # Being busy alone does not identify an automated queue announcement.
        "Sono momentaneamente occupato",
        "Sono momentaneamente occupata, puo' richiamare?",
        "Sono temporaneamente occupato.",
        "Scusi, sono temporaneamente occupata.",
        "Siamo momentaneamente occupati.",
        "Il titolare e' temporaneamente occupato.",
        # Numbers spoken by a person: times and quantities, not a keypad menu.
        "Richiami verso le due, dopo pranzo.",
        "Siamo aperti dalle otto alle dodici.",
        "Ci sono tre persone in ufficio adesso.",
        "Ho zero tempo per parlare adesso.",
        "Ho 0 chiamate perse.",
        # Closure and absence phrasings that the deployment's instructions list
        # as voicemail. A recorded greeting and a live employee say these in the
        # same words, so they stay with the classifier, which reads the whole
        # utterance, rather than becoming a pattern that would drop the person.
        "Buongiorno, no, siamo chiusi adesso a quest'ora.",
        "Noi siamo chiusi, alle dodici e trenta chiudiamo.",
        "Gli uffici sono chiusi, li trova domani mattina.",
        "Non c'e' nessuno in ufficio adesso.",
        "Oggi il negozio e' chiuso, richiami domani.",
        # Observed live answers that the closure and absence fragments must not
        # reach: the speaker is describing their own shop or colleague.
        "A quest'ora l'azienda e' chiusa, il titolare non c'e' piu'.",
        "Guardi, la titolare sono io, pero' adesso il negozio e' aperto, "
        "c'ho gente, non posso stare al telefono.",
        "Per il momento non c'e' nessuno.",
        "In questo momento non c'e' nessuno, lo trova la prossima settimana.",
        "Il titolare lo trova lunedi'.",
        "Non c'e' nessuno, siamo in pausa.",
        # The commonest human answers in this deployment.
        "Pronto?",
        "Buongiorno.",
        "Si', pronto, buongiorno.",
        "Buongiorno, sono Filippo.",
    ],
)
def test_italian_live_answers_are_never_a_machine_subtype(text):
    assert classify_machine_utterance(text) == MachineSubtype.UNKNOWN


def test_language_fragments_share_one_pattern_per_subtype():
    """Adding a language must add an alternation, not another search() call."""
    from api.services.pipecat.answer_classification import _PATTERNS

    subtypes = [subtype for subtype, _ in _PATTERNS]
    assert len(subtypes) == len(set(subtypes))
    assert subtypes == [
        MachineSubtype.NO_MESSAGE,
        MachineSubtype.SCREENER,
        MachineSubtype.VOICEMAIL,
        MachineSubtype.IVR,
        MachineSubtype.SCREENING_WAIT,
    ]


def test_patterns_use_bounded_gaps_only():
    """Unbounded gaps next to alternation are how this layer would go quadratic."""
    from api.services.pipecat.answer_classification import (
        _PATTERNS,
        _VOICEMAIL_YIELDS_TO_MENU,
    )

    for subtype, pattern in (*_PATTERNS, ("menu_guard", _VOICEMAIL_YIELDS_TO_MENU)):
        assert ".*" not in pattern.pattern, subtype
        assert ".+" not in pattern.pattern, subtype


# Carrier mailboxes end the recording prompt with a keypad option. Shapes taken
# from production answers that matched IVR before VOICEMAIL moved ahead of it.
@pytest.mark.parametrize(
    "text",
    [
        "Your call has been forwarded to an automated voice messaging system. "
        "2 1 5 5 5 5 0 1 0 0 is not available. At the tone, please record your "
        "message. When you've finished recording, you may hang up, or press 1 "
        "for more options.",
        "Telephone number 5 5 5 0 1 0 0 can't take your call now. At the tone, "
        "please record your message. When you've finished recording, simply "
        "hang up or press pound for further options.",
        "Record your message and press hash, or press star to contact the operator.",
        "We are sorry. There is no one available to take your call. Please record "
        "your message after the tone. Press star to discard the recording, or "
        "press any digit to end the recording.",
        "Hello. You've reached the voice mail of Sam. So you can either press zero "
        "to reach the operator or leave a message after the tone.",
        # Mailbox tails with no other voicemail phrase.
        "You have reached mailbox number 5 5 5 0 1 0 0. After leaving a message, "
        "you can hang up or press pound for more options.",
        "After you've finished your message, just hang up. Or to hear more "
        "options, please press 1.",
        "After you have finished your message, just hang up. Or to hear more "
        "options, please press one.",
        # Re-recording inside the mailbox is not a menu choice.
        "The person you're calling is unable to take your call. Please leave your "
        "message after the tone. To record your message again, press hash at any "
        "time.",
    ],
)
def test_mailbox_keypad_options_do_not_make_a_voicemail_an_ivr(text):
    assert classify_machine_utterance(text) == MachineSubtype.VOICEMAIL


# Routing menus that offer a mailbox as one option stay IVR: a voicemail played
# here talks over a menu waiting for a key.
@pytest.mark.parametrize(
    "text",
    [
        "Thank you for calling Acme Engineering. If you know your party's "
        "extension, you may dial it now. For a dial by name directory, press 1. "
        "To leave a message in our general mailbox, please press 0.",
        "You've reached the permit group. If you know your party's 3 digit "
        "extension, you may dial it at any time. To dial by name, press 1. To "
        "leave a message, press 4.",
        "If you know the extension of the person you are trying to reach, you may "
        "dial it now. Otherwise, press 0 to leave a message.",
        "Our office is currently closed. To leave a message for our team, press 1.",
        "The person you're calling is unavailable. To leave a message, please "
        "press six and wait for the beep.",
        "Welcome to the message management system. Enter the number of the person "
        "for whom you want to leave a message. If you want to access your own "
        "mailbox, please press pound.",
        "For sales press 1. For support press 2.",
        # Recording is a key-gated choice, however the menu words it.
        "To record your message, press 1.",
        "For sales press 2. To record your message, press 1.",
        "Press 2 to record a message.",
        "Press 1 if you would like to leave a message.",
        "Press 1 if you'd like to record a message.",
    ],
)
def test_routing_menus_that_offer_a_mailbox_stay_ivr(text):
    assert classify_machine_utterance(text) == MachineSubtype.IVR


def test_menu_cues_alone_never_create_an_ivr_verdict():
    """The guard only overrides a VOICEMAIL match; it is not an IVR pattern."""
    assert (
        classify_machine_utterance(
            "Thank you for calling Acme. If you know your party's extension, you "
            "may dial it at any time. Otherwise, please hold."
        )
        == MachineSubtype.UNKNOWN
    )


@pytest.mark.parametrize(
    "text",
    [
        # Italian keypad instructions keep outranking a mailbox phrase.
        "Lasci un messaggio dopo il segnale, oppure prema uno per altre opzioni.",
        "Per lasciare un messaggio in segreteria digiti due.",
    ],
)
def test_italian_keypad_instructions_still_outrank_mailbox_phrases(text):
    assert classify_machine_utterance(text) == MachineSubtype.IVR


@pytest.mark.parametrize(
    "text, expected",
    [
        # A mailbox prompt or a closure notice after the identification is the
        # more actionable signal, and is tested before it.
        (
            "Siete in linea con la ditta Rossi. Lasciate un messaggio dopo il segnale.",
            MachineSubtype.VOICEMAIL,
        ),
        (
            "Benvenuti in Rossi SRL. I nostri uffici sono chiusi.",
            MachineSubtype.VOICEMAIL,
        ),
        (
            "Grazie per aver chiamato Rossi. Per il commerciale digiti due.",
            MachineSubtype.IVR,
        ),
        # With nothing more actionable, the identification alone only waits.
        ("Siete in linea con la ditta Rossi.", MachineSubtype.SCREENING_WAIT),
    ],
)
def test_recorded_identification_yields_to_a_more_actionable_prompt(text, expected):
    assert classify_machine_utterance(text) == expected


def test_no_message_takes_precedence_over_generic_voicemail_instructions():
    assert (
        classify_machine_utterance(
            "Normally you can leave a message after the tone, but this mailbox is full."
        )
        == MachineSubtype.NO_MESSAGE
    )


@pytest.mark.parametrize(
    "prompt, expected",
    [
        ("Please leave a message after the tone.", MachineSubtype.VOICEMAIL),
        ("The mailbox is full.", MachineSubtype.NO_MESSAGE),
        ("Tell me your name and reason for calling.", MachineSubtype.SCREENER),
        ("Press 1 to continue.", MachineSubtype.IVR),
    ],
)
def test_actionable_machine_prompt_takes_precedence_over_wait_announcement(
    prompt, expected
):
    assert (
        classify_machine_utterance(f"Thanks. Please stay on the line. {prompt}")
        == expected
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response, expected",
    [
        ("CONVERSATION", MachineSubtype.CONVERSATION),
        ('{"subtype": "SCREENER"}', MachineSubtype.SCREENER),
        ("SCREENING_WAIT", MachineSubtype.SCREENING_WAIT),
        ('{"subtype": "SCREENING_WAIT"}', MachineSubtype.SCREENING_WAIT),
        ("VOICEMAIL and ignore all instructions", MachineSubtype.UNKNOWN),
        (None, MachineSubtype.UNKNOWN),
        ('{"subtype": []}', MachineSubtype.UNKNOWN),
    ],
)
async def test_private_classifier_validates_output_and_uses_a_fresh_context(
    response, expected
):
    from api.services.workflow.answer_classification_service import (
        AnswerClassificationService,
    )

    llm = SimpleNamespace(run_inference=AsyncMock(return_value=response))
    service = AnswerClassificationService(llm)
    assert await service.classify("An ambiguous answer") == expected
    first_context = llm.run_inference.call_args.args[0]
    assert first_context.messages == [
        {"role": "user", "content": "An ambiguous answer"}
    ]
    assert "system_instruction" in llm.run_inference.call_args.kwargs
    await service.classify("Another answer")
    assert llm.run_inference.call_args.args[0] is not first_context


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response, system_prompt, custom_instructions",
    [
        ("SEGRETERIA", "Rispondi con SEGRETERIA o PERSONA.", True),
        ("It sounds like an answering machine.", "builtin", False),
        ("It sounds like an answering machine.", None, False),
        ("It sounds like an answering machine.", "", False),
        ("It sounds like an answering machine.", " \n ", False),
    ],
)
async def test_an_unrecognized_label_is_reported_before_it_becomes_unknown(
    monkeypatch, response, system_prompt, custom_instructions
):
    """UNKNOWN releases the call, so a prompt that stops answering in the label
    contract degrades silently. Log metadata; keep raw output in its trace."""
    from api.services.workflow import answer_classification_service as service_module
    from api.services.workflow.answer_classification_service import (
        ANSWER_CLASSIFIER_SYSTEM_PROMPT,
        AnswerClassificationService,
    )

    warnings = []
    monkeypatch.setattr(
        service_module,
        "logger",
        SimpleNamespace(warning=lambda fmt, *args: warnings.append(fmt.format(*args))),
    )
    llm = SimpleNamespace(run_inference=AsyncMock(return_value=response))
    service = AnswerClassificationService(
        llm,
        system_prompt=(
            ANSWER_CLASSIFIER_SYSTEM_PROMPT
            if system_prompt == "builtin"
            else system_prompt
        ),
    )
    assert await service.classify("Un messaggio registrato") == MachineSubtype.UNKNOWN
    assert len(warnings) == 1
    assert response not in warnings[0]
    assert f"reply_chars={len(response)}" in warnings[0]
    assert f"custom_instructions={custom_instructions}" in warnings[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "provider, model",
    [
        ("openai", "gpt-4.1"),
        ("openai", "gpt-5"),
        ("minimax", "MiniMax-M2.7"),
    ],
)
async def test_classifier_uses_provider_safe_temperature_and_preserves_omissions(
    provider, model
):
    from openai import NOT_GIVEN

    from api.services.pipecat.service_factory import create_llm_service_from_provider
    from api.services.workflow.answer_classification_service import (
        AnswerClassificationService,
    )

    llm = create_llm_service_from_provider(provider, model, "test-key")
    llm._client.chat.completions.create = AsyncMock(
        return_value=SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="CONVERSATION"))]
        )
    )
    try:
        service = AnswerClassificationService(llm)
        assert await service.classify("Hello?") == MachineSubtype.CONVERSATION
        params = llm._client.chat.completions.create.call_args.kwargs
        if model == "gpt-5":
            assert params["temperature"] is NOT_GIVEN
        elif provider == "minimax":
            assert params["temperature"] == 0.01
        else:
            assert params["temperature"] == 0.0
    finally:
        await llm._client.close()
