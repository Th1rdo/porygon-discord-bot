"""Chats privados (privado.py): nome do canal e escolha da categoria. `python3 tests/test_privado.py`."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import privado as p


def test_slug():
    assert p.slug("Kokichi Valk") == "kokichi-valk"
    assert p.slug("  João  D'Ávila! ") == "joão-dávila"
    assert p.slug("fogo_trovão") == "fogo-trovão"
    assert p.slug("🔥 Raikinho") == "🔥-raikinho"
    assert p.slug("???") == "privado" and p.slug("") == "privado"
    assert len(p.slug("x" * 300)) == 100


def test_categoria():
    cats = [(1, "🗺️ BRITÂNIA"), (2, "🛏️ QUARTOS"), (3, "Privados antigos")]
    assert p.escolher_categoria(cats, None) == 2            # QUARTOS com emoji
    assert p.escolher_categoria(cats, 3) == 3               # a guardada ganha
    assert p.escolher_categoria(cats, 99) == 2              # guardada apagada: volta a procurar
    assert p.escolher_categoria([(1, "MESA"), (5, "PRIVADOS")], None) == 5
    assert p.escolher_categoria([(1, "MESA")], None) is None


if __name__ == "__main__":
    n = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn(); n += 1
    print(f"ok: {n} testes")
