"""Chat de rolagem: num canal marcado com /chatderolagem, uma mensagem que é só dados é rolada, sem prefixo.

Aceita somas e subtrações de dados e números, com uma etiqueta opcional no fim:
    1d20 · d20 · 3d20 + 1d6 + 1d4 + 12 · 2d6-1 · 1d20+5 percepção
Uma mensagem que não é uma expressão de dados devolve None (o bot fica calado: no canal também se conversa).
Uma expressão fora dos limites dá ValueError com a mensagem para o jogador.

Sem discord.py nem rede: `python3 tests/test_rolagem.py`.
"""
from __future__ import annotations

import random
import re

MAX_DICE = 500        # dados no total, como o !roll
MAX_SIDES = 1000
MAX_TERMS = 20
MAX_NUM = 1_000_000
MAX_LEN = 200         # mensagens maiores nem são consideradas
LIMIT = 1900          # margem para o limite de 2000 do Discord

_TERM = r"(?:\d*[dD]\d+|\d+)"
_FULL = re.compile(
    rf"^\s*(?P<expr>[+-]?\s*{_TERM}(?:\s*[+-]\s*{_TERM})*)(?:\s+(?P<label>[^\W\d_].*?))?\s*$",
    re.UNICODE,
)
_PIECE = re.compile(r"([+-]?)\s*(?:(\d*)[dD](\d+)|(\d+))")


def parse(text: str):
    """[(sinal, n_dados|None, lados|valor)], etiqueta — ou None se não for uma rolagem."""
    if not text or len(text) > MAX_LEN:
        return None
    m = _FULL.match(text)
    if not m:
        return None
    label = (m.group("label") or "").strip() or None
    if label and re.match(r"^[dD]\d", label):   # "1d20 d6": dados soltos, não é etiqueta
        return None
    terms = []
    for sign, n, sides, num in _PIECE.findall(m.group("expr")):
        s = -1 if sign == "-" else 1
        terms.append((s, int(n or 1), int(sides)) if sides else (s, None, int(num)))
    if not any(n is not None for _, n, _ in terms):
        return None                               # "12" ou "3 + 4" é conversa, não rolagem
    return terms, label


def _check(terms) -> None:
    if len(terms) > MAX_TERMS:
        raise ValueError(f"Demasiados termos (máx. {MAX_TERMS}).")
    if sum(n for _, n, _ in terms if n is not None) > MAX_DICE:
        raise ValueError(f"Demasiados dados (máx. {MAX_DICE} no total).")
    for _, n, v in terms:
        if n is None:
            if v > MAX_NUM:
                raise ValueError(f"Número demasiado grande (máx. {MAX_NUM}).")
        elif n < 1:
            raise ValueError("Cada termo precisa de pelo menos 1 dado.")
        elif not 2 <= v <= MAX_SIDES:
            raise ValueError(f"Lados inválidos (2–{MAX_SIDES}).")


def _spec(terms) -> str:
    out = []
    for i, (s, n, v) in enumerate(terms):
        t = f"{n}d{v}" if n is not None else str(v)
        out.append(("-" + t if s < 0 else t) if i == 0 else f"{'-' if s < 0 else '+'} {t}")
    return " ".join(out)


def roll(text: str, rng: random.Random | None = None) -> str | None:
    """A mensagem de resposta, ou None se o texto não for uma rolagem."""
    parsed = parse(text)
    if parsed is None:
        return None
    terms, label = parsed
    _check(terms)
    rng = rng or random
    total, shown, short = 0, [], []
    for i, (s, n, v) in enumerate(terms):
        op = ("- " if s < 0 else "") if i == 0 else ("- " if s < 0 else "+ ")
        if n is None:
            total += s * v
            shown.append(f"{op}{v}")
            short.append(f"{op}{v}")
        else:
            rolls = [rng.randint(1, v) for _ in range(n)]
            total += s * sum(rolls)
            shown.append(f"{op}`[{', '.join(map(str, rolls))}]`")
            short.append(f"{op}`[{n}d{v} = {sum(rolls)}]`")
    head = (f"**{label}** " if label else "") + f"`[{_spec(terms)}]`"
    msg = f"{head} Rolagem: {' '.join(shown)} Resultado: {total}"
    if len(msg) > LIMIT:                          # muitos dados: mostra a soma de cada termo
        msg = f"{head} Rolagem: {' '.join(short)} Resultado: {total}"
    return msg
