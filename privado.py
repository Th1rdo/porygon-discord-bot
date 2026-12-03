"""Chats privados: /criarprivado cria um canal que só o jogador (e os admins) veem; /addprivado e /removerprivado
põem e tiram pessoas (amigos, contas alternativas). Aqui fica só a parte sem Discord: o nome do canal e a categoria.

Sem discord.py nem rede: `python3 tests/test_privado.py`.
"""
from __future__ import annotations

import re

_PROIBIDOS = re.compile(r"[!\"#$%&'()*+,./:;<=>?@\[\\\]^`{|}~]")


def slug(nome: str) -> str:
    """O nome como o Discord o guarda num canal de texto: minúsculas, sem espaços nem pontuação."""
    s = _PROIBIDOS.sub("", (nome or "").strip().lower())
    s = re.sub(r"[\s_-]+", "-", s).strip("-")
    return s[:100] or "privado"


def escolher_categoria(categorias: list[tuple[int, str]], guardada: int | None) -> int | None:
    """A categoria dos privados: a que ficou guardada; senão uma chamada QUARTOS/PRIVADOS (com ou sem emoji);
    senão nenhuma (o canal fica solto no topo do servidor)."""
    ids = {cid for cid, _ in categorias}
    if guardada in ids:
        return guardada
    for palavra in ("quarto", "privad"):
        for cid, nome in categorias:
            if palavra in nome.casefold():
                return cid
    return None
