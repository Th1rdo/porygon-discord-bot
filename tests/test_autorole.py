"""Autorole (autorole.py): ligar/desligar e o que impede o bot de dar um cargo. `python3 tests/test_autorole.py`."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import autorole as a


def test_alternar():
    l, on = a.alternar([], 5)
    assert l == ["5"] and on
    l, on = a.alternar(l, 7)
    assert l == ["5", "7"] and on
    l, on = a.alternar(l, 5)
    assert l == ["7"] and not on


def test_impedimento():
    assert a.impedimento(posicao=3, posicao_do_bot=12, gerido=False, everyone=False) is None
    assert "acima" in a.impedimento(posicao=12, posicao_do_bot=12, gerido=False, everyone=False)
    assert "acima" in a.impedimento(posicao=13, posicao_do_bot=12, gerido=False, everyone=False)
    assert "bot" in a.impedimento(posicao=1, posicao_do_bot=12, gerido=True, everyone=False)
    assert "everyone" in a.impedimento(posicao=0, posicao_do_bot=12, gerido=False, everyone=True)


if __name__ == "__main__":
    n = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn(); n += 1
    print(f"ok: {n} testes")
