from app.modules.chats.service import _stream_pieces


def test_pieces_rejoin_to_exact_text() -> None:
    text = "Namaste Ramesh,\n\n1. Check leaves  early.\n• Spray only if needed."
    pieces = _stream_pieces(text)
    assert len(pieces) > 1
    assert "".join(pieces) == text


def test_empty_and_short_text() -> None:
    assert _stream_pieces("") == []
    assert _stream_pieces("Hi") == ["Hi"]
