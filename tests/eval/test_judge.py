import pytest

from eval.judge import JUDGES, FakeJudge, NoopJudge, build_judge


def test_registry_names_match_the_judges_they_build() -> None:
    assert set(JUDGES) == {"none", "fake"}
    for name in JUDGES:
        assert build_judge(name).name == name


async def test_noop_does_not_judge() -> None:
    assert isinstance(build_judge("none"), NoopJudge)
    assert (await build_judge("none").judge("q", "a", ["a"], [])).supported is None


async def test_fake_is_the_lenient_matcher() -> None:
    judge = FakeJudge()
    assert (await judge.judge("q", "twenty-seven days", ["27 days"], [])).supported is True
    assert (await judge.judge("q", "130 days", ["30 days"], [])).supported is False


def test_unknown_judge_lists_the_choices() -> None:
    with pytest.raises(ValueError, match="none, fake"):
        build_judge("gemini")


def test_a_later_lane_can_register_a_judge(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(JUDGES, "other", FakeJudge)
    assert isinstance(build_judge("other"), FakeJudge)
