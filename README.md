# Klipe

Prepara clipes de vídeo para upload **manual** no Discord: abre um arquivo local
ou baixa uma URL (YouTube etc.), você marca início/fim, e ele gera MP4(s) prontos
para tocar direto no Discord — respeitando o limite de tamanho e dividindo clipes
longos em partes.

Roda **direto no sistema** (sem Flatpak): usa o `ffmpeg`/`ffprobe`/`yt-dlp` da
sua máquina.

## Instalar

```bash
curl -fsSL https://raw.githubusercontent.com/MiguelLopesDel/klipe/main/install.sh | bash
```

Não precisa de root e não mexe em nada fora da sua pasta de usuário:

| onde | o que |
|---|---|
| `~/.local/share/klipe/` | o código, como cópia git — é o que permite a atualização automática |
| `~/.local/bin/klipe` | o comando de terminal |
| `~/.local/share/applications/` | o atalho no menu de aplicativos |
| `~/.local/share/icons/` | o ícone |

Depois disso é só procurar por **Klipe** no menu de aplicativos, ou rodar `klipe`
no terminal. Rodar o instalador de novo é seguro — ele atualiza o que já existe.

> Se o aviso sobre o `PATH` aparecer, o atalho no menu funciona do mesmo jeito;
> é só o comando `klipe` no terminal que precisa de `~/.local/bin` no `PATH`.

## Instalar dependências (Arch)

O instalador confere no fim o que falta, e o próprio Klipe oferece instalar
quando você usa um recurso que depende de algo ausente. Para fazer de uma vez:

```bash
sudo pacman -S gtk4 python-gobject \
               gst-plugins-base gst-plugins-good gst-plugins-bad gst-libav \
               ffmpeg yt-dlp deno
```

- Os pacotes `gst-*` são o que o `Gtk.Video` usa para decodificar a pré-visualização.
- O `deno` é o runtime JS que o `yt-dlp` precisa para extrair vídeos do YouTube
  hoje em dia (sem ele, o download do YouTube falha ou vem incompleto).

Para conferir a qualquer momento:

```bash
python deps.py
```

## Atualizar

Não precisa fazer nada: ao abrir, o Klipe checa em segundo plano se tem versão
nova e, se tiver, mostra uma faixa no topo com o botão **Atualizar**. Nada é
baixado nem aplicado sem você clicar, e a checagem nunca atrasa a abertura do
app.

Depois de atualizar, o mesmo botão vira **Reiniciar agora**.

Se preferir pela linha de comando:

```bash
python ~/.local/share/klipe/updater.py   # mostra a versão e o que há de novo
```

Para desligar a checagem automática, exporte `KLIPE_NO_UPDATE_CHECK=1`.

Checar atualização é leitura de um repositório público e **não pede credencial
nenhuma**. Se a sua cópia foi clonada por SSH e a chave não estiver disponível,
o Klipe refaz a consulta anonimamente por HTTPS em vez de desistir.

Uma cópia com mudanças locais não salvas, ou com commits que não estão no
servidor, nunca é atualizada automaticamente — o app avisa o motivo em vez de
passar por cima do seu trabalho.

## Desinstalar

```bash
~/.local/share/klipe/uninstall.sh
```

Suas preferências em `~/.config/klipe` continuam lá, para um reinstale futuro.

## Rodar a partir do repositório (desenvolvimento)

```bash
python main.py
# ou
./run.sh
```

Para experimentar mudanças ainda não publicadas como se estivessem instaladas:

```bash
./install.sh --local
```

## Como usar

1. **Abrir arquivo…** ou colar uma URL e clicar **Baixar**.
   - Para baixar conteúdo **Premium / de membros / que você comprou**, marque
     **Usar minha conta (login do navegador)** e escolha o navegador onde você
     está logado. Para Chrome no Linux, informe em **Perfil/chaveiro** o perfil
     e o chaveiro corretos — por exemplo, `+gnomekeyring:Default`. Os cookies
     são lidos ao vivo (nada é salvo). Use com bom senso — automatizar download
     pode violar os termos do serviço.
2. Use os controles do player para navegar; clique **Marcar início** e **Marcar
   fim** nos pontos desejados (ou **Seleção inteira** para o vídeo todo).
3. Ajuste, se quiser: **Limite (MiB)** (padrão 10 = Discord grátis), **Nome base**,
   **Pasta de saída** (é lembrada entre sessões), **Máxima qualidade**, **Codec**
   e **Processamento** (veja abaixo).
4. **Processar**. Acompanhe a barra de progresso; dá para **Cancelar** a qualquer
   momento.

## Codec e CPU/GPU

Duas listas na tela de ajustes, ambas lembradas entre sessões.

**Codec** — o padrão é **H.264**, e há um bom motivo para deixar assim: é o
único que o Discord exibe direto na conversa. Os outros comprimem melhor (mais
qualidade dentro dos mesmos 10 MiB), mas o Discord costuma anexar o arquivo em
vez de tocá-lo.

| codec | tamanho | Discord |
|---|---|---|
| **H.264** | referência | toca inline em qualquer lugar |
| **H.265 / HEVC** | ~30% menor | costuma virar anexo |
| **AV1** | menor ainda | preview limitado; lento na CPU |

**Processamento** — **CPU** ou a GPU da máquina. O Klipe não adivinha o
hardware: ao abrir, ele **testa** cada combinação com um encode de um segundo e
só oferece as que realmente funcionaram. Estar compilado no ffmpeg não quer
dizer que a GPU faz — uma placa sem motor de AV1 só reclama na hora de usar. Por
isso a lista de Processamento muda conforme o codec escolhido.

A GPU é bem mais rápida; a CPU rende um pouco mais de qualidade no mesmo
tamanho, porque só ela faz o 2-pass de verdade (a GPU compensa com CBR limitado
em um passe). Se a GPU falhar no meio do trabalho, o Klipe refaz a parte na CPU
em vez de perder o serviço.

Para ver o que a sua máquina suporta:

```bash
python ~/.local/share/klipe/pipeline.py encoders
```

## O que ele faz por baixo

- **Divide** a seleção em partes balanceadas de no máximo **6 min** cada.
- Codifica cada parte em **qualidade máxima primeiro** (codec escolhido + AAC,
  yuv420p, `+faststart`, MP4) — no padrão H.264, o perfil que toca direto no
  Discord.
- Só **recomprime** as partes que passarem do limite, mirando o tamanho e
  baixando a resolução por uma escada calibrada. As que já cabem ficam na
  qualidade alta.
- Nessa recompressão, os encoders de **CPU** fazem **2-pass** de verdade; os de
  **GPU** não têm esse modo e usam CBR limitado em um passe.
- **Nomeia** `nome_01.mp4`, `nome_02.mp4`, … e **nunca sobrescreve** (se já existir,
  vira `nome_01-1.mp4`).
- **Não** envia nada para o Discord — o upload é você quem faz.

## Uso headless (sem interface)

O núcleo funciona por linha de comando, útil para testar/roteirizar:

```bash
python pipeline.py encoders
python pipeline.py probe   VIDEO.mp4
python pipeline.py process VIDEO.mp4 --start 30 --end 480 --out ./saida --name jogo
python pipeline.py process VIDEO.mp4 --codec hevc --backend nvenc
python pipeline.py process VIDEO.mp4 --codec h264 --backend vaapi
python pipeline.py download "https://youtu.be/..." --out ./baixados
python pipeline.py download "https://youtu.be/..." --cookies-from-browser firefox
python pipeline.py download "https://youtu.be/..." --cookies-from-browser "chrome+gnomekeyring:Default"
```
