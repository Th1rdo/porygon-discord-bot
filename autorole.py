"""Autorole: /autorole <cargo> marca (ou desmarca) um cargo que o Ajudante dá a quem entra no servidor.
Aqui fica só a parte sem Discord: ligar/desligar na lista e porque é que um cargo não pode ser dado.

Sem discord.py nem rede: `python3 tests/test_autorole.py`.
"""
from __future__ import annotations


def alternar(lista: list[str], cargo_id: int) -> tuple[list[str], bool]:
    """A lista nova e se o cargo ficou ligado."""
    cid = str(cargo_id)
    if cid in lista:
        return [x for x in lista if x != cid], False
    return lista + [cid], True


def impedimento(*, posicao: int, posicao_do_bot: int, gerido: bool, everyone: bool) -> str | None:
    """Porque é que o bot não consegue dar este cargo, ou None se consegue."""
    if everyone:
        return "Toda a gente já tem o @everyone."
    if gerido:
        return "É um cargo de bot/integração: o Discord não deixa dá-lo a ninguém."
    if posicao >= posicao_do_bot:
        return ("Está acima (ou ao nível) do cargo mais alto do Ajudante. Em *Definições do servidor → Cargos*, "
                "arrasta o cargo do Ajudante para cima deste.")
    return None
