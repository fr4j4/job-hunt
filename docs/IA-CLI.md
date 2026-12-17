# Backend de IA alterno: CLI instalada (`claude` / `agy`)

Por defecto Jobhunt llama a una API HTTP OpenAI-compatible (`IA_BASE_URL`, `IA_API_KEY`).
Con `IA_BACKEND` puedes usar en su lugar una CLI ya instalada y autenticada, sin API key:

| `IA_BACKEND`      | Comando (no interactivo)                                                        |
|-------------------|---------------------------------------------------------------------------------|
| `api` (default)   | API HTTP, como siempre                                                          |
| `claude_cli`      | `claude -p --output-format json --tools "" --no-session-persistence [--model] [--system-prompt] [--json-schema]` (prompt por stdin) |
| `antigravity_cli` | `agy --output-format json [--model] [--json-schema] -p=<prompt>` (el system se antepone al prompt) |

Se verificó contra `claude 2.1.348` y `agy 1.5.29`. Ojo: en agy el valor de `-p` va pegado con `=`
y no lee stdin, por eso un prompt > ~120 KB falla con error `other` (y cae al fallback si existe).
La CLI de Antigravity se llama **`agy`**, no `antigravity`.

## Variables (`.env`)

| Variable | Default | Uso |
|---|---|---|
| `IA_BACKEND` | `api` | `api` \| `claude_cli` \| `antigravity_cli` |
| `IA_CLAUDE_BIN` | `claude` | Ejecutable de claude (p. ej. otra instalación/cuenta). Si no se define: PATH y luego `~/.local/bin/claude` (útil bajo systemd `--user`) |
| `IA_AGY_BIN` | `agy` | Ejecutable de agy, mismo criterio |
| `IA_CLI_BIN` | vacío | Ruta genérica; solo se usa si no hay `IA_CLAUDE_BIN`/`IA_AGY_BIN` del backend activo |
| `IA_CLI_MODEL` | `claude-haiku-5-5` (claude) · `gemini-4-neon-medium` (agy) | Modelo; el default depende del backend. Ver `agy models` |
| `IA_CLI_EFFORT` | `medium` | Razonamiento de claude (`--effort low\|medium\|high\|xhigh\|max`). En agy NO se pasa: el esfuerzo va en el ID del modelo (`-low/-medium/-high/-xhigh`); `--effort` junto a un ID con sufijo da error de conflicto |
| `IA_CLI_LEAN` | `true` | claude sin settings/skills/MCP/CLAUDE.md de la cuenta (`--setting-sources "" --disable-slash-commands`). Medido en kali con haiku: US$0.385 → US$0.00004 por llamada. `false` para cargar todo |
| `IA_CLI_TIMEOUT` | `300` | Segundos por llamada |
| `IA_CLI_RETRIES` | `1` | Reintentos ante timeout/rate/error |
| `IA_CLI_EXTRA_ARGS` | vacío | Args extra (shlex) añadidos al comando |
| `IA_CLI_MODELS` / `IA_MODELS` | vacío | Opciones del selector `/modelo` (CLI / api), separadas por coma |
| `IA_CLI_FALLBACK_API` | `true` | Si la CLI falla y hay `IA_API_KEY`, repite la llamada por la API HTTP |

Con backend CLI no hace falta `IA_API_KEY` (`cfg.ia.listo` pasa a ser verdadero).

## Selección de modelo

No existe selector de modelo en la web ni en Telegram: el modelo sale solo de la configuración.
Con backend CLI se usa `IA_CLI_MODEL` (se pasa como `--model` a `claude` y a `agy`); `IA_MODEL` aplica
solo a la API. Si `IA_CLI_MODEL` queda vacío se usa el default del backend (ver tabla). Nombres válidos: los que acepte `claude --model` (alias o id completo) y los de `agy models`
(p. ej. `claude-sonnet-5-5-medium`, `gemini-4-neon-high`). Un nombre inválido hace fallar la llamada (error `other`).

Trazabilidad: `ofertas.ia_model` y los reportes etiquetan el modelo real, no `IA_MODEL`:
`claude_cli:<modelo>` (con el default, claude informa el modelo usado en su respuesta),
`antigravity_cli:<modelo>` (agy no informa el modelo: se etiqueta el configurado),
y el modelo de la API si la llamada cayó al fallback.

## Selector de modelo en Telegram (`/modelo`)

`/modelo` (solo chats del allowlist, como los demás comandos) muestra el backend y el modelo actual
con un botón por modelo (✅ = actual) y «Restablecer». Al pulsar uno se guarda en
`data/ia_modelo.json` (una elección por backend), se aplica de inmediato a las siguientes llamadas y
sobrevive reinicios del servicio; también lo ven los comandos `python -m jobhunt ...` porque se lee al
cargar la config. `ofertas.ia_model` queda con el modelo elegido (`claude_cli:<modelo>`, etc.).
Restablecer borra la elección y vuelve al valor del `.env`.

Lista de opciones (solo modelos reales, nada inventado):
- `antigravity_cli`: salida de `agy models` en vivo (caché 10 min; la lista cambia entre ejecuciones).
  Si falla y no hay `IA_CLI_MODELS`, el selector queda vacío y lo avisa.
- `claude_cli`: la CLI no puede listar modelos; lista fija `claude-fable-5-2`, `claude-opus-5-5`,
  `claude-sonnet-5-5`, `claude-haiku-5-5` (solo sonnet-5-5 y haiku-5-5 probados en kali) o la que
  pongas en `IA_CLI_MODELS` (también sirven alias: `sonnet`, `opus`, `fable`).
- `api`: `IA_MODELS` (coma-separada) o solo `IA_MODEL`.

## Contrato y errores

`CliClient.chat_json` tiene la misma firma que los clientes HTTP: devuelve `(JSON|None, err_kind)`
y nunca lanza. `err_kind`: `''` ok · `rate` (límite/cuota) · `timeout` · `other`
(binario ausente, rc≠0, salida no-JSON). La salida pasa por `parse_json_content` y luego por la
misma validación (`ia/validar.py`) que la API; si hay `response_format` tipo `json_schema` se pasa
`--json-schema` a la CLI. Los datos que la IA no pueda sustentar siguen sin inventarse: un fallo
devuelve `None`, nunca un resultado fabricado.

## Costos y cuidado

- Costo: sin `IA_CLI_LEAN`, una llamada mínima con `claude -p` costó ≈US$0.39 con haiku y ≈US$1.54 con sonnet-5-5 (cargaba el contexto de la cuenta); con `IA_CLI_LEAN=true` (default) ≈US$0.00004 con haiku. Modelos caros (opus/sonnet/fable) no medidos en modo liviano.
- `claude -p` carga por defecto skills/MCP/CLAUDE.md de la cuenta: una llamada trivial midió ~385k
  tokens de cache. Se ejecuta desde un directorio temporal para no cargar el repo; para recortar más
  puedes probar `IA_CLI_EXTRA_ARGS` con flags de `claude --help` (`--bare` exige `ANTHROPIC_API_KEY`).
- Las CLIs son más lentas (3-5 s mínimo por llamada) y no son ideales con `IA_CONCURRENCY` alto.
- `backfill_idiomas` aún usa la API HTTP directamente.
- Bajo systemd, la CLI debe estar autenticada para el mismo usuario que corre `jobhunt.service`.
