import pytest
from pydantic import ValidationError

from app.inbox_rule import InboxRule


def test_sequence_applies_in_order_and_leaves_input_untouched():
    rule = InboxRule(enabled=True, tag="studio", action="project", source="Rapida", steps=[
        {"kind":"prepend","value":"Obiettivo"}, {"kind":"append","value":"Fine"},
        {"kind":"tag","value":"STUDIO"}, {"kind":"tag","value":"progetto"},
    ])
    original = ["Studio"]
    assert rule.prepare(original,"Titolo","Corpo","rapida") == (["Studio","progetto"],"Obiettivo\nCorpo\nFine")
    assert original == ["Studio"]
    assert rule.prepare(original,"Titolo","Corpo","altra") is None


def test_sequence_limits_skip_the_whole_transformation():
    rule = InboxRule(enabled=True,tag="a",action="task",steps=[
        {"kind":"tag","value":"b"},{"kind":"append","value":"123"}])
    assert rule.prepare(["a"],"Titolo","x"*997,"inbox") is None
    assert rule.prepare(["a"]+[str(i) for i in range(19)],"Titolo","","inbox") is None


@pytest.mark.parametrize("steps",[
    [{"kind":"tag","value":"a,b"}], [{"kind":"tag","value":"a"*49}],
    [{"kind":"append","value":"  "}], [{"kind":"other","value":"test"}],
    [{"kind":"append","value":"abc"}]*9,
])
def test_reject_invalid_sequences(steps):
    with pytest.raises(ValidationError):
        InboxRule(steps=steps)
