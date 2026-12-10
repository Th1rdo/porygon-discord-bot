# Porygon 🤖

Bot de Discord para as campanhas de TTRPG — dados, missões, countdowns e agendamento de sessões com confirmação de presença.

- **Código:** um único ficheiro, [`bot.py`](bot.py)
- **Prefixo:** `!` (a maioria dos comandos também existe como slash command `/`)
- **Hosting:** Railway (deploy automático a cada push para `main`)

> Este README é documentação viva — quando adicionares/alterares funcionalidades, atualiza-o no mesmo commit.

---

## Índice

1. [Funcionalidades](#funcionalidades)
   - [🎲 Roll (dados)](#-roll-dados)
   - [🎬 Mission (media)](#-mission-media)
   - [⏳ Countdown](#-countdown)
   - [🗓️ Sessões (agendamento + confirmações)](#️-sessões-agendamento--confirmações)
   - [🕵️ Ficha Paranormal (convite para o site)](#️-ficha-paranormal-convite-para-o-site)
   - [🎲 Rolagens da ficha → Discord](#-rolagens-da-ficha--discord)
   - [⚙️ Config por servidor](#️-config-por-servidor)
   - [🔊 Som (canal de voz) e visitas agendadas](#-som-canal-de-voz-e-visitas-agendadas)
   - [🔎 Consulta (comando reencaminhado)](#-consulta-comando-reencaminhado)
   - [🌐 Webhook HTTP](#-webhook-http)
2. [Persistência de dados](#persistência-de-dados)
3. [Hosting e deploy (Railway)](#hosting-e-deploy-railway)
4. [Desenvolvimento local](#desenvolvimento-local)

---

## Funcionalidades

### 🎲 Roll (dados)

Rola dados no formato `NdS [+/- mod]`.

| Comando | Exemplo | Descrição |
|---|---|---|
| `!roll <expr>` | `!roll 6d6 + 2` | Rola dados (máx. 500 dados, 1000 lados) |
| `/roll <expr>` | `/roll 3d20` | Versão slash |

Resposta: `` `[6d6 + 2]` Rolagem: `[3, 5, 1, 6, 2, 4]` Resultado: 23 ``.
Mensagens acima do limite do Discord são divididas automaticamente.

#### Chat de rolagem (dados sem prefixo)

`/chatderolagem [canal]` (só admins/gestores) marca o canal — ou o atual — como **chat de rolagem**; correr de novo desmarca.
Lá, e nos tópicos dele, uma mensagem que é **só dados** é rolada e respondida; tudo o resto é conversa e o bot fica calado.

| Escreves | Resposta |
|---|---|
| `1d20` · `d20` | `` `[1d20]` Rolagem: `[14]` Resultado: 14 `` |
| `3d20 + 1d6 + 1d4 + 12` | `` `[3d20 + 1d6 + 1d4 + 12]` Rolagem: `[3, 11, 4]` + `[6]` + `[1]` + 12 Resultado: 37 `` |
| `2d6-1` | `` `[2d6 - 1]` Rolagem: `[1, 6]` - 1 Resultado: 6 `` |
| `1d20+5 percepção` | `` **percepção** `[1d20 + 5]` Rolagem: `[12]` + 5 Resultado: 17 `` |

Limites: 500 dados no total, 2–1000 lados, 20 termos, mensagens até 200 caracteres. Com muitos dados mostra a soma de cada termo.
Os canais ficam em `guild_config.json` (`chats_rolagem`). `!config disable roll` cala também o chat de rolagem.
Código em `rolagem.py` (sem discord.py); testes: `python3 tests/test_rolagem.py`.

### 🔒 Chats privados

Só gestores (*Manage Server*). Lógica sem Discord em `privado.py` (testes: `python3 tests/test_privado.py`).

| Comando | O que faz |
|---|---|
| `/criarprivado <pessoa> [nome] [categoria]` | Cria um canal que só essa pessoa e os admins veem (e quem o criou, se não for admin, e quem a categoria deixa ver: o canal parte das permissões da categoria), com uma mensagem a chamá-la. Nome por omissão: o da pessoa. Categoria: a escolhida da última vez (guardada em `categoria_privados`), senão uma com QUARTOS/PRIVADOS no nome, senão nenhuma. Se o canal já existe, só lhe dá acesso. |
| `/addprivado <pessoa> [canal]` | Dá acesso a mais alguém (outro jogador, uma conta alternativa). Por omissão, o canal onde se escreve. |
| `/removerprivado <pessoa> [canal]` | Tira o acesso. |

### 🎫 Autorole

Só gestores. `/autorole <cargo>` liga (ou desliga) um cargo; `/autorole` sem nada mostra a lista. Quem entra no servidor (pessoas, não bots) recebe todos os cargos ligados. Guardado em `autoroles` na config do servidor. Recusa cargos acima do cargo mais alto do Ajudante, cargos de bots e o @everyone. Precisa do *Server Members Intent* (ligado no Developer Portal; `intents.members = True`). Lógica em `autorole.py` (testes: `python3 tests/test_autorole.py`).

### 🎬 Mission (media)

Envia ficheiros de `media/` pelo ID.

| Comando | Exemplo | Descrição |
|---|---|---|
| `!mission <id>` / `/mission <id>` | `!mission 001` | Envia `media/mission001.mp4` (aceita `1`, `01`, `001`; prefere `.mp4` se houver vários) |

Para adicionar uma missão: mete o ficheiro em `media/` com o nome `missionXXX.<ext>` e faz commit.

### ⏳ Countdown

Temporizador que **edita a mensagem a cada segundo** até chegar a zero. **Um por servidor** — iniciar um novo substitui o ativo. O tempo restante é recalculado pelo relógio real, por isso não atrasa mesmo que o Discord demore a aceitar edições.

| Comando | Descrição |
|---|---|
| `!countdown` | Mostra a ajuda (handout) |
| `!countdown <tempo> [legenda]` | Inicia (ex.: `!countdown 1h30m Início do evento`) |
| `!countdown stop` / `!countdownstop` | Para o countdown ativo |
| `/countdown <tempo> [legenda]` / `/countdown_stop` | Versões slash |

Formatos de tempo: `90` (segundos), `90s`, `5m`, `1h30m`, `mm:ss`, `hh:mm:ss`. Máximo 24h.

> ⚠️ O countdown vive em memória — um redeploy/restart a meio mata-o (a mensagem fica parada).

### 🗓️ Sessões (agendamento + confirmações)

O sistema para resolver o problema de "malta que não aparece". Todos os comandos de sessão são **só para admins/gestores** (permissão *Manage Server*) e só slash commands. Uma sessão ativa por servidor.

#### Setup (uma vez)

| Comando | Descrição |
|---|---|
| `/session_setup [role] [timezone] [remind_hours_before]` | Role a pingar (ex.: @Sobreviventes), fuso horário (default `Europe/Lisbon`), horas antes para o lembrete (default 24h) |
| `/session_player <player> [personal_channel]` | Regista um jogador e o seu chat pessoal (para os nudges) |
| `/session_player_remove <player>` | Remove um jogador |
| `/session_players` | Lista os jogadores registados |

#### Criar uma sessão

Dois estilos, conforme a fase:

**`/session_propose`** — data ainda em cima da mesa, pede compromisso:

```
/session_propose title:Ferro Podre when:2026-09-05 21:00 deadline:2026-09-01 20:00
```

Publica a mensagem de proposta ("Respondam com ✅ se conseguem comprometer-se…"), já com as reações ✅/❌ adicionadas. Se não deres `deadline`, fica **2 dias antes** da sessão.

**`/session_announce`** — data já decidida, mensagem de hype:

```
/session_announce title:Ferro Podre chapter:Sessão 08, Capítulo II subtitle:Hora de começar a pensar em um novo plano. when:2026-09-05 21:00
```

Produz o formato clássico:

> ## "Ferro Podre" - Sessão 08, Capítulo II
> > ***Hora de começar a pensar em um novo plano.***
> > ### 5 de setembro de 2026 21:00
> > daqui a 8 dias
>
> @Sobreviventes

Formatos aceites no `when`/`deadline`: `AAAA-MM-DD HH:MM` (no fuso do servidor), `DD/MM/AAAA HH:MM`, timestamp Unix, ou um `<t:...:F>` colado do Hammertime.

#### O que acontece automaticamente

Um loop corre a cada 30s e dispara, por ordem:

| Momento | Ação |
|---|---|
| **Deadline** (só `propose`) | Publica o resumo no canal (✅ confirmados / ❌ não podem / ❓ sem resposta) **e manda nudge no chat pessoal de cada jogador sem resposta**, com link direto para reagir |
| **X horas antes** (default 24h) | Lembrete no canal com a lista de confirmados; quem ainda não respondeu é mencionado com "deem sinal!" |
| **À hora da sessão** | "🎲 É HOJE!" com ping |
| **3h depois** | Mensagem de fecho e a sessão ativa é limpa (podes marcar a próxima) |

As confirmações são lidas **das reações da mensagem original** (✅/❌), comparadas com os jogadores registados. Se alguém reagir com ambas, o ✅ ganha.

#### Gerir

| Comando | Descrição |
|---|---|
| `/session_status` | Vê quem confirmou/não confirmou (só tu vês) |
| `/session_cancel` | Cancela/limpa a sessão ativa |

### 🕵️ Ficha Paranormal (convite para o site)

Qualquer pessoa no servidor pode liberar **o seu** e-mail no site da ficha ([ordemcodex.xyz](https://ordemcodex.xyz)), que é só para convidados.

| Comando | Descrição |
|---|---|
| `/ficha_convite <email>` | Põe o e-mail na lista de convidados. Resposta **só para quem usou** (ephemeral). Um e-mail por conta do Discord |
| `/ficha_ligar <codigo>` | Liga uma ficha do site a este canal (o código aparece na ficha, em **Ligar a um canal**). Ver [Ligar a ficha a um canal](#ligar-a-ficha-a-um-canal-ficha_ligar) |
| `/ficha_canal_padrao [canal]` | 🔒 Dono do bot: canal das fichas que não estão ligadas a nenhum |

Como funciona: o bot chama a função `ficha_paranormal.invite_from_discord` no Supabase do site (projeto hub
`zktdrataxwkfrdjdkrsl`) com a chave *publishable* (pública). A função só sabe **acrescentar** convites, confere o
segredo `FICHA_INVITE_SECRET` (na base fica só o hash SHA-256, tabela `ficha_paranormal.integration_secrets`) e
guarda o `discord_user_id` — se a pessoa já liberou outro e-mail, recusa e manda falar com o Tiago.
Desligar num servidor: `/config disable ficha`.

Só funciona **dentro de servidores** (não em DM). Se a resposta disser que o e-mail já tem conta, manda entrar com a
senha (ou "Esqueci a senha"); senão, criar a senha. Trocar o e-mail de alguém = o Tiago apaga a linha em
`ficha_paranormal.allowed_emails`.

Variáveis: `FICHA_INVITE_SECRET` (obrigatória para a função), `FICHA_GUILD_IDS` (opcional — IDs de servidor separados
por vírgula; vazio = qualquer servidor onde o bot está), `FICHA_SUPABASE_URL` / `FICHA_SUPABASE_KEY` (opcionais).
Trocar o segredo: gerar um novo, pôr o hash com `update ficha_paranormal.integration_secrets set secret_hash =
encode(extensions.digest('<novo>', 'sha256'), 'hex') where name = 'discord_bot';` e atualizar a variável no Railway.

### 🎲 Rolagens da ficha → Discord

Quando um jogador rola algo na ficha ([ordemcodex.xyz](https://ordemcodex.xyz)), o site manda a rolagem ao bot e o
bot publica um embed compacto no **canal ligado àquela ficha** (ver [Ligar a ficha a um canal](#ligar-a-ficha-a-um-canal-ficha_ligar)),
ou, se a ficha não está ligada, no canal padrão (`/ficha_canal_padrao`, só o dono do bot) ou em `FICHA_ROLL_CHANNEL_ID`.
**Não há segredo no browser**: o site envia o *access token* do Supabase do jogador e o bot
confirma-o no servidor.

**`POST /webhook/ficha-roll`**

```http
POST /webhook/ficha-roll
Authorization: Bearer <access_token da sessão Supabase do jogador>
Content-Type: application/json

{
  "agent": "Joui",                 // obrigatório, texto
  "title": "Luta",                 // obrigatório, texto
  "kind": "pericia",               // atributo | pericia | ataque | ritual | livre
  "notation": "2d20kh1+5",         // opcional — aparece em `código`
  "dice": "[18, 7]",               // opcional — dados rolados
  "total": 23,                     // número (opcional se houver attack/damage)
  "attack": { "total": 25, "critical": 1, "info": "margem 19" },   // opcional; critical: -1 falha, 0, 1 crítico
  "damage": { "total": 14, "breakdown": "1d8+3 [5] +6" },          // opcional
  "extra": "texto livre",          // opcional
  "sheet": "<uuid da ficha>"       // opcional — escolhe o canal ligado a esta ficha (campo antigo `channel` é ignorado)
}
```

Regras: corpo ≤ **4 KB** (senão `413`); textos numa linha só e cortados a **200** caracteres (com `…`); números
finitos com |n| ≤ 1 000 000; tem de haver `total`, `attack` ou `damage`; campos desconhecidos são ignorados.
Todo o texto do jogador é **escapado** (markdown) e o embed vai com `allowed_mentions=none` (nunca pinga ninguém).

Respostas (JSON):

| Status | Corpo | Quando |
|---|---|---|
| `200` | `{"ok": true, "message_id": "…", "channel_id": "…"}` | Publicado |
| `400` | `{"ok": false, "error": "invalid_json"}` / `{"ok": false, "error": "invalid_payload", "detail": "…"}` | Corpo inválido |
| `401` | `{"ok": false, "error": "unauthorized"}` | Sem `Authorization: Bearer`, token inválido/expirado |
| `403` | `{"ok": false, "error": "not_allowed"}` | Conta válida mas fora da lista de convidados |
| `413` | `{"ok": false, "error": "payload_too_large"}` | Corpo > 4 KB |
| `429` | `{"ok": false, "error": "rate_limited", "retry_after": <segundos inteiros>}` + header `Retry-After` (mesmo valor) | > 8 rolagens / 10 s por conta; ou verificações de token novas acima de 30 / min por IP **ou** 120 / min no total |
| `403` | `{"ok": false, "error": "channel_not_allowed"}` | A ficha está ligada a um canal onde quem a ligou (ou o bot) já não pode escrever — nada é publicado |
| `502` | `{"ok": false, "error": "discord_error"}` | O Discord recusou o envio |
| `503` | `{"ok": false, "error": "auth_unavailable" \| "channel_unavailable" \| "disabled"}` | Supabase em baixo / canal inacessível / `ficha_roll` desligada no servidor do canal |

Como autentica: `GET {FICHA_SUPABASE_URL}/auth/v1/user` (com `apikey` + o Bearer) tem de dar 200 **e**
`POST /rest/v1/rpc/am_i_allowed` (header `Content-Profile: ficha_paranormal`, mesmo Bearer) tem de devolver `true`.
As duas chamadas correm em paralelo; o resultado positivo fica em cache **5 min** por token (só o hash SHA-256 do
token, e nunca além do `exp` do JWT) e um token recusado (401) fica em cache negativa **60 s**. Verificações novas no
Supabase têm dois limites: **30/min por IP** (IP = `X-Real-IP` ou o hop **mais à direita** do `X-Forwarded-For`,
nunca o da esquerda, que o cliente controla) e um **teto global de 120/min** que não depende de headers — mesmo
com IPs falsificados ninguém martela o Supabase através do bot.

CORS desta rota: só `https://ordemcodex.xyz`, `https://www.ordemcodex.xyz`,
`https://ficha-paranormal-preview-production.up.railway.app` e `http://localhost:5184` (dev), com
`Authorization` permitido (as outras rotas continuam com `*`). No arranque o bot só **regista nos logs** se o canal
existe e se tem `send_messages` / `embed_links` (procura `ficha-roll:` nos logs) — não publica nada.
Desligar só as rolagens: `/config disable ficha_roll` no servidor do canal (responde `503 disabled`); a função
`ficha` (convites) é independente. Se o envio falhar com *Forbidden*/*Not Found*, o bot esquece o canal em cache e
volta a resolvê-lo no pedido seguinte (repor a permissão/canal não precisa de restart).

#### Fichas do `/dds` (palavra-chave, sem conta)

As fichas de [ordemcodex.xyz/dds](https://ordemcodex.xyz/dds) não têm conta no site: mandam
`Authorization: DDS <palavra-chave>` (até 64 caracteres imprimíveis) na mesma rota e com o mesmo corpo. O bot
confirma a palavra com `POST /rest/v1/rpc/dds_enter` (`{"p_key": …}`, chave anon, `Content-Profile: ficha_paranormal`),
que devolve o id da personagem ou `null` (→ `401`). Cache de **5 min** (só o hash SHA-256 da palavra), cache negativa
de **60 s**, os mesmos limites de verificações novas por IP e global, e **8 rolagens / 10 s por personagem**.
Publica sempre em `DDS_ROLL_CHANNEL_ID` (padrão: o #rolagens da AKRASIA); `sheet` e `/ficha_ligar` não contam aqui.
Mesmas respostas e erros da tabela acima. A palavra nunca aparece nos logs (só `dds character=<id>`).

#### Ligar a ficha a um canal (`/ficha_ligar`)

Cada ficha rola no canal da sua mesa. Na ficha, **Ligar a um canal** pede um código ao bot; no canal da mesa, quem
joga envia `/ficha_ligar codigo:XXXXXX`. O bot confirma que essa pessoa e o próprio bot podem escrever ali, guarda a
ligação e responde **no canal** (público, sem pingar ninguém) qual personagem passou a rolar ali. Os erros são só
para quem correu o comando.

- Código: 6 caracteres sem I/O/0/1, vale **10 min**, serve uma vez, só em memória (um restart apaga os pendentes).
  Um código novo para a mesma ficha substitui o anterior. No máximo 10 pendentes por conta e 2000 no total.
- Códigos errados: 5 / 60 s por pessoa no Discord.
- Ligações em `guild_config.json` → `ficha_roll.sheets[<uid do Supabase>][<uuid da ficha>] = {channel, guild, by, at}`
  (máx. 100 por conta). A cada rolagem o bot verifica de novo se `by` e o bot ainda podem escrever no canal; se não,
  `403 channel_not_allowed`. Falha passageira do Discord → `503 channel_unavailable`.
- Desligar: na própria ficha (**Desligar**).

**`POST /webhook/ficha-link`** — mesmo Bearer, mesmas origens, corpo ≤ 1 KB, 30 pedidos / 60 s por conta.
Corpo `{"action": "code" | "status" | "unlink", "sheet": "<uuid>", "name"?: "<personagem>"}`:

| `action` | Resposta `200` |
|---|---|
| `code` | `{"ok": true, "code": "7KQ2M9", "expires_in": 600}` (`503 busy` se há códigos demais) |
| `status` | `{"ok": true, "linked": {id, name, guild, usable} \| null, "pending": bool, "default": {id, name, guild} \| null}` |
| `unlink` | igual a `status`, com `linked: null` |

Variáveis: `FICHA_ROLL_CHANNEL_ID` (default `1165819468354687066`), `FICHA_ROLL_ORIGINS` (opcional — substitui a
lista de origens, separadas por vírgula), mais `FICHA_SUPABASE_URL` / `FICHA_SUPABASE_KEY` (as mesmas do convite).

### ⚙️ Config por servidor

Liga/desliga funções por servidor — útil quando outro bot usa o mesmo prefixo `!`. Só admins/gestores.

| Comando | Descrição |
|---|---|
| `!config` / `/config` | Mostra o estado das funções e a ajuda |
| `!config disable <função>` | Desliga (`roll`, `mission`, `countdown`, `ficha` = `/ficha_convite`, `ficha_roll` = rolagens do site) |
| `!config enable <função>` | Volta a ligar |

Com uma função desligada: o comando `!` fica **em silêncio total** (o outro bot pode responder); o comando `/` responde só a ti a dizer que está desativada.

### 📨 Send Message (falar pelo bot)

Só para admins/gestores. O bot envia a mensagem como se fosse ele a falar.

| Comando | Descrição |
|---|---|
| `/send_message <canal>` | **Sem** mensagem: abre um formulário com caixa de texto multilinha (Enter = linha nova) |
| `/send_message <canal> <mensagem>` | Com mensagem inline: envia direto (escreve `\n` para quebras de linha) |
| `!send_message <channel_id> <mensagem>` | Versão prefixo — aceita mensagens multilinha e `#canal` ou ID |

### 📬 Ajuda e Manual

| Comando | Descrição |
|---|---|
| `!ajuda` / `/ajuda` | Lista compacta de comandos por categoria (estilo Avrae). A versão slash responde só a ti |
| `!manual` / `/manual` | A mesma lista, mas enviada por DM (reage 📬 quando envia) |

O texto vive em `AJUDA_TEXT` no `bot.py` — ao adicionar um comando novo, acrescenta-o lá (e aqui). O `!help` embutido do discord.py está **desativado** para não entrar em conflito com outros bots (ex.: Avrae).

### 🔊 Som (canal de voz) e visitas agendadas

O Ajudante toca música, fitas e efeitos num canal de voz, comandado do telemóvel (`som.py`, página em `GET /som`).
Os ficheiros, `cues.json` (as deixas) e `config.json` (canal, volumes, visitas) vivem em `DATA_DIR/som/`, nunca no repo.
Todas as rotas menos a página pedem `Authorization: Bearer <SOM_TOKEN>` (ou `WEBHOOK_TOKEN`).

| Rota | Descrição |
|---|---|
| `GET /som/state` | O que está a tocar, volumes, canal, deixas |
| `POST /som/cmd` | `{"action": play\|stop\|break\|next\|fade_all\|silence\|volume\|nudge\|join\|leave, ...}` |
| `PUT /som/files/{nome}` | Carregar um ficheiro de som (corpo cru) |
| `PUT /som/cues` | Substituir a lista de deixas |
| `GET /som/visita` | Configuração e estado da visita agendada (dia de hoje decidido?, visita em curso?, hora de saída) |
| `PUT /som/visita` | Validar e substituir a configuração da visita (erros → 400 com a lista) |
| `POST /som/visita/agora` | `{"minutes": n}` (1–30): visita de teste já, por n minutos. Não gasta a visita do dia. 409 se o som estiver em uso |

#### Visitas agendadas (`visita.py`)

Uma vez por dia, a uma hora marcada, o Ajudante entra sozinho num canal de voz, toca uma deixa (em loop) e sai a uma
hora sorteada dentro de uma janela. Não escreve nada nem muda o estado do bot. Configuração em `config.json` → `"visita"`:

```json
{"enabled": true, "channel_id": "123456789012345678", "cue": "ambiente",
 "start": "22:30", "leave_between": ["22:45", "23:00"], "tz": "Europe/Lisbon", "days": ["fri", "sat"]}
```

| Campo | Default | |
|---|---|---|
| `enabled` | `false` | Liga o agendamento (a visita de teste funciona mesmo desligado) |
| `channel_id` | — | Canal de voz (obrigatório para ligar) |
| `cue` | — | Id de uma deixa em `cues.json` (obrigatório para ligar). Convém `"loop": true` |
| `cue_resume` | = `cue` | Deixa tocada quando a visita retoma depois de um reinício a meio (ex.: a mesma deixa sem um momento único, para não o repetir) |
| `start` | `"22:30"` | Hora de entrada, no fuso `tz` (com hora de verão) |
| `leave_between` | `["22:45","23:00"]` | Janela da saída; tem de ser `start < início <= fim`, no mesmo dia |
| `tz` | `"Europe/Lisbon"` | Fuso IANA |
| `days` | todos | Lista de dias: `0`–`6` (segunda = 0) ou `mon`…`sun` |

Comportamento (um tick a cada ~20 s):

- **Som em uso → o dia é saltado.** Se à hora de entrada a Station já estiver num canal (uma sessão), não há visita
  nesse dia (`last_outcome: "busy"` e uma linha no log). Se o bot só ficar pronto depois do início da janela de saída,
  o dia fica `"missed"`. Um dia nunca tem duas visitas.
- **Alguém pega no som → a visita acaba em silêncio.** Entrar noutro canal, tocar outra deixa ou `leave` (também
  durante o fade de saída): a visita deixa de mandar. Não sai do canal, não mexe em volumes nem no que foi posto a
  tocar; só a deixa da visita é retirada (fade de 3 s), para não ficar a tocar por baixo.
- **Calar a deixa não é pegar no som.** `stop`/`silence`/`fade_all` na deixa da visita: ela não volta a tocar (nem
  depois de um reinício), mas a visita sai do canal à hora marcada como sempre.
- **Reinícios.** O estado vive em `config.json` → `"visita_state"`. Se o bot reiniciar a meio, o watchdog volta ao
  canal e a visita retoma a deixa até à hora de saída; se já passou da hora, sai logo.
- **Quem entra.** Se `VISITA_NOTIFY_WEBHOOK` (URL de um webhook do Discord) estiver definida, cada pessoa (não bots)
  que entrar no canal durante uma visita gera um aviso, uma vez por pessoa e visita:
  `👂 <nome> entrou em <canal> durante a visita (hh:mm)`, com menções desligadas e markdown escapado.
  Usa o intent `voice_states` (vem em `Intents.default()`).

### 🔎 Consulta (comando reencaminhado)

`/consulta pedido:<texto>` passa o pedido a um serviço HTTP externo e mostra a resposta **só a quem pediu**
(efémera). O bot não sabe nada dos pedidos: quem responde é o serviço (`consulta.py`).

| Env var | |
|---|---|
| `CONSULTA_URL` | Endpoint do serviço (tem de ser `https://…`; senão o comando não é registado) |
| `CONSULTA_TOKEN` | Segredo partilhado, enviado em `Authorization: Bearer …` |

Sem **as duas** o comando não é registado (não aparece no Discord).

- **Pedido:** `POST CONSULTA_URL` com `{"user_id", "display_name", "guild_id", "channel_id", "pedido"}` (ids como
  texto; `guild_id` é `null` em DM), timeout 8 s, sem seguir redirects.
- **Resposta esperada:** `200` com `{"content": "…", "link"?: {"label": "…", "url": "https://…"}}`. `content` tem
  1–2000 chars; o `link` (label ≤80, `https://` no mesmo host de `CONSULTA_URL`) aparece como botão de link. Menções desligadas.
- **Erros** (rede, timeout, status ≠ 200, JSON inválido): quem pediu vê "Serviço indisponível. Tente mais tarde." e
  o motivo fica no log (sem o token).
- **Limite:** 5 consultas por minuto por pessoa.

Testes: `python tests/test_consulta.py` (serviço aiohttp local e interação falsa, sem Discord).

### 🌐 Webhook HTTP

Servidor aiohttp na porta `PORT` (default 8080) para disparar rolls de fora do Discord.

| Endpoint | Body (JSON) | Descrição |
|---|---|---|
| `POST /webhook/roll` | `{"token", "channel_id", "expression", "message"?}` | Rola dados num canal |
| `POST /webhook/rollmessage` | `{"token", "channel_id", "expression", "message"}` | Roll com cabeçalho |
| `POST /webhook/broadcast` | `{"token", "channel_ids": [..], "content", "files"?: [{"url", "filename"}]}` | Envia a mesma mensagem a vários canais (máx. 10, conteúdo ≤2000 chars). `files` (opcional, máx. 4): o bot descarrega cada URL (`https`; `http://localhost` / `127.0.0.1` só com `BROADCAST_ALLOW_LOCAL_HTTP=1`; se `BROADCAST_FILE_HOSTS` estiver definida, só desses hosts), ≤8 MB cada, sem seguir redirects, e anexa-os à mensagem. Se algum download falhar, nada é enviado e cada canal devolve `error: attachment …` |
| `POST /webhook/ficha-roll` | ver [Rolagens da ficha](#-rolagens-da-ficha--discord) | Rolagem vinda da ficha; auth = token Supabase do jogador (sem `token`) |
| `POST /webhook/ficha-link` | ver [Ligar a ficha a um canal](#ligar-a-ficha-a-um-canal-ficha_ligar) | Código, estado e desligar da ligação ficha → canal; mesmo auth |
| `POST /webhook/preset` | `{"token", "preset", "target"?}` | Envia uma mensagem **hardcoded** (`BROADCAST_PRESETS` no `bot.py`) aos canais do target (`BROADCAST_CHANNELS`). `target` é `"test"` (default) ou `"prod"` — usado pelos botões do site. Presets atuais: `reconstrucao` |

O `token` tem de bater com a env var `WEBHOOK_TOKEN` (ou `WEBHOOK_SECRET`); o `/broadcast` **recusa** pedidos se nenhuma estiver definida. As respostas têm CORS aberto para chamadas de browser (exceto `/webhook/ficha-roll`, que só aceita as origens do site). URL pública: `https://porygon-discord-bot-production.up.railway.app`.

---

## Persistência de dados

O bot grava JSON em `DATA_DIR` (default `/data`), que no Railway é um **volume persistente** — sobrevive a redeploys e restarts.

| Ficheiro | Conteúdo |
|---|---|
| `/data/guild_config.json` | Funções ligadas/desligadas por servidor (`!config`) |
| `/data/sessions.json` | Config de sessões (role, fuso, jogadores, chats pessoais) + sessão ativa e que lembretes já foram enviados |

Se `DATA_DIR` não for gravável (dev local, ou volume mal montado), o bot avisa nos logs (`DATA_DIR ... not writable`) e grava na pasta do projeto — funciona, mas sem persistência entre deploys. As escritas são atómicas (ficheiro temporário + `os.replace`).

## Hosting e deploy (Railway)

| | |
|---|---|
| Projeto Railway | `pleasant-warmth` |
| Serviço | `porygon-discord-bot` |
| Ambiente | `production` |
| Volume | `porygon-discord-bot-volume` (5 GB) montado em `/data` |
| Deploy | Automático a cada push para `main` no GitHub (`Th1rdo/porygon-discord-bot`) |

**Variáveis de ambiente:**

| Var | Obrigatória | Descrição |
|---|---|---|
| `DISCORD_TOKEN` | ✅ | Token do bot |
| `WEBHOOK_TOKEN` | — | Protege os endpoints do webhook |
| `DATA_DIR` | — | Pasta de dados (default `/data`) |
| `PORT` | — | Porta do webhook (o Railway define) |
| `FICHA_INVITE_SECRET` | — | Segredo do `/ficha_convite` (ver acima) |
| `FICHA_GUILD_IDS` | — | Servidores onde o `/ficha_convite` funciona (vazio = todos) |
| `FICHA_ROLL_CHANNEL_ID` | — | Canal das rolagens da ficha (default `1165819468354687066`) |
| `DDS_ROLL_CHANNEL_ID` | — | Canal das rolagens das fichas do `/dds` (default `1165819468354687066`) |
| `FICHA_ROLL_ORIGINS` | — | Origens CORS do `/webhook/ficha-roll` (default: site, www, preview, `localhost:5184`) |
| `FICHA_SUPABASE_URL` / `FICHA_SUPABASE_KEY` | — | Supabase do site (defaults = projeto hub + chave publishable) |
| `BROADCAST_FILE_HOSTS` | — | Hosts (separados por vírgulas) de onde o `/webhook/broadcast` pode descarregar anexos. Vazio = qualquer host `https` |
| `SOM_TOKEN` | — | Protege as rotas `/som/*` (sem ela usa `WEBHOOK_TOKEN`) |
| `VISITA_NOTIFY_WEBHOOK` | — | Webhook do Discord para os avisos de quem entra durante uma visita (vazio = sem avisos) |
| `CONSULTA_URL` / `CONSULTA_TOKEN` | — | Serviço e segredo do `/consulta` (sem as duas o comando não existe) |
| `BROADCAST_ALLOW_LOCAL_HTTP` | — | `1` aceita anexos em `http://localhost` / `127.0.0.1` (só dev e testes; nunca em produção) |

**Fluxo normal de trabalho:** editar `bot.py` → commit → `git push` → o Railway faz build e redeploy sozinho (1–2 min). Os slash commands sincronizam no arranque (`on_ready`); comandos novos podem demorar uns minutos a aparecer no Discord.

**Ver logs / estado:** `railway logs`, `railway status` (CLI já linkada na pasta do projeto), ou o dashboard do Railway.

## Desenvolvimento local

```bash
cd ~/PycharmProjects/Porygon
.venv/bin/pip install -r requirements.txt
DISCORD_TOKEN=... .venv/bin/python bot.py
```

Verificação rápida de sintaxe sem arrancar o bot:

```bash
.venv/bin/python -m py_compile bot.py
```

Testes (rolagens da ficha: validação, texto do embed, rate limiter e o handler HTTP com Supabase/Discord falsos —
não tocam em nada real). Importar `bot.py` não arranca o bot (`bot.run` está atrás de `if __name__ == "__main__"`):

```bash
.venv/bin/python tests/test_ficha_roll.py      # ou: .venv/bin/python -m pytest tests/ (se tiveres pytest)
.venv/bin/python tests/test_broadcast_files.py # anexos do /webhook/broadcast (define BROADCAST_ALLOW_LOCAL_HTTP=1 sozinho)
.venv/bin/python tests/test_consulta.py        # /consulta (serviço local e interação falsa)
python3 tests/test_som.py                      # motor de som (precisa de numpy)
python3 tests/test_visita.py                   # visitas agendadas: horários, som em uso, reinícios, avisos, rotas
```

### Estrutura do `bot.py`

O ficheiro está organizado por secções (procura pelos comentários `# ---- ... ----`):

`env/logging` → `discord setup` → `per-guild config` → `roll core` → `webhook HTTP server` → comandos `roll` → `mission` → `countdown` → `config` → `session scheduler` (parsing de datas, mensagens, loop de lembretes, comandos) → `send_message` →
`Ficha Paranormal: convite` → `Ficha Paranormal: rolagens da ficha → Discord` → `ajuda / manual` → `graceful shutdown`.
