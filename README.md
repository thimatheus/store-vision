# store-vision

Conta entradas e saídas, mede ocupação e permanência em zonas, usando câmeras
Intelbras VIPW 1210 C. O vídeo é processado no computador da loja e não é gravado.
Só os eventos vão para a nuvem.

## 1. Antes de começar

- **IP fixo** para cada câmera (reserva no roteador).
- Na interface da câmera, **stream extra em H.264**.
- Teste no VLC (Mídia > Abrir fluxo de rede):
  `rtsp://admin:SENHA@IP:554/cam/realmonitor?channel=1&subtype=1`
- Computador: i5/Ryzen 5 de 4 núcleos ou mais, 8 GB de RAM, SSD. De preferência ligado ao roteador por cabo.
- **Câmera da porta:** no alto e inclinada para baixo, vendo o chão dos dois lados da linha.
  A pessoa precisa aparecer antes e depois de cruzar.

## 2. Instalação no Windows (computador do caixa)

Instale o [Python 3.13 (64 bits)](https://www.python.org/downloads/windows/),
copie a pasta para `C:\store-vision`, abra o PowerShell nela e rode:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\instalar.ps1
```

Edite `config\config.yaml` (IP e senha das câmeras, `enabled`, senha do painel).
O arquivo guarda senhas: não o envie para ninguém.

## 3. Calibração da primeira câmera

```powershell
.\.venv\Scripts\python.exe tools\calibrate.py --camera porta
```

Na janela: clique no **início** da linha, no **fim**, depois **dentro da loja**, e aperte `S`.
Zona (fila, vitrine): aperte `Z`, clique os cantos, `S`, e digite o nome no PowerShell.
`U` desfaz, `Q` sai. Sem janela, use `--web` e abra http://127.0.0.1:8090.

Ponha a linha onde o chão fica visível dos dois lados, a pelo menos um passo das
bordas da imagem, e longe de onde as pessoas ficam paradas.

## 4. Conferir o computador e subir

```powershell
.\.venv\Scripts\python.exe tools\verificar.py
```

Mostra se cada câmera responde e se sobra processador. Na primeira execução ele baixa o
modelo (precisa de internet). Depois, para rodar vendo o log:

```powershell
.\.venv\Scripts\python.exe main.py
```

Painel: http://127.0.0.1:8080 (encerre com Ctrl+C).

Para iniciar sozinho com o Windows, abra o PowerShell **como Administrador**, no usuário do caixa:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\inicio_automatico.ps1
```

| Ação | Comando |
|---|---|
| Parar | `powershell -ExecutionPolicy Bypass -File scripts\parar.ps1` |
| Iniciar | `powershell -ExecutionPolicy Bypass -File scripts\iniciar.ps1` |
| Ver o log | `Get-Content data\logs\store-vision.log -Tail 50 -Wait` |

**Depois de recalibrar ou editar o config, pare e inicie de novo.**

O sistema só roda com o usuário logado. Se o PC reiniciar e ninguém entrar no
Windows, não há contagem. Ajuste o Windows Update para não reiniciar no horário da loja.

## 5. Linux (Docker)

```bash
cp config/config.example.yaml config/config.yaml
```

```bash
docker compose build
```

```bash
docker compose run --rm store-vision python tools/calibrate.py --camera porta --web
```

```bash
docker compose up -d
```

A calibração web só escuta no próprio computador. De outro aparelho, use um túnel SSH (porta 8090).

## 6. Webhook para o sistema de gestão

O store-vision envia o número de entrantes; o sistema de gestão cruza com as vendas.

Em `config.yaml`: `sync.enabled: true` e `sync.url` com o endereço do webhook. Defina o
token no Windows e reinicie a sessão:

```powershell
[Environment]::SetEnvironmentVariable("STORE_VISION_API_TOKEN", "seu-token", "User")
```

### Contrato

`POST` com `Content-Type: application/json` e `Authorization: Bearer <token>`:

```json
{
  "store_id": "loja-01",
  "gerado_em": "2026-01-10T15:02:11-03:00",
  "cameras_offline": [],
  "periodos": [
    {"inicio": "2026-01-10T14:00:00-03:00", "fim": "2026-01-10T15:00:00-03:00",
     "entrantes": 37, "saidas": 33}
  ]
}
```

Regras para quem recebe:

- Os números são o **total da hora**, não um incremento. **Grave por cima** usando
  `(store_id, inicio)` como chave; nunca some ao valor anterior.
- Responda **200** só depois de gravar. Qualquer outro código causa reenvio.
- Para um período, some os `entrantes` das horas. Conversão = vendas ÷ entrantes.
- O envio acontece poucos segundos após uma mudança e, sem movimento, a cada
  `heartbeat_s` (15 min). Se parar de chegar, a loja está desligada ou sem internet.
- `cameras_offline` diferente de vazio: a contagem está incompleta naquele momento.
- Funcionários identificados já ficam de fora.

Depois de uma queda de internet, as horas pendentes são enviadas quando a conexão volta.

## Funcionários (uniforme roxo/lilás)

Quem tem pelo menos `staff.min_fraction` do tronco na cor do uniforme é marcado como
funcionário e não conta. Antes de confiar, teste na porta, de uniforme:

```powershell
.\.venv\Scripts\python.exe tools\testar_uniforme.py --camera porta
```

Se o funcionário aparecer como cliente, reduza `min_fraction` ou `sat_min`. Se clientes
aparecerem como funcionários, aumente. Com `debug_stream: true`, o vídeo mostra a
porcentagem de cada pessoa. Teste de dia e à noite: com a câmera em preto e branco
(infravermelho), a cor não é vista. Cliente de roupa roxa será excluído, e funcionário
sem uniforme será contado.

## 7. Precisão e operação

- Compare com uma contagem manual de 30 a 60 minutos em horário cheio antes de confiar nos números.
- Grupos colados, crianças no colo e contraluz na porta causam erros.
- Com a câmera fora do ar, **nada é contado** nela e não há como recuperar.
- A lotação é `entradas - saídas` (mínimo zero), zera em `daily_reset_time` e pode ser corrigida no painel.
- Sem uniforme, o funcionário conta como cliente.
- `track_id` reinicia após quedas e reinícios; use `event_uuid` como identificador.

| Sintoma | O que fazer |
|---|---|
| Entradas e saídas invertidas | Recalibre clicando "dentro" do outro lado |
| Não conta | Veja o vídeo de diagnóstico (`debug_stream: true`); afaste a linha das bordas |
| Conta em dobro | Aumente `counting.dead_band` ou `counting.min_frames` |
| FPS abaixo da meta / caixa lento | Reduza `target_fps` ou `performance.max_cpu_cores` |
| Câmera caindo | Sinal Wi-Fi; cabo no computador; repetidor perto da câmera |

## Painel na nuvem (Vercel)

A loja só coleta; a pasta `cloud/` recebe os números e mostra o painel. Nenhuma imagem sobe.

**Atenção:** o plano gratuito (Hobby) da Vercel é apenas para
[uso não comercial](https://vercel.com/docs/limits/fair-use-guidelines). Para uma loja, o
previsto é o plano Pro.

No computador, com o [Node.js LTS](https://nodejs.org) instalado:

```powershell
cd C:\store-vision\cloud
```

```powershell
npx vercel login
```

```powershell
npx vercel
```

No site da Vercel, abra o projeto e, em **Storage**, crie um banco Postgres (**Neon**) e
ligue-o ao projeto (isso cria `DATABASE_URL`). Depois defina o token e a senha do painel:

```powershell
npx vercel env add INGEST_TOKEN production
```

```powershell
npx vercel env add DASHBOARD_PASSWORD production
```

```powershell
npx vercel --prod
```

`INGEST_TOKEN` precisa de 16 caracteres ou mais (gere um com
`[guid]::NewGuid().ToString("N")`); a senha, de 8 ou mais. Usuário do painel: `admin`.

Na loja, em `config\config.yaml`, e reinicie:

```yaml
cloud:
  enabled: true
  url: "https://SEU-PROJETO.vercel.app"
  token: "o-mesmo-INGEST_TOKEN"

dashboard:
  enabled: false
```

O histórico já gravado sobe sozinho. O webhook do sistema de gestão (`sync`) continua
saindo da loja. O vídeo de diagnóstico só existe no painel local: para usá-lo, ligue
`dashboard.enabled` temporariamente.

## Tempo sem coleta

O computador da loja registra quando esteve coletando (todas as câmeras de contagem online) e o
histórico mostra quanto faltou em cada dia. Falta de internet não conta: os dados sobem depois.
Defina `STORE_HOURS` na Vercel (ex.: `10:00-22:00`) para contar da abertura ao fechamento.

## Relatório diário pelo webhook (`sync.format: report`)

O computador da loja faz um `POST` nos horários de `sync.send_times` (padrão 15:00 e 22:15), com
`Authorization: Bearer <token>`. Responda **HTTP 200**; qualquer outra resposta gera nova tentativa.
Grave por **`store_id` + `data`**, sobrescrevendo: o envio da tarde é parcial e o de fechamento
(`"fechamento": true`) traz o dia completo. Desligado na hora, envia quando ligar (até 7 dias).

```json
{"tipo": "relatorio_diario", "store_id": "loja-01", "data": "2026-12-28",
 "gerado_em": "2026-12-28T22:15:02-03:00", "fechamento": true,
 "entrantes": 84, "saidas": 83, "passantes": 1520, "atracao_percentual": 5.5,
 "tempo_medio_visita_s": 410,
 "hora_mais_clientes": {"horas": [18], "clientes": 14},
 "hora_menos_clientes": {"horas": [10], "clientes": 2},
 "maior_intervalo_sem_cliente": {"segundos": 2100, "de": "10:12", "ate": "10:47"},
 "sem_entrar_cliente_s": 960, "caixa_atendido_s": 36000,
 "por_hora": [{"hora": 9, "entrantes": 3, "saidas": 2, "passantes": 60}],
 "cameras_offline": []}
```

## Ícone na bandeja (Windows)

Com o início automático, um ícone ao lado do relógio mostra o estado (verde: rodando; cinza:
pausado; laranja: reiniciando) e permite abrir o painel, **Enviar ao hook** (manda o relatório do dia na hora),
ver o registro, pausar, reiniciar ou
encerrar. Para voltar depois de encerrar: `scripts\iniciar.ps1`.

## Conferir a contagem com fotos

Com `counting.snapshots: true`, cada passagem pela linha salva uma foto em `data/cruzamentos`
(quem cruzou fica em vermelho; o nome traz hora, sentido e se foi tratado como funcionário).
As fotos ficam só no computador da loja e são apagadas após `snapshots_days` (2). Mostram
pessoas: ligue para diagnosticar e desligue depois.

## Fotos no painel

Com `cloud.photos: true`, cada entrada e saída ganha uma foto pequena (384 px, ~10 KB) visível no
quadro "Entradas e saídas" do painel na nuvem. A cópia do computador da loja é apagada depois que a
nuvem confirma o recebimento. Na nuvem ficam `PHOTO_DAYS` dias (padrão 7). São imagens de clientes
acessíveis pela internet com a senha do painel: avise na loja que há filmagem (LGPD).

Fotos salvas antes de `cloud.photos` ser ligado podem ser aproveitadas: rode uma vez
`python tools/enviar_fotos_antigas.py` e o sistema as envia.

## Consumo de processador

Com `motion.enabled: true` (padrão), a análise roda em `target_fps` enquanto a imagem muda e
cai para `idle_fps` quando está parada.
Só conta o movimento perto da linha e das zonas desenhadas (`near_only`, `margin`), para que
gente passando na rua ou no corredor não mantenha o consumo alto. Se pessoas em movimento demorarem a ser percebidas,
reduza `min_area`; se nunca ficar parado (porta com rua ao fundo, reflexos, TV), aumente.

## Atração da vitrine

Desenhe uma zona no corredor ou calçada, fora do caminho de quem já está dentro:

    python tools/calibrate.py --camera entrada --vitrine

O painel passa a mostrar quantas pessoas passaram e a proporção que entrou. É uma estimativa:
através de vidro há reflexos e pessoas não detectadas, então confira com uma contagem manual.
Com essa zona a câmera fica analisando sempre que houver gente fora, e o consumo de processador sobe.

## Zona de equipe (atrás do caixa)

```powershell
.\.venv\Scripts\python.exe tools\calibrate.py --camera porta --equipe
```

Na janela, aperte `Z`, contorne a área **onde o corpo do atendente aparece** atrás do
balcão, `S`, dê o nome `caixa` e `Q`. Reinicie o sistema.

- Quem fica 5 s ou mais ali é marcado como funcionário, com ou sem uniforme, enquanto
  mantiver o mesmo ID. Se sair da imagem e voltar, volta a valer só o uniforme.
- O painel mostra o tempo com **alguém** no caixa, não o de cada pessoa. Ausências de até
  `exit_grace_s` (10 s) não interrompem o período.
- Não inclua o lado do cliente nem a linha da porta no contorno.

## Ajustes, licença e privacidade

- `supervision` 0.28.0 e `numpy` < 2.5 estão fixados: versões novas quebram o rastreador ou a linha.
- O `ultralytics` (YOLO11) é **AGPL-3.0**. Para produto comercial fechado, avalie a licença
  Enterprise ou troque `src/detector.py`.
- LGPD: avise na loja que há câmeras com contagem automática. Nenhuma imagem é salva
  pelo sistema (a calibração e o vídeo de diagnóstico mostram imagem ao vivo).

## Testes

```bash
pip install -r requirements-dev.txt
pytest
```
