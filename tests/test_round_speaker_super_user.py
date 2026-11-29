"""本轮发言人是不是超级用户：用消息到达时记下的结果，回合里不再查

超级用户的判定要读入站连接的握手记录，回合里的工具到时候再查读到的可能是别的连接。所以
「这一轮是超级用户发起的」只能来自触发记录。判据比「定得出唯一发言人」再严一条：这个人在
这一轮里的每一条触发都得是以超级用户身份到达的。
"""

import pytest

from nekro_agent.services.agent import round_trigger_accounts as rta
from nekro_agent.services.ops_agent.triggers import RoundTrigger

CHAT = "onebot_v11-inst1-group_10001"
OTHER = "onebot_v11-inst1-group_10002"

ALICE = "".join(("1234", "567"))
BOB = "".join(("7654", "321"))


def human(sender_id: str, *, super_user: bool = False) -> RoundTrigger:
    return RoundTrigger(kind="human", sender_id=sender_id, super_user=super_user)


@pytest.fixture(autouse=True)
def clean_state():
    rta.reset_round_triggers()
    rta.reset_clock()
    yield
    rta.reset_round_triggers()
    rta.reset_clock()


def test_a_sole_speaker_who_arrived_as_super_user_is_one() -> None:
    rta.note_pending_trigger(CHAT, human(ALICE, super_user=True))
    rta.begin_round_triggers(CHAT)

    assert rta.current_round_speaker(CHAT) == ALICE
    assert rta.current_round_speaker_is_super_user(CHAT) is True


def test_an_ordinary_sole_speaker_is_not() -> None:
    rta.note_pending_trigger(CHAT, human(ALICE))
    rta.begin_round_triggers(CHAT)

    assert rta.current_round_speaker(CHAT) == ALICE
    assert rta.current_round_speaker_is_super_user(CHAT) is False


@pytest.mark.parametrize("order", [(True, False), (False, True)])
def test_one_untrusted_trigger_from_the_same_account_is_enough_to_say_no(order: tuple[bool, bool]) -> None:
    """同一个账号的两条消息，一条来自不可信的连接：这一轮不能算超级用户发起的"""
    for flag in order:
        rta.note_pending_trigger(CHAT, human(ALICE, super_user=flag))
    rta.begin_round_triggers(CHAT)

    assert rta.current_round_speaker(CHAT) == ALICE
    assert rta.current_round_speaker_is_super_user(CHAT) is False


def test_a_super_user_sharing_the_round_with_someone_else_is_not_the_speaker() -> None:
    rta.note_pending_trigger(CHAT, human(ALICE, super_user=True))
    rta.note_pending_trigger(CHAT, human(BOB))
    rta.begin_round_triggers(CHAT)

    assert rta.current_round_speaker_is_super_user(CHAT) is False


def test_a_timer_in_the_round_says_no() -> None:
    rta.note_pending_trigger(CHAT, human(ALICE, super_user=True))
    rta.note_pending_trigger(CHAT, RoundTrigger(kind="timer"))
    rta.begin_round_triggers(CHAT)

    assert rta.current_round_speaker_is_super_user(CHAT) is False


def test_no_record_means_no() -> None:
    assert rta.current_round_speaker_is_super_user(CHAT) is False
    rta.begin_round_triggers(CHAT)
    assert rta.current_round_speaker_is_super_user(CHAT) is False


def test_the_flag_does_not_survive_into_the_next_round() -> None:
    rta.note_pending_trigger(CHAT, human(ALICE, super_user=True))
    rta.begin_round_triggers(CHAT)
    rta.clear_round_triggers(CHAT)

    rta.note_pending_trigger(CHAT, human(ALICE))
    rta.begin_round_triggers(CHAT)

    assert rta.current_round_speaker_is_super_user(CHAT) is False


def test_it_expires_with_the_speaker_record() -> None:
    moment = [1000.0]
    rta._clock = lambda: moment[0]  # noqa: SLF001 - 注入时钟
    rta.note_pending_trigger(CHAT, human(ALICE, super_user=True))
    rta.begin_round_triggers(CHAT)
    assert rta.current_round_speaker_is_super_user(CHAT) is True

    moment[0] += rta.SPEAKER_TTL_SECONDS + 1
    assert rta.current_round_speaker_is_super_user(CHAT) is False


def test_channels_do_not_share_the_flag() -> None:
    rta.note_pending_trigger(CHAT, human(ALICE, super_user=True))
    rta.note_pending_trigger(OTHER, human(ALICE))
    rta.begin_round_triggers(CHAT)
    rta.begin_round_triggers(OTHER)

    assert rta.current_round_speaker_is_super_user(CHAT) is True
    assert rta.current_round_speaker_is_super_user(OTHER) is False
