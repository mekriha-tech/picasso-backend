import random

import pytest

from app.services import rs_code


def test_clean_word_decodes_with_no_corrections():
    data = bytes(range(1, 8))
    word = rs_code.encode(data, 6)
    assert len(word) == 13 and word[:7] == data
    assert rs_code.decode(word, 6) == (data, 0)


@pytest.mark.parametrize("errors", [1, 2, 3])
def test_up_to_three_wrong_bytes_are_corrected(errors):
    rng = random.Random(errors)
    for _ in range(60):
        data = bytes(rng.randrange(256) for _ in range(7))
        word = bytearray(rs_code.encode(data, 6))
        for pos in rng.sample(range(13), errors):
            word[pos] ^= rng.randrange(1, 256)
        assert rs_code.decode(bytes(word), 6) == (data, errors)


def test_a_limit_below_the_code_limit_rejects_heavier_damage():
    word = bytearray(rs_code.encode(b"abcdefg", 6))
    word[0] ^= 1
    word[5] ^= 7
    word[9] ^= 3
    with pytest.raises(rs_code.RSDecodeError):
        rs_code.decode(bytes(word), 6, max_errors=2)


def test_too_much_damage_is_rejected_or_never_returns_wrong_data_as_clean():
    rng = random.Random(9)
    accepted_wrong = 0
    for _ in range(400):
        data = bytes(rng.randrange(256) for _ in range(7))
        word = bytearray(rs_code.encode(data, 6))
        for pos in rng.sample(range(13), 5):
            word[pos] ^= rng.randrange(1, 256)
        try:
            out, _ = rs_code.decode(bytes(word), 6)
        except rs_code.RSDecodeError:
            continue
        accepted_wrong += out != data
    assert accepted_wrong <= 2  # a heavily damaged word may land near another codeword, very rarely
