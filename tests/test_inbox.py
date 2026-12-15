"""Tests for the surface-agnostic triage engine (beeper_triage.inbox)."""

from __future__ import annotations

import pytest

from draftkit import parse_drafts

from beeper_triage.beeper_client import BeeperChat, BeeperLabel, BeeperMessage
from beeper_triage import inbox
from beeper_triage.openrouter_client import OpenRouterMessage
from beeper_triage.prompts import REPLY_TYPES, build_options_prompt


def test_openrouter_message_cache_payload():
    plain = OpenRouterMessage(role="user", content="hi").to_payload()
    assert plain == {"role": "user", "content": "hi"}
    cached = OpenRouterMessage(role="system", content="rules", cache=True).to_payload()
    block = cached["content"][0]
    assert block["text"] == "rules"
    assert block["cache_control"] == {"type": "ephemeral"}


def test_transcript_marks_big_time_gaps():
    day = 24 * 60 * 60 * 1000
    base = 1_700_000_000_000  # a real-ish epoch (0 reads as "no timestamp")
    msgs = [
        _msg(False, "you free sat?", mid="1", ts=base),
        _msg(False, "yo you about?", mid="2", ts=base + 14 * day),  # 2 weeks later
    ]
    view = inbox.chat_view(FakeClient(messages={"c": msgs}), "c")
    t = view.transcript()
    assert "[2 weeks later]" in t
    assert t.index("you free sat") < t.index("[2 weeks later]") < t.index("yo you about")


def test_no_marker_for_small_gaps():
    base = 1_700_000_000_000
    msgs = [_msg(False, "a", mid="1", ts=base), _msg(False, "b", mid="2", ts=base + 60_000)]
    t = inbox.chat_view(FakeClient(messages={"c": msgs}), "c").transcript()
    assert "later]" not in t


def test_tentative_reply_type_available():
    from beeper_triage.prompts import REPLY_TYPES, build_options_prompt
    assert "tentative" in REPLY_TYPES
    sys_text = build_options_prompt("Me: hi", style="")[0].content
    assert "tentative" in sys_text  # offered to the model


def test_options_prompt_marks_system_cacheable():
    msgs = build_options_prompt("Me: hi", count=5, style="talks casual")
    assert msgs[0].role == "system" and msgs[0].cache is True
    assert msgs[1].role == "user" and msgs[1].cache is False  # transcript not cached


def test_opener_prompt_new_vs_existing():
    from beeper_triage.prompts import OPENER_TYPES, build_opener_prompt
    assert "opener" in OPENER_TYPES and "reconnect" in OPENER_TYPES
    # New contact: signals first contact, no history.
    new = build_opener_prompt("Benjamin", "uni mate, grab food")[1].content
    assert "Benjamin" in new and "grab food" in new and "no prior conversation" in new
    # Existing thread with a delay: leans on reconnect.
    old = build_opener_prompt("Ben", history="Them: yo", reply_delay="3 months")[1].content
    assert "3 months" in old and "reconnect" in old


def test_opener_options_parses_opener_types():
    from beeper_triage import inbox
    class FakeORC:
        def create_chat_completion(self, model, messages):
            return '[{"type":"plan","text":"food fri?"},{"type":"opener","text":"yo!"}]'
    drafts = inbox.opener_options(FakeORC(), "m", name="Ben", context="food")
    assert [d.type for d in drafts] == ["plan", "opener"]  # opener types kept, not coerced


def test_reconnect_type_and_gap_steer():
    from beeper_triage.prompts import REPLY_TYPES, build_options_prompt
    assert "reconnect" in REPLY_TYPES  # offered as a type
    # No delay -> no timing steer in the user prompt.
    plain = build_options_prompt("Them: yo", reply_delay="")[1].content
    assert "TIMING" not in plain
    # With a delay -> steer the model to include a reconnect draft.
    late = build_options_prompt("Them: yo", reply_delay="2 months")[1].content
    assert "2 months" in late and "reconnect" in late


def _chat(cid, **kw):
    defaults = dict(
        chat_id=cid,
        title=cid,
        unread_count=1,
        preview_is_sender=False,  # they spoke last -> we owe a reply
        is_muted=False,
        last_activity_ms=0,
        is_group=False,
        network="whatsapp",
        is_archived=False,
    )
    defaults.update(kw)
    return BeeperChat(**defaults)


def _msg(is_sender, text="hi", *, mid="1", msg_type="TEXT", attachment=None,
         reactions=None, ts=0, is_deleted=False, is_hidden=False):
    return BeeperMessage(
        message_id=mid, sender_name="Them", is_sender=is_sender,
        text=text, timestamp_ms=ts, msg_type=msg_type,
        attachment=attachment, reactions=reactions or [], is_deleted=is_deleted,
        is_hidden=is_hidden,
    )


class FakeClient:
    def __init__(self, chats=None, messages=None, labels=None):
        self._chats = chats or []
        self._messages = messages or {}
        self._labels = labels or []
        self.label_reads = 0
        self.sent = []
        self.archived = []
        self.reacted = []
        self.edited = []
        self.deleted = []

    def list_chats(self, use_cache=False):
        return list(self._chats)

    def list_messages(self, chat_id, limit=None, since_ms=None):
        return list(self._messages.get(chat_id, []))

    def list_labels(self, use_cache=True):
        self.label_reads += 1
        return list(self._labels)

    def send_message(self, chat_id, text=None, **kw):
        self.sent.append((chat_id, text))

    def archive(self, chat_id, archived=True):
        self.archived.append((chat_id, archived))
        # reflect state so archive_reliable's verification can see it
        for c in self._chats:
            if c.chat_id == chat_id:
                c.is_archived = archived

    def add_reaction(self, chat_id, message_id, reaction_key):
        self.reacted.append((chat_id, message_id, reaction_key))

    def edit_message(self, chat_id, message_id, text):
        self.edited.append((chat_id, message_id, text))

    def delete_message(self, chat_id, message_id, for_everyone=False):
        self.deleted.append((chat_id, message_id, for_everyone))


class FakeORC:
    def __init__(self, reply):
        self.reply = reply
        self.calls = []

    def create_chat_completion(self, model, messages):
        self.calls.append((model, messages))
        return self.reply


# ------------------------------ build_queue ------------------------------

def test_queue_keeps_only_unreplied_unarchived_1to1():
    chats = [
        _chat("owe"),  # kept
        _chat("i-replied", preview_is_sender=True),  # dropped: we spoke last
        _chat("archived", is_archived=True),  # dropped
        _chat("group", is_group=True),  # dropped by default
        _chat("muted", is_muted=True),  # dropped by default
    ]
    q = inbox.build_queue(FakeClient(chats), verify=False)
    assert [c.chat_id for c in q] == ["owe"]


def test_queue_carries_pinned_flag():
    # A pinned chat can't be archived in Beeper; the UI needs the flag to say so.
    chats = [_chat("pinned", is_group=True, is_pinned=True), _chat("plain")]
    q = inbox.build_queue(
        FakeClient(chats), inbox.QueueFilters(groups=True), verify=False
    )
    by_id = {c.chat_id: c for c in q}
    assert by_id["pinned"].is_pinned is True
    assert by_id["plain"].is_pinned is False
    assert by_id["pinned"].to_dict()["is_pinned"] is True  # reaches the browser


def test_queue_groups_and_muted_toggles():
    chats = [_chat("g", is_group=True), _chat("m", is_muted=True), _chat("plain")]
    q = inbox.build_queue(
        FakeClient(chats), inbox.QueueFilters(groups=True, include_muted=True), verify=False
    )
    assert {c.chat_id for c in q} == {"g", "m", "plain"}


def test_queue_network_filter_and_recency_order():
    chats = [
        _chat("old", last_activity_ms=1, network="whatsapp"),
        _chat("new", last_activity_ms=9, network="whatsapp"),
        _chat("tg", network="telegram"),
    ]
    q = inbox.build_queue(
        FakeClient(chats), inbox.QueueFilters(networks=["whatsapp"]), verify=False
    )
    assert [c.chat_id for c in q] == ["new", "old"]


def test_queue_oldest_first_reverses_order():
    chats = [_chat("old", last_activity_ms=1), _chat("mid", last_activity_ms=5),
             _chat("new", last_activity_ms=9)]
    q = inbox.build_queue(
        FakeClient(chats), inbox.QueueFilters(oldest_first=True), verify=False
    )
    assert [c.chat_id for c in q] == ["old", "mid", "new"]


def test_queue_oldest_first_caps_from_the_oldest_end():
    # The cap must bite the NEW end in oldest mode — otherwise "go from my
    # oldest" would really mean "oldest of the most recent N", i.e. never reach
    # the chats that have actually been waiting longest.
    chats = [_chat(f"c{i}", last_activity_ms=i) for i in range(5)]
    q = inbox.build_queue(
        FakeClient(chats), inbox.QueueFilters(oldest_first=True),
        verify=False, limit=2,
    )
    assert [c.chat_id for c in q] == ["c0", "c1"]


def test_queue_verify_ignores_trailing_reaction():
    # #3: my message stands, they only reacted after -> I do NOT owe a reply.
    chats = [_chat("reacted-only"), _chat("they-spoke")]
    messages = {
        "reacted-only": [
            _msg(True, "my last message", ts=1),
            _msg(False, "None", msg_type="REACTION", ts=2),
        ],
        "they-spoke": [
            _msg(True, "hey", ts=1),
            _msg(False, "you there?", ts=2),
        ],
    }
    q = inbox.build_queue(FakeClient(chats, messages), verify=True)
    assert [c.chat_id for c in q] == ["they-spoke"]


def test_owes_reply_last_real_message():
    c = FakeClient(messages={
        "a": [_msg(False, "hi", ts=1), _msg(True, "reply", ts=2), _msg(False, "None", msg_type="REACTION", ts=3)],
    })
    assert inbox._owes_reply(c, "a") is False  # my reply stands under the reaction
    c2 = FakeClient(messages={"b": [_msg(True, "hi", ts=1), _msg(False, "yo", ts=2)]})
    assert inbox._owes_reply(c2, "b") is True


# ------------------------------ chat_view --------------------------------

def test_clean_text_strips_html_and_none():
    assert inbox.clean_text("<p>hi<br><br>there</p>") == "hi\n\nthere"
    assert inbox.clean_text("None") == ""
    assert inbox.clean_text(None) == ""
    assert inbox.clean_text("a &amp; b") == "a & b"


def test_clean_text_handles_bullet_lists_and_invisibles():
    # #7: <ul><li> bullets must not mash together; word-joiners stripped.
    raw = "Brands:<br><ul><li>Uniqlo - tees</li><li>⁠Zara - hit and miss</li></ul>"
    out = inbox.clean_text(raw)
    assert "• Uniqlo - tees" in out
    assert "• Zara - hit and miss" in out
    assert "⁠" not in out
    # the two bullets are on their own lines
    assert out.count("•") == 2


def test_chat_view_renders_voice_note_with_transcript():
    # #5b: voice notes are visible and (when a transcriber is given) transcribed.
    vn = _msg(True, "None", mid="v1", msg_type="VOICE",
              attachment={"is_voice_note": True, "duration": 34, "src_url": "u"})
    c = FakeClient(messages={"c": [vn]})
    # no transcriber -> placeholder only
    view = inbox.chat_view(c, "c")
    assert view.messages[0].kind == "voice"
    assert view.messages[0].text == "🎤 Voice note (0:34)"
    # with transcriber -> content included
    view2 = inbox.chat_view(c, "c", transcribe_fn=lambda url, mid: "yeah sounds good")
    assert 'yeah sounds good' in view2.messages[0].text


def test_chat_view_renders_image_with_caption():
    # Images are shown (media_src carried) and described (caption feeds display + prompt).
    img = _msg(False, "None", mid="i1", msg_type="IMAGE",
               attachment={"kind": "image", "mime": "image/jpeg", "src_url": "file://x.jpg"})
    c = FakeClient(messages={"c": [img]})
    # no caption fn -> src carried for display; no clutter text
    view = inbox.chat_view(c, "c")
    m = view.messages[0]
    assert m.kind == "image"
    assert m.media_src == "file://x.jpg"
    assert m.text == ""  # no sender caption -> nothing shown but the image
    assert m.caption == ""
    # with a caption fn -> description lives in .caption (hidden in UI), NOT .text,
    # but DOES reach the transcript/prompt so the model can read the image.
    view2 = inbox.chat_view(c, "c", caption_fn=lambda url, mid: "Party flyer: Sat 3pm, Flat 26")
    m2 = view2.messages[0]
    assert m2.caption == "Party flyer: Sat 3pm, Flat 26"
    assert m2.text == ""  # description not dumped into the display text
    assert "Flat 26" in view2.transcript()
    assert "[image:" in view2.transcript()


def test_chat_view_renders_forwarded_file_with_text():
    # A forwarded PDF/doc: WhatsApp puts "↷ Forwarded" in .text, so the file used
    # to fall through the `not text` guard and get dropped (attachment lost). It
    # must render as a downloadable file (media_src + file_name carried) and the
    # filename must reach the AI transcript so a draft can acknowledge it.
    f = _msg(False, "↷ Forwarded", mid="f1", msg_type="FILE",
             attachment={"kind": "file", "mime": "application/pdf",
                         "src_url": "mxc://x", "file_name": "burial programme.pdf"})
    view = inbox.chat_view(FakeClient(messages={"c": [f]}), "c")
    m = view.messages[0]
    assert m.kind == "file"
    assert m.media_src == "mxc://x"
    assert m.file_name == "burial programme.pdf"
    assert "burial programme.pdf" in view.transcript()
    assert "[file:" in view.transcript()


def test_chat_view_renders_file_without_text_uses_filename_label():
    f = _msg(False, "None", mid="f2", msg_type="FILE",
             attachment={"kind": "file", "src_url": "mxc://y", "file_name": "invoice.pdf"})
    m = inbox.chat_view(FakeClient(messages={"c": [f]}), "c").messages[0]
    assert m.kind == "file" and m.media_src == "mxc://y"
    assert m.text == "📎 invoice.pdf"


def test_chat_view_renders_deleted_message_as_context():
    # A deleted/unsent message is kept as context (with original text if the
    # network preserved it) instead of being dropped.
    msgs = [
        _msg(False, "wait ignore that", mid="d1", is_deleted=True),
        _msg(False, "so anyway you free sat?", mid="m2"),
    ]
    view = inbox.chat_view(FakeClient(messages={"c": msgs}), "c")
    assert view.messages[0].kind == "deleted"
    assert "Deleted" in view.messages[0].text and "wait ignore that" in view.messages[0].text
    assert "wait ignore that" in view.transcript()  # reaches the AI
    # a tombstone with no preserved text still registers
    v2 = inbox.chat_view(FakeClient(messages={"c": [_msg(False, "", mid="d2", is_deleted=True)]}), "c")
    assert v2.messages[0].kind == "deleted" and "deleted" in v2.messages[0].text.lower()


def test_chat_view_surfaces_reactions_and_editable():
    msgs = [
        _msg(False, "hey", mid="m1", reactions=["👍"]),
        _msg(True, "my reply", mid="m2"),
        _msg(True, "None", mid="r1", msg_type="REACTION"),  # skipped as a bubble
    ]
    view = inbox.chat_view(FakeClient(messages={"c": msgs}), "c")
    assert [m.message_id for m in view.messages] == ["m1", "m2"]
    assert view.messages[0].reactions == ["👍"]
    assert view.messages[1].editable is True  # my own text message
    assert view.messages[0].editable is False


def test_chat_view_drops_none_and_cleans_html():
    msgs = [
        BeeperMessage("1", "Ann", False, "<p>hey<br>you</p>", 100),
        BeeperMessage("2", "Ann", False, "None", 150),  # null body -> dropped
        BeeperMessage("3", "Me", True, "sup", 200),
    ]
    view = inbox.chat_view(FakeClient(messages={"c": msgs}), "c")
    assert [m.text for m in view.messages] == ["hey\nyou", "sup"]


def test_chat_view_oldest_first_and_transcript():
    msgs = [
        BeeperMessage("2", "Me", True, "later", 200),
        BeeperMessage("1", "Ann", False, "hi", 100),
    ]
    view = inbox.chat_view(FakeClient(messages={"c": msgs}), "c")
    assert [m.text for m in view.messages] == ["hi", "later"]
    assert view.transcript() == "Ann: hi\nMe: later"


# ----------------------------- draft_options -----------------------------

def test_draft_options_parses_json_array():
    reply = '[{"type":"schedule","text":"Sat 2pm?"},{"type":"close","text":"Sorted!"}]'
    drafts = inbox.draft_options(FakeORC(reply), "m", "Ann: hi")
    assert [(d.type, d.text) for d in drafts] == [
        ("schedule", "Sat 2pm?"),
        ("close", "Sorted!"),
    ]


def test_draft_options_strips_fence_and_bad_types():
    reply = '```json\n[{"type":"weird","text":"hey"}]\n```'
    drafts = inbox.draft_options(FakeORC(reply), "m", "Ann: hi")
    assert drafts[0].type == "going"  # unknown type coerced
    assert drafts[0].text == "hey"


def test_draft_options_dedupes_and_caps():
    reply = '[{"type":"going","text":"hey"},{"type":"close","text":"hey"},{"type":"going","text":"yo"}]'
    drafts = inbox.draft_options(FakeORC(reply), "m", "Ann: hi", count=5)
    assert [d.text for d in drafts] == ["hey", "yo"]


def test_draft_options_falls_back_to_single_draft():
    drafts = inbox.draft_options(FakeORC("just some text"), "m", "Ann: hi")
    assert drafts == [inbox.Draft(type="going", text="just some text")]


def test_parse_drafts_tolerates_raw_newlines_in_text():
    # The model often emits multi-line reply text with a RAW newline inside the
    # JSON string, which strict json.loads rejects -> used to dump raw JSON as a
    # single draft. Must now parse into real drafts.
    reply = '```json\n[{"type":"going","text":"say less coming now\n\nalso saw the invite, im down"},{"type":"close","text":"bet, catch you later"}]\n```'
    drafts = parse_drafts(reply, count=5, valid_types=REPLY_TYPES, fallback="going")
    assert len(drafts) == 2
    assert drafts[0].type == "going" and "\n\n" in drafts[0].text
    assert "```" not in drafts[0].text  # never leaks the fence


def test_parse_drafts_never_surfaces_raw_json():
    # If parsing truly fails, we must not show the user raw JSON as a "draft".
    broken = '```json [{"type":"going" "text": BROKEN'
    drafts = parse_drafts(broken, count=5, valid_types=REPLY_TYPES, fallback="going")
    assert all("```json" not in d.text and not d.text.startswith("[") for d in drafts)


def test_draft_options_empty_transcript_no_call():
    orc = FakeORC("[]")
    assert inbox.draft_options(orc, "m", "   ") == []
    assert orc.calls == []


# ------------------------------- extract_event ---------------------------

def test_extract_event_parses_object():
    reply = ('{"found": true, "title": "Rob\'s Bday", "date": "2026-08-01", '
             '"start_time": "14:00", "end_time": "", "all_day": false, '
             '"location": "Regent\'s Park", "details": "RSVP by 22 July"}')
    ev = inbox.extract_event(FakeORC(reply), "m", "Leah: come to the party")
    assert ev.found and ev.title == "Rob's Bday"
    assert ev.date == "2026-08-01" and ev.start_time == "14:00"
    assert ev.location == "Regent's Park"


def test_extract_event_not_found():
    ev = inbox.extract_event(FakeORC('{"found": false}'), "m", "Leah: hey")
    assert ev.found is False


def test_extract_event_empty_transcript_no_call():
    orc = FakeORC('{"found": true}')
    assert inbox.extract_event(orc, "m", "  ").found is False
    assert orc.calls == []


# ------------------------------- resolve ---------------------------------

def test_send_sends_only_no_archive():
    # #9: send must NOT archive immediately (the send un-archives the chat).
    c = FakeClient()
    r = inbox.send(c, "chat1", "hello")
    assert c.sent == [("chat1", "hello")]
    assert c.archived == []  # archive happens separately, later
    assert r.sent_text == "hello" and not r.archived


def test_send_dry_run_touches_nothing():
    c = FakeClient()
    r = inbox.send(c, "chat1", "hello", dry_run=True)
    assert c.sent == [] and c.archived == []
    assert r.dry_run


def test_archive_reliable_retries_until_it_sticks():
    chat = _chat("c1", is_archived=False)
    c = FakeClient([chat])
    # Simulate the bridge bouncing the first archive: swallow the first call.
    calls = {"n": 0}
    real_archive = c.archive
    def flaky(cid, archived=True):
        calls["n"] += 1
        if calls["n"] == 1:
            return  # first attempt doesn't stick
        real_archive(cid, archived)
    c.archive = flaky
    r = inbox.archive_reliable(c, "c1", attempts=4, delay=0, sleep=lambda _: None)
    assert r.archived and calls["n"] == 2


def test_archive_reliable_gives_up_and_reports():
    chat = _chat("c1", is_archived=False)
    c = FakeClient([chat])
    c.archive = lambda cid, archived=True: None  # never sticks
    r = inbox.archive_reliable(c, "c1", attempts=3, delay=0, sleep=lambda _: None)
    assert not r.archived


def test_react_edit_unsend():
    c = FakeClient()
    inbox.react(c, "c1", "m1", "👍")
    inbox.edit(c, "c1", "m1", "new text")
    inbox.unsend(c, "c1", "m1")
    assert c.reacted == [("c1", "m1", "👍")]
    assert c.edited == [("c1", "m1", "new text")]
    assert c.deleted == [("c1", "m1", True)]


def test_resolve_archive_only():
    c = FakeClient()
    inbox.resolve(c, "chat1", "archive")
    assert c.sent == [] and c.archived == [("chat1", True)]


def test_resolve_skip_is_noop():
    c = FakeClient()
    inbox.resolve(c, "chat1", "skip")
    assert c.sent == [] and c.archived == []


def test_resolve_send_requires_text():
    with pytest.raises(ValueError):
        inbox.resolve(FakeClient(), "c", "send", text="  ")


def test_resolve_rejects_unknown_action():
    with pytest.raises(ValueError):
        inbox.resolve(FakeClient(), "c", "nope")


# ------------------------------ label filter ------------------------------

def _label(lid, title, chat_ids):
    return BeeperLabel(label_id=lid, title=title, chat_ids=set(chat_ids))


def test_visible_label_filter_is_set_membership():
    f = inbox.QueueFilters(label_chat_ids={"in"})
    assert f.visible(_chat("in")) is True
    assert f.visible(_chat("out")) is False
    # No label asked for -> every chat passes (None, not an empty set).
    assert inbox.QueueFilters().visible(_chat("out")) is True


def test_visible_label_and_network_are_anded():
    # "WhatsApp AND High Priority" — either clause alone is not enough.
    f = inbox.QueueFilters(networks=["whatsapp"], label_chat_ids={"wa-hp", "tg-hp"})
    assert f.visible(_chat("wa-hp", network="whatsapp")) is True
    assert f.visible(_chat("tg-hp", network="telegram")) is False   # right label, wrong net
    assert f.visible(_chat("wa-plain", network="whatsapp")) is False  # right net, no label


def test_resolve_label_chat_ids_unions_the_named_labels():
    c = FakeClient(labels=[
        _label("hp", "High Priority", ["a", "b"]),
        _label("later", "Later", ["c"]),
        _label("other", "Other", ["z"]),
    ])
    assert inbox.resolve_label_chat_ids(c, ["hp", "later"]) == {"a", "b", "c"}
    assert inbox.resolve_label_chat_ids(c, []) == set()
    assert inbox.resolve_label_chat_ids(c, ["Later"]) == {"c"}  # by title too


def test_queue_filters_by_label_id_without_a_per_chat_call():
    chats = [_chat("a"), _chat("b"), _chat("z")]
    c = FakeClient(chats, labels=[_label("hp", "High Priority", ["a", "b"])])
    q = inbox.build_queue(c, inbox.QueueFilters(labels=["hp"]), verify=False)
    assert {x.chat_id for x in q} == {"a", "b"}
    assert c.label_reads == 1  # one read for the whole queue, not one per chat


def test_unlabelled_pseudo_label_hides_only_the_unticked_labels():
    # "Everything except Contractors": tick Unlabelled + Friends, leave
    # Contractors off. A chat in both Friends and Contractors still shows.
    chats = [_chat("plain"), _chat("friend"), _chat("builder"), _chat("both")]
    c = FakeClient(chats, labels=[
        _label("fr", "Friends", ["friend", "both"]),
        _label("con", "Contractors", ["builder", "both"]),
    ])
    f = inbox.QueueFilters(labels=[inbox.UNLABELLED, "fr"])
    q = inbox.build_queue(c, f, verify=False)
    assert {x.chat_id for x in q} == {"plain", "friend", "both"}


def test_resolve_labels_leaves_a_caller_supplied_mapping_alone():
    # The web app may already hold the label -> chats mapping; don't re-fetch.
    c = FakeClient(labels=[_label("hp", "High Priority", ["a"])])
    f = inbox.QueueFilters(labels=["hp"], label_chat_ids={"b"}).resolve_labels(c)
    assert f.label_chat_ids == {"b"}
    assert c.label_reads == 0


# ------------------------------ last_real_ms ------------------------------

def test_last_real_ms_ignores_a_trailing_reaction():
    # The archive ledger's regression: Beeper bumps last_activity on a reaction,
    # so comparing against it resurrects a chat that nobody actually messaged.
    chats = [_chat("c", last_activity_ms=300)]
    messages = {"c": [
        _msg(True, "my reply", ts=100),
        _msg(False, "they asked", ts=200),
        _msg(False, "None", mid="r", msg_type="REACTION", ts=300),
    ]}
    q = inbox.build_queue(FakeClient(chats, messages), verify=True)
    assert q[0].last_real_ms == 200          # the real message, not the reaction
    assert q[0].last_activity_ms == 300      # what Beeper reports, kept as-is
    assert q[0].to_dict()["last_real_ms"] == 200  # serialises for the browser


def test_last_real_ms_ignores_hidden_and_system_events():
    chats = [_chat("c", last_activity_ms=400)]
    messages = {"c": [
        _msg(False, "you about?", ts=100),
        _msg(True, "hidden receipt", mid="h", ts=200, is_hidden=True),
        _msg(True, "You joined the chat", mid="s", msg_type="SYSTEM", ts=400),
    ]}
    q = inbox.build_queue(FakeClient(chats, messages), verify=True)
    assert [x.chat_id for x in q] == ["c"]   # still owed — neither event is a reply
    assert q[0].last_real_ms == 100


def test_last_real_ms_falls_back_to_last_activity_when_unverified():
    chats = [_chat("c", last_activity_ms=777)]
    q = inbox.build_queue(FakeClient(chats), verify=False)
    assert q[0].last_real_ms == 777


# -------------------------------- extract_todo -----------------------------

def test_extract_todo_returns_title_and_body():
    orc = FakeORC('{"title": "Send Loyce the receipt", "body": "Loyce: can you send the receipt?"}')
    todo = inbox.extract_todo(orc, "m", "Loyce: can you send the receipt?")
    assert todo.title == "Send Loyce the receipt"
    assert "can you send the receipt" in todo.body
    assert todo.to_dict() == {"title": todo.title, "body": todo.body}


def test_extract_todo_prompt_caches_the_system_prefix():
    orc = FakeORC('{"title": "t", "body": "b"}')
    inbox.extract_todo(orc, "m", "Them: yo", today="2026-08-07")
    _model, messages = orc.calls[0]
    assert messages[0].role == "system" and messages[0].cache is True
    assert messages[1].role == "user" and messages[1].cache is False
    assert "2026-08-07" in messages[1].content and "Them: yo" in messages[1].content


def test_extract_todo_survives_prose_and_empty_input():
    prose = FakeORC("Chase the deposit\nRichard owes £4,250 back")
    todo = inbox.extract_todo(prose, "m", "Them: yo")
    assert todo.title == "Chase the deposit" and "4,250" in todo.body
    empty = FakeORC("{}")
    assert inbox.extract_todo(empty, "m", "   ").title == ""
    assert empty.calls == []  # no transcript -> no LLM call


def test_clean_text_shows_mentions_as_at_name():
    from beeper_triage.inbox import clean_text
    raw = ('<a href="https://matrix.to/#/@whatsapp_lid-1:beeper.local" rel="noopener">Jane</a> '
           'and <a href="https://matrix.to/#/@x:b">@Gid</a>, see <a href="https://e.com">this</a>')
    assert clean_text(raw) == "@Jane and @Gid, see this"
