# Rodando com a assinatura do Claude Code (sem Docker)

Este fork troca a chave de API do LLM pela **assinatura do Claude Code**: cada
chamada de IA do SupoClip vira um `claude -p` local, sem ferramentas, sem MCP e
sem as configurações do usuário, com o system prompt do próprio SupoClip e saída
estruturada via `--json-schema`. A transcrição roda no **Whisper local** (CPU).
Nenhuma chave de API externa é necessária.

## O que mudou no código

| Arquivo | Mudança |
|---|---|
| `backend/src/claude_code_model.py` | Novo modelo pydantic-ai `ClaudeCodeModel` que executa `claude -p --output-format json --json-schema …` |
| `backend/src/ai.py` | Provedor `claude-code:` aceito em `LLM` / `RERANK_LLM` (seleção de cortes, reranking, B-roll e workflows) |
| `backend/src/services/ai_edit_service.py` | `AI_EDIT_MODEL=claude-code:sonnet` para o editor com IA |
| `scripts/local.sh` | Sobe/derruba tudo fora do Docker |

Valores aceitos: `claude-code:sonnet`, `claude-code:opus`, `claude-code:haiku`
ou um id completo (`claude-code:claude-sonnet-5-5`).

Variáveis opcionais: `CLAUDE_CODE_BIN` (caminho do `claude`),
`CLAUDE_CODE_EFFORT` (`low`…`max`), `CLAUDE_CODE_MAX_CONCURRENCY` (padrão 2),
`CLAUDE_CODE_TIMEOUT_SECONDS` (padrão 900). Se `ANTHROPIC_API_KEY` estiver no
ambiente, ela é removida da chamada para o uso nunca sair da assinatura.

Não adaptado: a legenda automática de posts sociais (`social_caption_service.py`)
continua exigindo `ANTHROPIC_API_KEY`; ela só é usada com publicação social
configurada (OAuth de YouTube/TikTok/Instagram).

## Pré-requisitos (sem sudo)

- Claude Code instalado e logado (`claude` no PATH)
- `uv`, Node 22 + `corepack enable pnpm`, `ffmpeg`, `deno` (o yt-dlp usa para o YouTube)
- Postgres 15, Redis e Tesseract via micromamba:

```bash
mkdir -p ~/.local/opt/micromamba && cd ~/.local/opt/micromamba
curl -Ls https://micro.mamba.pm/api/micromamba/linux-64/latest | tar -xj bin/micromamba
MAMBA_ROOT_PREFIX=~/.local/opt/micromamba ./bin/micromamba create -y \
  -p ~/.local/opt/supoclip-deps -c conda-forge postgresql=15 redis-server tesseract
```

## Instalação

```bash
cd backend && uv sync --extra cpu && cd ..
cd frontend && pnpm install --frozen-lockfile && cd ..
```

`.env` na raiz (mínimo):

```env
LLM=claude-code:sonnet
AI_EDIT_MODEL=claude-code:sonnet
TRANSCRIPTION_PROVIDER=whisper
WHISPER_MODEL_SIZE=small
DATABASE_URL=postgresql+asyncpg://supoclip:supoclip_password@127.0.0.1:5432/supoclip
REDIS_HOST=127.0.0.1
REDIS_PORT=6379
TEMP_DIR=/home/<você>/.local/share/supoclip/uploads
SELF_HOST=true
WORKFLOWS_ACCESS=all
CORS_ORIGINS=http://localhost:3107
NEXT_PUBLIC_APP_URL=http://localhost:3107
BACKEND_AUTH_SECRET=<openssl rand -hex 32>
APP_SETTINGS_ENCRYPTION_KEY=<openssl rand -hex 32>
```

`frontend/.env.local`:

```env
NEXT_PUBLIC_API_URL=http://localhost:8000
BACKEND_INTERNAL_URL=http://127.0.0.1:8000
NEXT_PUBLIC_SELF_HOST=true
NEXT_PUBLIC_APP_URL=http://localhost:3107
DATABASE_URL=postgresql://supoclip:supoclip_password@127.0.0.1:5432/supoclip
BETTER_AUTH_SECRET=<openssl rand -hex 32>
BETTER_AUTH_URL=http://localhost:3107
BACKEND_AUTH_SECRET=<o mesmo do .env>
APP_SETTINGS_ENCRYPTION_KEY=<o mesmo do .env>
```

## Uso

```bash
scripts/local.sh start     # http://localhost:3107
scripts/local.sh status
scripts/local.sh logs worker
scripts/local.sh stop
```

Na primeira execução o script cria o banco a partir do `init.sql` e aplica a
migração do Prisma `20261106150000_stripe_account_routing`, que o `init.sql`
ainda não inclui (sem ela o cadastro falha com `users.stripe_account_id does not exist`).

## Observações

- Cada chamada abre um `claude -p` (alguns segundos a mais). Um vídeo usa poucas
  chamadas; o uso conta nos limites da sua assinatura.
- Whisper na CPU: `small` é um bom equilíbrio; `medium` é mais preciso e bem mais lento.

## Licença e base do código

Este repositório é baseado no commit `d2378a9` do SupoClip (17/11/2026), a
**última versão publicada sob AGPL-3.0** (veja `LICENSE`). Em 18/11/2026 o
projeto original passou a usar a "SupoClip Noncommercial Source License"
(commit `dc856b5`), que proíbe uso comercial sem permissão; o texto dela
preserva os direitos já concedidos pela AGPL-3.0 às versões anteriores.

Por isso **não faça merge de `upstream/main`** (ou de qualquer commit a partir
de `dc856b5`): isso traria a licença nova para este código.

Sob a AGPL-3.0 o uso comercial é permitido (inclusive clipes para canais
monetizados). A obrigação principal: se você oferecer este software como
serviço de rede para outras pessoas, precisa disponibilizar a elas o
código-fonte correspondente, com as suas modificações, sob a AGPL-3.0.

### Aviso de modificação (AGPL-3.0, seção 5a)

Modificado em 18/11/2026 a partir do SupoClip original
(https://github.com/FujiwaraChoki/supoclip, commit `d2378a9`):
provedor de LLM `claude-code:` (assinatura do Claude Code via `claude -p`),
editor com IA via `claude-code:`, execução sem Docker (`scripts/local.sh`)
e este guia.
