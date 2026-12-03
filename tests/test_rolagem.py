"""Chat de rolagem (rolagem.py): o que rola, o que fica calado, limites e o texto da resposta.
Sem Discord, sem rede: `python3 tests/test_rolagem.py`.
"""
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import rolagem as r


def test_rola_os_exemplos():
    for t in ("1d20", "d20", "3d20", "3d20 + 1d6 + 1d4 + 12", "2d6-1", "1D20+5", "  1d20  ", "-1d4 + 10", "1d20 + 1d20"):
        assert r.parse(t) is not None, t


def test_conversa_fica_calada():
    for t in ("", "olá", "12", "3 + 4", "rolei 1d20 ontem", "1d20+", "1d20 d6", "1d20+5percepção",
              "x" * 300):
        assert r.parse(t) is None, t


def test_etiqueta():
    terms, label = r.parse("1d20+5 percepção")
    assert label == "percepção" and terms == [(1, 1, 20), (1, None, 5)]
    msg = r.roll("1d20+5 percepção", random.Random(1))
    assert msg.startswith("**percepção** `[1d20 + 5]` Rolagem: ")


def test_termos_e_total():
    terms, _ = r.parse("3d20 + 1d6 + 1d4 + 12")
    assert terms == [(1, 3, 20), (1, 1, 6), (1, 1, 4), (1, None, 12)]
    rng = random.Random(42)
    msg = r.roll("3d20 + 1d6 + 1d4 + 12", rng)
    rng = random.Random(42)
    a = [rng.randint(1, 20) for _ in range(3)]; b = rng.randint(1, 6); c = rng.randint(1, 4)
    assert msg == (f"`[3d20 + 1d6 + 1d4 + 12]` Rolagem: `[{', '.join(map(str, a))}]` + `[{b}]` + `[{c}]` + 12 "
                   f"Resultado: {sum(a) + b + c + 12}")


def test_subtracao_e_numero_de_varios_digitos():
    terms, _ = r.parse("2d6 - 1d4 - 15")
    assert terms == [(1, 2, 6), (-1, 1, 4), (-1, None, 15)]
    msg = r.roll("10 + 1d1000", random.Random(0))  # 10 é dez, não "1" e "0"
    assert msg.startswith("`[10 + 1d1000]`")


def test_igual_ao_roll_antigo_para_um_dado():
    msg = r.roll("1d20", random.Random(3))
    v = random.Random(3).randint(1, 20)
    assert msg == f"`[1d20]` Rolagem: `[{v}]` Resultado: {v}"


def test_limites():
    for t, frag in (("501d6", "Demasiados dados"), ("1d1", "Lados"), ("1d5000", "Lados"), ("0d6", "pelo menos 1")):
        try:
            r.roll(t)
        except ValueError as e:
            assert frag in str(e), (t, e)
        else:
            raise AssertionError(t)


def test_mensagem_grande_resume():
    msg = r.roll("500d1000")
    assert len(msg) <= 2000 and "500d1000 = " in msg


if __name__ == "__main__":
    n = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn(); n += 1
    print(f"ok: {n} testes")
